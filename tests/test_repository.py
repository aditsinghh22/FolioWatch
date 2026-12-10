"""Unit tests for app.db.client, app.db.models, and app.db.repository."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.db import client as db_client
from app.db.models import AlertRecord, ChatMessage, Holding, PriceSnapshot
from app.db.repository import PortfolioRepository


@dataclass
class _FakeResponse:
    data: list[dict[str, Any]]


class _FakeTableQuery:
    """Minimal in-memory PostgREST query builder mock for repository unit tests."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]], table_name: str) -> None:
        self._tables = tables
        self._table_name = table_name
        self._op: str = "select"
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_col: str | None = None
        self._order_desc: bool = False
        self._limit: int | None = None

    def select(self, _columns: str = "*") -> _FakeTableQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict[str, Any] | list[dict[str, Any]]) -> _FakeTableQuery:
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload: dict[str, Any]) -> _FakeTableQuery:
        self._op = "update"
        self._payload = payload
        return self

    def upsert(
        self,
        payload: dict[str, Any] | list[dict[str, Any]],
        on_conflict: str | None = None,
    ) -> _FakeTableQuery:
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def delete(self) -> _FakeTableQuery:
        self._op = "delete"
        return self

    def eq(self, col: str, val: Any) -> _FakeTableQuery:
        self._filters.append(("eq", col, val))
        return self

    def gt(self, col: str, val: Any) -> _FakeTableQuery:
        self._filters.append(("gt", col, val))
        return self

    def gte(self, col: str, val: Any) -> _FakeTableQuery:
        self._filters.append(("gte", col, val))
        return self

    def lt(self, col: str, val: Any) -> _FakeTableQuery:
        self._filters.append(("lt", col, val))
        return self

    def lte(self, col: str, val: Any) -> _FakeTableQuery:
        self._filters.append(("lte", col, val))
        return self

    def in_(self, col: str, vals: list[Any]) -> _FakeTableQuery:
        self._filters.append(("in", col, vals))
        return self

    def order(self, col: str, desc: bool = False) -> _FakeTableQuery:
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, count: int) -> _FakeTableQuery:
        self._limit = count
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, col, val in self._filters:
            cell = row.get(col)
            if op == "eq" and cell != val:
                return False
            if op == "in" and cell not in val:
                return False
            if op in {"gt", "gte", "lt", "lte"}:
                if cell is None:
                    return False
                left = float(cell) if isinstance(val, (int, float)) else str(cell)
                right = float(val) if isinstance(val, (int, float)) else str(val)
                if op == "gt" and not (left > right):
                    return False
                if op == "gte" and not (left >= right):
                    return False
                if op == "lt" and not (left < right):
                    return False
                if op == "lte" and not (left <= right):
                    return False
        return True

    def execute(self) -> _FakeResponse:
        rows = self._tables.setdefault(self._table_name, [])

        if self._op == "select":
            matched = [dict(r) for r in rows if self._matches(r)]
            if self._order_col is not None:
                matched.sort(
                    key=lambda r: r.get(self._order_col) or "",
                    reverse=self._order_desc,
                )
            if self._limit is not None:
                matched = matched[: self._limit]
            return _FakeResponse(data=matched)

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted: list[dict[str, Any]] = []
            for item in items:
                record = dict(item)
                if self._table_name in {"alerts", "chat_messages", "holdings", "users"}:
                    record.setdefault("id", str(uuid4()))
                if self._table_name in {"alerts", "chat_messages", "users", "oauth_states"}:
                    record.setdefault("created_at", datetime.now(UTC).isoformat())
                rows.append(record)
                inserted.append(dict(record))
            return _FakeResponse(data=inserted)

        if self._op == "update":
            updated: list[dict[str, Any]] = []
            for r in rows:
                if self._matches(r):
                    r.update(self._payload)
                    updated.append(dict(r))
            return _FakeResponse(data=updated)

        if self._op == "upsert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            conflict_cols = [c.strip() for c in (self._on_conflict or "").split(",") if c.strip()]
            saved: list[dict[str, Any]] = []
            for item in items:
                record = dict(item)
                existing_idx = None
                if conflict_cols:
                    for idx, r in enumerate(rows):
                        if all(r.get(c) == record.get(c) for c in conflict_cols):
                            existing_idx = idx
                            break
                if existing_idx is not None:
                    rows[existing_idx].update(record)
                    saved.append(dict(rows[existing_idx]))
                else:
                    if self._table_name == "holdings":
                        record.setdefault("id", str(uuid4()))
                    rows.append(record)
                    saved.append(dict(record))
            return _FakeResponse(data=saved)

        if self._op == "delete":
            kept: list[dict[str, Any]] = []
            deleted: list[dict[str, Any]] = []
            for r in rows:
                if self._matches(r):
                    deleted.append(dict(r))
                else:
                    kept.append(r)
            self._tables[self._table_name] = kept
            return _FakeResponse(data=deleted)

        raise AssertionError(f"Unsupported op {self._op}")


