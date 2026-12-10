"""Unit and route tests for Zerodha read-only OAuth and holdings sync."""

from __future__ import annotations

import ast
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.broker.zerodha import merge_holdings_and_positions, sync_user_holdings
from app.config import Settings
from app.crypto import decrypt_secret, encrypt_secret
from app.db.models import BrokerCredentials, Holding, User
from app.routes import sync as sync_routes
from scripts.verify import FORBIDDEN_BROKER_METHODS


class _FakeRepo:
    """In-memory repository stub for Zerodha OAuth & sync tests."""

    def __init__(self, user: User, creds: BrokerCredentials | None) -> None:
        self.user = user
        self.creds = creds
        self.oauth_states: list[dict[str, Any]] = []
        self.holdings: list[Holding] = []

    def add_oauth_state(self, token: str, expires_at: datetime, consumed: bool = False) -> None:
        self.oauth_states.append(
            {
                "token": token,
                "user_id": self.user.id,
                "expires_at": expires_at,
                "consumed": consumed,
            }
        )

    def get_valid_oauth_state(self, token: str) -> UUID | None:
        now = datetime.now(tz=UTC)
        for row in self.oauth_states:
            if row["token"] == token and not row["consumed"] and row["expires_at"] > now:
                return row["user_id"]
        return None

    def consume_valid_oauth_state_for_user(self, user_id: UUID) -> bool:
        now = datetime.now(tz=UTC)
        candidates = [
            row
            for row in self.oauth_states
            if row["user_id"] == user_id and not row["consumed"] and row["expires_at"] > now
        ]
        if not candidates:
            return False
        newest = max(candidates, key=lambda r: r["expires_at"])
        newest["consumed"] = True
        return True

    def get_broker_credentials(self, user_id: UUID) -> BrokerCredentials | None:
        if self.creds and self.creds.user_id == user_id:
            return self.creds
        return None

    def update_broker_token(
        self,
        user_id: UUID,
        access_token_enc: str,
        expires_at: datetime,
        synced_at: datetime,
    ) -> None:
        assert self.creds is not None and self.creds.user_id == user_id
        self.creds.access_token_enc = access_token_enc
        self.creds.token_expires_at = expires_at
        self.creds.last_synced_at = synced_at

    def replace_zerodha_holdings(self, user_id: UUID, holdings: list[Holding]) -> int:
        self.holdings = [
            h for h in self.holdings if not (h.user_id == user_id and h.source == "zerodha")
        ]
        self.holdings.extend(holdings)
        return len(holdings)

    def get_user_by_id(self, user_id: UUID) -> User | None:
        return self.user if self.user.id == user_id else None


class _FakeKite:
    """Strict read-only KiteConnect stub."""

    def __init__(
        self,
        api_key: str,
        *,
        login_url_value: str = "https://kite.zerodha.com/connect/login?api_key=test",
        raw_holdings: list[dict[str, Any]] | None = None,
        raw_positions: dict[str, Any] | None = None,
        session_error: Exception | None = None,
    ) -> None:
        self.api_key = api_key
        self._login_url = login_url_value
        self._raw_holdings = raw_holdings or []
        self._raw_positions = raw_positions or {"net": [], "day": []}
        self._session_error = session_error
        self.generated_sessions: list[tuple[str, str]] = []

    def login_url(self) -> str:
        return self._login_url

    def generate_session(self, request_token: str, api_secret: str) -> dict[str, Any]:
        if self._session_error is not None:
            raise self._session_error
        self.generated_sessions.append((request_token, api_secret))
        return {"access_token": "kite_access_tok_xyz", "user_id": "AB1234"}

    def holdings(self) -> list[dict[str, Any]]:
        return self._raw_holdings

    def positions(self) -> dict[str, Any]:
        return self._raw_positions


class _FakeChannel:
    def __init__(self) -> None:
        self.sent: list[tuple[UUID, str, bool]] = []

    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> dict[str, str]:
        self.sent.append((user.id, text, is_proactive))
        return {"status": "sent", "provider_message_id": "wamid.123"}


def _make_user() -> User:
    return User(
        id=uuid4(),
        display_name="Adit",
        whatsapp_phone="919876543210",
    )


def _make_app(
    repo: _FakeRepo,
    settings: Settings,
    channel: _FakeChannel | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(sync_routes.router)
    app.dependency_overrides[sync_routes.get_repo] = lambda: repo
    app.dependency_overrides[sync_routes.get_settings_dep] = lambda: settings
    app.dependency_overrides[sync_routes.get_notification_channel] = lambda: channel
    return app


def test_merge_holdings_and_cnc_positions_ignores_fo_and_mis() -> None:
    user_id = uuid4()
    raw_holdings = [
        {
            "tradingsymbol": "HDFCBANK",
            "exchange": "NSE",
            "isin": "INE040A01034",
            "quantity": 10,
            "t1_quantity": 2,
            "average_price": 1500.0,
            "last_price": 1620.0,
        },
        {
            "tradingsymbol": "UNKNOWNCO",
            "exchange": "BSE",
            "isin": "INE999A01011",
            "quantity": 5,
            "t1_quantity": 0,
            "average_price": 200.0,
            "last_price": 210.0,
        },
        {
            # Zero quantity settled + t1 should be skipped
            "tradingsymbol": "ZEROQTY",
            "exchange": "NSE",
            "quantity": 0,
            "t1_quantity": 0,
            "average_price": 100.0,
        },
    ]
    raw_positions = {
        "net": [
            {
                # Overlapping CNC NSE delivery position: merges with HDFCBANK (12 @ 1500 + 8 @ 1600)
                "tradingsymbol": "HDFCBANK",
                "exchange": "NSE",
                "product": "CNC",
                "quantity": 8,
                "average_price": 1600.0,
                "last_price": 1650.0,
            },
            {
                # Fresh CNC NSE delivery buy today
                "tradingsymbol": "TCS",
                "exchange": "NSE",
                "product": "CNC",
                "quantity": 4,
                "average_price": 3900.0,
                "last_price": 3950.0,
            },
            {
                # Intraday MIS equity must be ignored
                "tradingsymbol": "INFY",
                "exchange": "NSE",
                "product": "MIS",
                "quantity": 50,
                "average_price": 1800.0,
            },
            {
                # F&O NFO must be ignored
                "tradingsymbol": "NIFTY26DECFUT",
                "exchange": "NFO",
                "product": "NRML",
                "quantity": 75,
                "average_price": 24000.0,
            },
            {
                # Commodities MCX must be ignored
                "tradingsymbol": "GOLDM26DECFUT",
                "exchange": "MCX",
                "product": "NRML",
                "quantity": 2,
                "average_price": 75000.0,
            },
            {
                # Currency CDS must be ignored
                "tradingsymbol": "USDINR26DECFUT",
                "exchange": "CDS",
                "product": "NRML",
                "quantity": 10,
                "average_price": 84.0,
            },
            {
                # Closed / sold CNC position (qty <= 0) must be ignored
                "tradingsymbol": "ITC",
                "exchange": "NSE",
                "product": "CNC",
                "quantity": -3,
                "average_price": 450.0,
            },
        ]
    }

    merged = merge_holdings_and_positions(user_id, raw_holdings, raw_positions)
    by_symbol = {h.tradingsymbol: h for h in merged}

    assert sorted(by_symbol.keys()) == ["HDFCBANK", "TCS", "UNKNOWNCO"]

    hdfc = by_symbol["HDFCBANK"]
    assert hdfc.quantity == Decimal("20.0000")
    # (12 * 1500 + 8 * 1600) / 20 = (18000 + 12800) / 20 = 1540.0000
    assert hdfc.average_price == Decimal("1540.0000")
    assert hdfc.last_known_price == Decimal("1650.0000")
    assert hdfc.isin == "INE040A01034"
    assert hdfc.sector == "BANK"
    assert hdfc.source == "zerodha"

    tcs = by_symbol["TCS"]
    assert tcs.quantity == Decimal("4.0000")
    assert tcs.average_price == Decimal("3900.0000")
    assert tcs.sector == "IT"

    unknown = by_symbol["UNKNOWNCO"]
    assert unknown.exchange == "BSE"
    assert unknown.sector is None


def test_sync_user_holdings_replaces_only_zerodha_holdings() -> None:
    user = _make_user()
    repo = _FakeRepo(user=user, creds=None)
    repo.holdings.append(
        Holding(
            user_id=user.id,
            tradingsymbol="MANUALCO",
            exchange="NSE",
            quantity=Decimal("10"),
            average_price=Decimal("100"),
            source="manual_chat",
        )
    )
    kite = _FakeKite(
        api_key="test_key",
        raw_holdings=[
            {
                "tradingsymbol": "INFY",
                "exchange": "NSE",
                "quantity": 5,
                "t1_quantity": 0,
                "average_price": 1500.0,
            }
        ],
        raw_positions={"net": []},
    )

    synced = sync_user_holdings(user.id, kite, repo)  # type: ignore[arg-type]
    assert len(synced) == 1
    assert synced[0].tradingsymbol == "INFY"
    symbols_in_repo = sorted(h.tradingsymbol for h in repo.holdings)
    assert symbols_in_repo == ["INFY", "MANUALCO"]


def test_sync_start_redirects_on_valid_token_and_rejects_invalid(monkeypatch: Any) -> None:
    user = _make_user()
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(ENCRYPTION_KEY=fernet_key)
    creds = BrokerCredentials(
        user_id=user.id,
        api_key="kite_api_key_123",
        api_secret_enc=encrypt_secret("secret_abc", fernet_key),
    )
    repo = _FakeRepo(user=user, creds=creds)
    repo.add_oauth_state("valid-tok", datetime.now(tz=UTC) + timedelta(minutes=10))
    repo.add_oauth_state("expired-tok", datetime.now(tz=UTC) - timedelta(minutes=1))

    fake_kite = _FakeKite(
        api_key="kite_api_key_123",
        login_url_value="https://kite.zerodha.com/connect/login?v=3&api_key=kite_api_key_123",
    )
    monkeypatch.setattr(sync_routes, "create_kite_client", lambda _api_key: fake_kite)

    client = TestClient(_make_app(repo, settings))

    resp_ok = client.get("/sync/start/valid-tok", follow_redirects=False)
    assert resp_ok.status_code == 302
    assert resp_ok.headers["location"] == fake_kite.login_url()

    resp_expired = client.get("/sync/start/expired-tok", follow_redirects=False)
    assert resp_expired.status_code == 400

    resp_missing = client.get("/sync/start/unknown-tok", follow_redirects=False)
    assert resp_missing.status_code == 400


def test_sync_callback_expired_or_missing_oauth_state_returns_403(monkeypatch: Any) -> None:
    user = _make_user()
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(ENCRYPTION_KEY=fernet_key)
    creds = BrokerCredentials(
        user_id=user.id,
        api_key="kite_api_key_123",
        api_secret_enc=encrypt_secret("secret_abc", fernet_key),
    )
    repo = _FakeRepo(user=user, creds=creds)
    repo.add_oauth_state("expired-tok", datetime.now(tz=UTC) - timedelta(minutes=5))

    fake_kite = _FakeKite(api_key="kite_api_key_123")
    monkeypatch.setattr(sync_routes, "create_kite_client", lambda _api_key: fake_kite)

    client = TestClient(_make_app(repo, settings))
    resp = client.get(f"/sync/callback/{user.id}?request_token=req_123&status=success")

    assert resp.status_code == 403
    assert fake_kite.generated_sessions == []


def test_sync_callback_rejects_bad_status_or_missing_request_token() -> None:
    user = _make_user()
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(ENCRYPTION_KEY=fernet_key)
    repo = _FakeRepo(user=user, creds=None)
    repo.add_oauth_state("valid-tok", datetime.now(tz=UTC) + timedelta(minutes=10))

    client = TestClient(_make_app(repo, settings))

    resp_cancelled = client.get(f"/sync/callback/{user.id}?request_token=req&status=cancelled")
    assert resp_cancelled.status_code == 400

    resp_missing_tok = client.get(f"/sync/callback/{user.id}?status=success")
    assert resp_missing_tok.status_code == 400

    # OAuth state should remain unconsumed after invalid callback query params
    assert repo.oauth_states[0]["consumed"] is False


def test_sync_callback_happy_path_encrypts_caches_and_notifies(
    monkeypatch: Any,
    caplog: Any,
) -> None:
    user = _make_user()
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(ENCRYPTION_KEY=fernet_key)
    raw_secret = "super_secret_kite_val"
    creds = BrokerCredentials(
        user_id=user.id,
        api_key="kite_api_key_123",
        api_secret_enc=encrypt_secret(raw_secret, fernet_key),
    )
    repo = _FakeRepo(user=user, creds=creds)
    repo.add_oauth_state("valid-tok", datetime.now(tz=UTC) + timedelta(minutes=10))

    fake_kite = _FakeKite(
        api_key="kite_api_key_123",
        raw_holdings=[
            {
                "tradingsymbol": "TCS",
                "exchange": "NSE",
                "quantity": 2,
                "t1_quantity": 0,
                "average_price": 4000.0,
                "last_price": 4100.0,
            }
        ],
        raw_positions={
            "net": [
                {
                    "tradingsymbol": "HDFCBANK",
                    "exchange": "NSE",
                    "product": "CNC",
                    "quantity": 5,
                    "average_price": 1500.0,
                    "last_price": 1550.0,
                },
                {
                    "tradingsymbol": "BANKNIFTY26DECFUT",
                    "exchange": "NFO",
                    "product": "NRML",
                    "quantity": 15,
                    "average_price": 50000.0,
                },
            ]
        },
    )
    monkeypatch.setattr(sync_routes, "create_kite_client", lambda _api_key: fake_kite)
    channel = _FakeChannel()

    client = TestClient(_make_app(repo, settings, channel=channel))
    with caplog.at_level(logging.DEBUG, logger="app"):
        resp = client.get(f"/sync/callback/{user.id}?request_token=req_tok_999&status=success")

    assert resp.status_code == 200
    assert "Portfolio synced successfully" in resp.text
    assert "2 equity holdings" in resp.text

    # OAuth state consumed; replay returns 403
    assert repo.oauth_states[0]["consumed"] is True
    replay = client.get(f"/sync/callback/{user.id}?request_token=req_tok_999&status=success")
    assert replay.status_code == 403

    # Session exchanged with decrypted secret & encrypted access token stored
    assert fake_kite.generated_sessions == [("req_tok_999", raw_secret)]
    assert creds.access_token_enc is not None
    assert creds.access_token_enc != "kite_access_tok_xyz"
    assert decrypt_secret(creds.access_token_enc, fernet_key) == "kite_access_tok_xyz"
    assert creds.token_expires_at is not None

    # Holdings persisted: 2 * 4000 + 5 * 1500 = 15,500.00
    assert [h.tradingsymbol for h in repo.holdings] == ["HDFCBANK", "TCS"]
    assert len(channel.sent) == 1
    sent_user_id, sent_text, is_proactive = channel.sent[0]
    assert sent_user_id == user.id
    assert is_proactive is True
    assert "2 stocks" in sent_text
    assert "15,500.00" in sent_text

    # Secrets must never appear in logs
    log_blob = caplog.text
    assert raw_secret not in log_blob
    assert "kite_access_tok_xyz" not in log_blob
    assert "req_tok_999" not in log_blob
    assert "kite_api_key_123" not in log_blob


def test_sync_callback_session_exchange_error_returns_400_without_leaking_secrets(
    monkeypatch: Any,
    caplog: Any,
) -> None:
    user = _make_user()
    fernet_key = Fernet.generate_key().decode("utf-8")
    settings = Settings(ENCRYPTION_KEY=fernet_key)
    raw_secret = "super_secret_kite_val"
    creds = BrokerCredentials(
        user_id=user.id,
        api_key="kite_api_key_123",
        api_secret_enc=encrypt_secret(raw_secret, fernet_key),
    )
    repo = _FakeRepo(user=user, creds=creds)
    repo.add_oauth_state("valid-tok", datetime.now(tz=UTC) + timedelta(minutes=10))

    fake_kite = _FakeKite(
        api_key="kite_api_key_123",
        session_error=RuntimeError(f"Token invalid for {raw_secret}"),
    )
    monkeypatch.setattr(sync_routes, "create_kite_client", lambda _api_key: fake_kite)

    client = TestClient(_make_app(repo, settings))
    with caplog.at_level(logging.DEBUG, logger="app"):
        resp = client.get(f"/sync/callback/{user.id}?request_token=bad_req_tok&status=success")

    assert resp.status_code == 400
    assert raw_secret not in resp.text
    assert raw_secret not in caplog.text
    assert "bad_req_tok" not in caplog.text
    assert "kite_api_key_123" not in caplog.text


def test_zerodha_module_has_no_forbidden_execution_methods() -> None:
    root = Path(__file__).resolve().parent.parent
    zerodha_path = root / "app" / "broker" / "zerodha.py"
    sync_path = root / "app" / "routes" / "sync.py"

    for path in (zerodha_path, sync_path):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_BROKER_METHODS
            elif isinstance(node, ast.Name):
                assert node.id not in FORBIDDEN_BROKER_METHODS
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                for method in FORBIDDEN_BROKER_METHODS:
                    assert method not in node.value