class _FakeSupabaseClient:
    def __init__(self, initial: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = initial or {}

    def table(self, name: str) -> _FakeTableQuery:
        return _FakeTableQuery(self.tables, name)


def _seed_user(
    user_id: UUID,
    *,
    active: bool = True,
    phone: str = "919876543210",
    name: str = "Adit",
) -> dict[str, Any]:
    return {
        "id": str(user_id),
        "display_name": name,
        "whatsapp_phone": phone,
        "preferred_lang": "en",
        "alert_pct_threshold": "3.00",
        "rapid_move_pct_threshold": "2.00",
        "alert_inr_threshold": "5000.00",
        "volume_multiplier": "2.50",
        "cooldown_minutes": 180,
        "active": active,
    }


def test_apply_manual_trade_weighted_avg_buy_partial_sell_and_full_exit() -> None:
    user_id = uuid4()
    client = _FakeSupabaseClient({"users": [_seed_user(user_id)], "holdings": []})
    repo = PortfolioRepository(client=client)

    # 1. Initial buy: 10 TCS @ 3800
    h1 = repo.apply_manual_trade(user_id, "tcs", "buy", Decimal("10"), Decimal("3800"))
    assert h1 is not None
    assert h1.tradingsymbol == "TCS"
    assert h1.quantity == Decimal("10")
    assert h1.average_price == Decimal("3800")
    assert h1.source == "manual_chat"

    # 2. Second buy: 5 TCS @ 4100 -> weighted avg = (38000 + 20500) / 15 = 3900
    h2 = repo.apply_manual_trade(user_id, "TCS", "buy", Decimal("5"), Decimal("4100"))
    assert h2 is not None
    assert h2.quantity == Decimal("15")
    assert h2.average_price == Decimal("3900")
    assert h2.source == "manual_chat"

    # 3. Partial sell: sell 6 -> 9 remaining, average price remains 3900
    h3 = repo.apply_manual_trade(user_id, "TCS", "sell", Decimal("6"), Decimal("4200"))
    assert h3 is not None
    assert h3.quantity == Decimal("9")
    assert h3.average_price == Decimal("3900")
    assert h3.last_known_price == Decimal("4200")

    # 4. Full exit: sell remaining 9 -> row deleted and None returned
    h4 = repo.apply_manual_trade(user_id, "TCS", "sell", Decimal("9"), Decimal("4250"))
    assert h4 is None
    assert repo.get_user_holdings(user_id) == []

    # 5. Selling non-existent stock returns None safely
    assert repo.apply_manual_trade(user_id, "TCS", "sell", Decimal("1"), None) is None


def test_apply_manual_trade_oversell_and_validation() -> None:
    user_id = uuid4()
    client = _FakeSupabaseClient({"users": [_seed_user(user_id)], "holdings": []})
    repo = PortfolioRepository(client=client)

    repo.apply_manual_trade(user_id, "INFY", "buy", Decimal("5"), Decimal("1500"))
    assert repo.apply_manual_trade(user_id, "INFY", "sell", Decimal("10"), None) is None
    assert repo.get_user_holdings(user_id) == []

    with pytest.raises(ValueError, match="positive"):
        repo.apply_manual_trade(user_id, "INFY", "buy", Decimal("0"), Decimal("1500"))

    with pytest.raises(ValueError, match="Buy price"):
        repo.apply_manual_trade(user_id, "INFY", "buy", Decimal("5"), None)


def test_users_and_credentials_methods() -> None:
    u1, u2 = uuid4(), uuid4()
    client = _FakeSupabaseClient(
        {
            "users": [
                _seed_user(u1, active=True, phone="919876543210", name="Active"),
                _seed_user(u2, active=False, phone="919876543211", name="Inactive"),
            ],
            "broker_credentials": [
                {
                    "user_id": str(u1),
                    "broker": "zerodha",
                    "api_key": "kite_key",
                    "api_secret_enc": "enc_secret",
                }
            ],
        }
    )
    repo = PortfolioRepository(client=client)

    active = repo.get_active_users()
    assert [u.id for u in active] == [u1]
    assert repo.get_user_by_id(u1) is not None
    assert repo.get_user_by_id(uuid4()) is None
    assert repo.get_user_by_phone("919876543210") is not None
    assert repo.get_user_by_phone("910000000000") is None

    ts = datetime(2026, 6, 10, 5, 0, tzinfo=UTC)
    repo.touch_user_inbound_timestamp(u1, ts)
    updated_user = repo.get_user_by_id(u1)
    assert updated_user is not None
    assert updated_user.last_whatsapp_inbound_at == ts

    creds = repo.get_broker_credentials(u1)
    assert creds is not None
    assert creds.api_key == "kite_key"

    expiry = ts + timedelta(hours=18)
    repo.update_broker_token(u1, "enc_tok", expiry, ts)
    refreshed = repo.get_broker_credentials(u1)
    assert refreshed is not None
    assert refreshed.access_token_enc == "enc_tok"
    assert refreshed.token_expires_at == expiry


def test_oauth_state_lifecycle() -> None:
    u1 = uuid4()
    client = _FakeSupabaseClient({"users": [_seed_user(u1)], "oauth_states": []})
    repo = PortfolioRepository(client=client)

    token = repo.create_oauth_state(u1, ttl_minutes=15)
    assert len(token) >= 32
    assert repo.get_valid_oauth_state(token) == u1
    assert repo.consume_valid_oauth_state_for_user(u1) is True

    # Already consumed -> no longer valid or consumable
    assert repo.get_valid_oauth_state(token) is None
    assert repo.consume_valid_oauth_state_for_user(u1) is False

    # Expired state -> rejected
    client.tables["oauth_states"].append(
        {
            "token": "expired-token",
            "user_id": str(u1),
            "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            "consumed": False,
        }
    )
    assert repo.get_valid_oauth_state("expired-token") is None
    assert repo.consume_valid_oauth_state_for_user(u1) is False


def test_replace_zerodha_holdings_and_tracked_symbols() -> None:
    u1, u2 = uuid4(), uuid4()
    client = _FakeSupabaseClient(
        {
            "users": [
                _seed_user(u1, active=True, phone="919876543210"),
                _seed_user(u2, active=False, phone="919876543211"),
            ],
            "holdings": [
                {
                    "id": str(uuid4()),
                    "user_id": str(u1),
                    "tradingsymbol": "OLDZERODHA",
                    "exchange": "NSE",
                    "quantity": "10",
                    "average_price": "100",
                    "source": "zerodha",
                },
                {
                    "id": str(uuid4()),
                    "user_id": str(u1),
                    "tradingsymbol": "MANUALONE",
                    "exchange": "NSE",
                    "quantity": "5",
                    "average_price": "200",
                    "source": "manual_chat",
                },
                {
                    "id": str(uuid4()),
                    "user_id": str(u2),
                    "tradingsymbol": "INACTIVEUSERSTOCK",
                    "exchange": "NSE",
                    "quantity": "20",
                    "average_price": "500",
                    "source": "zerodha",
                },
            ],
        }
    )
    repo = PortfolioRepository(client=client)

    count = repo.replace_zerodha_holdings(
        u1,
        [
            Holding(
                user_id=u1,
                tradingsymbol="HDFCBANK",
                quantity=Decimal("12"),
                average_price=Decimal("1650"),
                sector="BANK",
            ),
            Holding(
                user_id=u1,
                tradingsymbol="TCS",
                quantity=Decimal("4"),
                average_price=Decimal("3900"),
                sector="IT",
            ),
        ],
    )
    assert count == 2
    u1_symbols = {h.tradingsymbol for h in repo.get_user_holdings(u1)}
    assert u1_symbols == {"HDFCBANK", "TCS", "MANUALONE"}
    assert repo.get_all_tracked_symbols() == ["HDFCBANK", "MANUALONE", "TCS"]


def test_snapshots_alerts_and_chat_methods() -> None:
    u1 = uuid4()
    now = datetime.now(UTC)
    client = _FakeSupabaseClient(
        {
            "users": [_seed_user(u1)],
            "price_snapshots": [],
            "alerts": [],
            "chat_messages": [],
        }
    )
    repo = PortfolioRepository(client=client)

    # Price snapshots
    repo.insert_price_snapshots(
        [
            PriceSnapshot(
                tradingsymbol="TCS",
                price=Decimal("3900"),
                prev_close=Decimal("3850"),
                day_change_pct=Decimal("1.30"),
                captured_at=now - timedelta(minutes=36),
            ),
            PriceSnapshot(
                tradingsymbol="TCS",
                price=Decimal("3910"),
                prev_close=Decimal("3850"),
                day_change_pct=Decimal("1.56"),
                captured_at=now - timedelta(minutes=31),
            ),
            PriceSnapshot(
                tradingsymbol="TCS",
                price=Decimal("3800"),
                prev_close=Decimal("3850"),
                day_change_pct=Decimal("-1.30"),
                captured_at=now - timedelta(days=15),
            ),
        ]
    )
    closest = repo.get_snapshot_around_minutes_ago("TCS", minutes=30, tolerance_minutes=10)
    assert closest is not None
    assert closest.price == Decimal("3910")

    repo.prune_old_snapshots(keep_days=14)
    assert len(client.tables["price_snapshots"]) == 2

    # Alerts
    dedupe_key = f"{u1}:TCS:2026-06-10:intraday_pct:t1"
    assert repo.alert_exists_by_dedupe_key(dedupe_key) is False
    saved_alert = repo.record_alert(
        AlertRecord(
            user_id=u1,
            dedupe_key=dedupe_key,
            tradingsymbol="TCS",
            alert_type="intraday_pct",
            severity_tier=1,
            trigger_payload={"pct": 3.2},
            message_body="TCS moved +3.2%",
        )
    )
    assert saved_alert.id is not None
    assert repo.alert_exists_by_dedupe_key(dedupe_key) is True
    assert len(repo.get_recent_alerts(u1, "TCS", now - timedelta(hours=3))) == 1

    repo.update_alert_delivery(saved_alert.id, "sent", "wamid.123", None)
    assert client.tables["alerts"][0]["delivery_status"] == "sent"
    assert client.tables["alerts"][0]["provider_message_id"] == "wamid.123"

    # Chat messages (chronological order for most recent `limit`)
    assert repo.chat_message_exists("wamid.in.1") is False
    for idx in range(3):
        repo.insert_chat_message(
            ChatMessage(
                user_id=u1,
                direction="inbound" if idx % 2 == 0 else "outbound",
                wa_message_id=f"wamid.in.{idx + 1}",
                body=f"msg-{idx + 1}",
                created_at=now + timedelta(seconds=idx),
            )
        )
    assert repo.chat_message_exists("wamid.in.1") is True
    history = repo.get_recent_chat_history(u1, limit=2)
    assert [m.body for m in history] == ["msg-2", "msg-3"]


def test_get_supabase_client_requires_config(monkeypatch: pytest.MonkeyPatch) -> None:
    db_client.get_supabase_client.cache_clear()
    monkeypatch.setattr(
        db_client,
        "get_settings",
        lambda: type("S", (), {"SUPABASE_URL": "", "SUPABASE_SERVICE_ROLE_KEY": ""})(),
    )
    with pytest.raises(ValueError, match="SUPABASE_URL"):
        db_client.get_supabase_client()

    captured: dict[str, str] = {}

    def fake_create_client(url: str, key: str) -> str:
        captured["url"] = url
        captured["key"] = key
        return "fake-client"

    monkeypatch.setattr(
        db_client,
        "get_settings",
        lambda: type(
            "S",
            (),
            {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "srv"},
        )(),
    )
    monkeypatch.setattr(db_client, "create_client", fake_create_client)
    assert db_client.get_supabase_client() == "fake-client"
    assert captured == {"url": "https://example.supabase.co", "key": "srv"}
    db_client.get_supabase_client.cache_clear()
