"""Tests for health route, secret-protected admin routes, IST scheduler, and Dockerfile."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.channels.base import NotificationChannel, SendResult
from app.config import Settings
from app.db.models import (
    AlertRecord,
    AnomalyTrigger,
    Holding,
    MarketContext,
    PriceSnapshot,
    Quote,
    User,
)
from app.main import create_app
from app.market.base import MarketDataProvider
from app.routes import admin as admin_routes
from app.routes import health as health_routes
from app.scheduler import jobs as scheduler_jobs
from app.time_utils import IST

ROOT_DIR = Path(__file__).resolve().parent.parent


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "APP_ENV": "test",
        "BASE_URL": "https://foliowatch.example.com",
        "DRY_RUN": True,
        "INTERNAL_API_SECRET": "super-secret-internal-key",
        "WHATSAPP_APP_SECRET": "wa-app-secret",
        "WHATSAPP_VERIFY_TOKEN": "wa-verify-token",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_user(*, name: str = "Adit", phone: str = "919876543210") -> User:
    return User(
        id=uuid4(),
        display_name=name,
        whatsapp_phone=phone,
        preferred_lang="en",
        alert_pct_threshold=Decimal("3.00"),
        rapid_move_pct_threshold=Decimal("2.00"),
        alert_inr_threshold=Decimal("5000.00"),
        volume_multiplier=Decimal("2.50"),
        cooldown_minutes=180,
        active=True,
    )


def _make_holding(
    user_id: UUID,
    symbol: str = "TCS",
    qty: str = "10",
    avg: str = "3800",
) -> Holding:
    return Holding(
        id=uuid4(),
        user_id=user_id,
        tradingsymbol=symbol,
        exchange="NSE",
        sector="IT",
        quantity=Decimal(qty),
        average_price=Decimal(avg),
        last_known_price=Decimal(avg),
        source="zerodha",
    )


class _FakeRepo:
    def __init__(
        self,
        *,
        users: list[User] | None = None,
        holdings_by_user: dict[UUID, list[Holding]] | None = None,
        failing_user_ids: set[UUID] | None = None,
    ) -> None:
        self.users = users or []
        self.holdings_by_user = holdings_by_user or {}
        self.failing_user_ids = failing_user_ids or set()
        self.snapshots: list[PriceSnapshot] = []
        self.alerts: list[AlertRecord] = []
        self.oauth_tokens: list[tuple[UUID, str]] = []
        self.pruned_keep_days: list[int] = []

    def get_active_users(self) -> list[User]:
        return [u for u in self.users if u.active]

    def get_user_by_id(self, user_id: UUID) -> User | None:
        for user in self.users:
            if user.id == user_id:
                return user
        return None

    def get_all_tracked_symbols(self) -> list[str]:
        symbols: set[str] = set()
        for user in self.get_active_users():
            for h in self.holdings_by_user.get(user.id, []):
                if h.quantity > 0:
                    symbols.add(h.tradingsymbol)
        return sorted(symbols)

    def get_user_holdings(self, user_id: UUID) -> list[Holding]:
        if user_id in self.failing_user_ids:
            raise RuntimeError("Simulated DB failure for user")
        return list(self.holdings_by_user.get(user_id, []))

    def insert_price_snapshots(self, snapshots: list[PriceSnapshot]) -> None:
        self.snapshots.extend(snapshots)

    def get_snapshot_around_minutes_ago(
        self,
        symbol: str,
        minutes: int = 30,
        tolerance_minutes: int = 10,
    ) -> PriceSnapshot | None:
        return None

    def alert_exists_by_dedupe_key(self, dedupe_key: str) -> bool:
        return any(a.dedupe_key == dedupe_key for a in self.alerts)

    def get_recent_alerts(
        self,
        user_id: UUID,
        symbol: str,
        since_utc: datetime,
    ) -> list[AlertRecord]:
        return []

    def record_alert(self, alert: AlertRecord) -> AlertRecord:
        saved = alert.model_copy(update={"id": alert.id or uuid4()})
        self.alerts.append(saved)
        return saved

    def update_alert_delivery(
        self,
        alert_id: UUID,
        status: str,
        provider_msg_id: str | None,
        error_detail: str | None,
    ) -> None:
        for idx, alert in enumerate(self.alerts):
            if alert.id == alert_id:
                self.alerts[idx] = alert.model_copy(
                    update={
                        "delivery_status": status,
                        "provider_message_id": provider_msg_id,
                        "error_detail": error_detail,
                    }
                )
                return

    def create_oauth_state(self, user_id: UUID, ttl_minutes: int = 15) -> str:
        token = f"tok-{len(self.oauth_tokens) + 1}"
        self.oauth_tokens.append((user_id, token))
        return token

    def prune_old_snapshots(self, keep_days: int = 14) -> None:
        self.pruned_keep_days.append(keep_days)


class _FakeMarketProvider(MarketDataProvider):
    def __init__(
        self,
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> None:
        self.quotes = quotes or {}
        self.market_context = market_context or MarketContext(
            nifty50_pct=-0.4,
            india_vix=14.5,
            sector_changes={"IT": -1.8},
        )

    async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        return {sym: self.quotes[sym] for sym in symbols if sym in self.quotes}

    async def fetch_market_context(self, sectors: set[str]) -> MarketContext:
        return self.market_context


class _FakeAnalyst:
    def __init__(self) -> None:
        self.anomaly_calls: list[AnomalyTrigger] = []
        self.brief_calls: list[tuple[str, UUID]] = []

    async def generate_anomaly_alert(
        self,
        user: User,
        trigger: AnomalyTrigger,
        market_context: MarketContext | None = None,
    ) -> str:
        self.anomaly_calls.append(trigger)
        return f"*{trigger.tradingsymbol}* moved {trigger.day_change_pct:+.2f}% today."

    async def generate_pre_market_brief(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        self.brief_calls.append(("pre_market", user.id))
        return "Pre-market brief ready."

    async def generate_post_market_wrap(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        self.brief_calls.append(("post_market", user.id))
        return "Post-market wrap ready."

    async def generate_weekly_review(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        self.brief_calls.append(("weekly_review", user.id))
        return "Weekly Pro review ready."


class _SpyChannel(NotificationChannel):
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult:
        self.messages.append(
            {
                "user_id": user.id,
                "text": text,
                "is_proactive": is_proactive,
                "header_title": header_title,
            }
        )
        return SendResult(status="sent", provider_message_id=f"wamid.{len(self.messages)}")


def _build_test_client(
    *,
    settings: Settings,
    repo: _FakeRepo,
    market_provider: _FakeMarketProvider | None = None,
    analyst: _FakeAnalyst | None = None,
    channel: _SpyChannel | None = None,
) -> TestClient:
    app = create_app()
    app.dependency_overrides[health_routes.get_settings_dep] = lambda: settings
    app.dependency_overrides[admin_routes.get_settings_dep] = lambda: settings
    app.state.repo = repo
    app.state.market_provider = market_provider or _FakeMarketProvider()
    app.state.analyst = analyst or _FakeAnalyst()
    app.state.channel = channel or _SpyChannel()
    return TestClient(app)


# ─────────────── HEALTH ROUTE & LIFESPAN SCHEDULER TESTS ───────────────


def test_health_endpoint_returns_ist_time_and_market_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_ist = datetime(2026, 12, 15, 11, 30, tzinfo=IST)
    monkeypatch.setattr(health_routes, "now_ist", lambda: open_ist)

    settings = _make_settings(DRY_RUN=True)
    with _build_test_client(settings=settings, repo=_FakeRepo()) as client:
        resp = client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["market_open"] is True
    assert body["dry_run"] is True
    parsed_dt = datetime.fromisoformat(body["time_ist"])
    assert parsed_dt == open_ist
    assert parsed_dt.utcoffset() == open_ist.utcoffset()

    closed_ist = datetime(2026, 12, 15, 18, 0, tzinfo=IST)
    monkeypatch.setattr(health_routes, "now_ist", lambda: closed_ist)
    with _build_test_client(settings=_make_settings(DRY_RUN=False), repo=_FakeRepo()) as client:
        resp_closed = client.get("/health")
    assert resp_closed.status_code == 200
    assert resp_closed.json()["market_open"] is False
    assert resp_closed.json()["dry_run"] is False


def test_lifespan_registers_all_five_ist_jobs() -> None:
    app = create_app()
    with TestClient(app):
        scheduler = app.state.scheduler
        assert scheduler.running is True
        assert str(scheduler.timezone) == "Asia/Kolkata"

        jobs = {job.id: job for job in scheduler.get_jobs()}
        assert set(jobs.keys()) == {
            scheduler_jobs.JOB_WATCHDOG_TICK,
            scheduler_jobs.JOB_PRE_MARKET_BRIEF,
            scheduler_jobs.JOB_POST_MARKET_WRAP,
            scheduler_jobs.JOB_WEEKLY_REVIEW,
            scheduler_jobs.JOB_SNAPSHOT_CLEANUP,
        }
        for job in jobs.values():
            assert str(job.trigger.timezone) == "Asia/Kolkata"

    assert scheduler.running is False


# ─────────────── ADMIN AUTHENTICATION TESTS ───────────────


def test_admin_endpoints_return_403_without_valid_internal_secret() -> None:
    user = _make_user()
    repo = _FakeRepo(users=[user])
    settings = _make_settings(INTERNAL_API_SECRET="expected-secret-123")

    with _build_test_client(settings=settings, repo=repo) as client:
        endpoints = [
            "/admin/run-watchdog",
            "/admin/run-brief/post_market",
            f"/admin/sync-link/{user.id}",
        ]
        for path in endpoints:
            missing_resp = client.post(path)
            assert missing_resp.status_code == 403

            wrong_resp = client.post(path, headers={"X-Internal-Secret": "wrong-secret"})
            assert wrong_resp.status_code == 403

        # Empty configured secret must also fail closed with 403
    empty_secret_settings = _make_settings(INTERNAL_API_SECRET="")
    with _build_test_client(settings=empty_secret_settings, repo=repo) as client:
        resp = client.post("/admin/run-watchdog", headers={"X-Internal-Secret": ""})
        assert resp.status_code == 403


# ─────────────── ADMIN ROUTE FUNCTIONAL TESTS ───────────────


def test_admin_run_watchdog_respects_force_and_isolates_user_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.watchdog.runner.is_market_open", lambda: False)

    good_user = _make_user(name="Good", phone="919876543210")
    bad_user = _make_user(name="Bad", phone="919876543211")
    repo = _FakeRepo(
        users=[bad_user, good_user],
        holdings_by_user={
            good_user.id: [_make_holding(good_user.id, "TCS", qty="10", avg="3800")],
            bad_user.id: [_make_holding(bad_user.id, "INFY", qty="5", avg="1500")],
        },
        failing_user_ids={bad_user.id},
    )
    market = _FakeMarketProvider(
        quotes={
            "TCS": Quote(
                tradingsymbol="TCS",
                price=3600.0,
                prev_close=3800.0,
                day_change_pct=-5.26,
                volume=500000,
                avg_volume_20d=250000,
                sector="IT",
            )
        }
    )
    analyst = _FakeAnalyst()
    channel = _SpyChannel()
    settings = _make_settings()
    headers = {"X-Internal-Secret": settings.INTERNAL_API_SECRET}

    with _build_test_client(
        settings=settings,
        repo=repo,
        market_provider=market,
        analyst=analyst,
        channel=channel,
    ) as client:
        skipped_resp = client.post("/admin/run-watchdog", headers=headers)
        assert skipped_resp.status_code == 200
        assert skipped_resp.json()["skipped"] is True
        assert skipped_resp.json()["skip_reason"] == "market_closed"
        assert analyst.anomaly_calls == []

        forced_resp = client.post("/admin/run-watchdog?force=true", headers=headers)
        assert forced_resp.status_code == 200
        data = forced_resp.json()

    assert data["skipped"] is False
    assert data["triggers_count"] == 1
    assert str(bad_user.id) in data["errors"]
    assert len(analyst.anomaly_calls) == 1
    assert len(channel.messages) == 1
    assert channel.messages[0]["user_id"] == good_user.id
    assert channel.messages[0]["is_proactive"] is True
    assert len(repo.alerts) == 1
    assert repo.alerts[0].delivery_status == "sent"
    assert repo.alerts[0].provider_message_id == "wamid.1"


def test_admin_run_brief_routes_all_types_and_sync_link() -> None:
    user = _make_user()
    repo = _FakeRepo(
        users=[user],
        holdings_by_user={user.id: [_make_holding(user.id, "TCS")]},
    )
    market = _FakeMarketProvider(
        quotes={
            "TCS": Quote(
                tradingsymbol="TCS",
                price=3850.0,
                prev_close=3800.0,
                day_change_pct=1.32,
                sector="IT",
            )
        }
    )
    analyst = _FakeAnalyst()
    channel = _SpyChannel()
    settings = _make_settings()
    headers = {"X-Internal-Secret": settings.INTERNAL_API_SECRET}

    with _build_test_client(
        settings=settings,
        repo=repo,
        market_provider=market,
        analyst=analyst,
        channel=channel,
    ) as client:
        for brief_type in ("pre_market", "post_market", "weekly_review"):
            resp = client.post(f"/admin/run-brief/{brief_type}", headers=headers)
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["brief_type"] == brief_type
            assert payload["briefs_sent"] == 1

        bad_brief_resp = client.post("/admin/run-brief/invalid_type", headers=headers)
        assert bad_brief_resp.status_code == 422

        sync_resp = client.post(f"/admin/sync-link/{user.id}", headers=headers)
        assert sync_resp.status_code == 200
        assert sync_resp.json()["sync_url"] == "https://foliowatch.example.com/sync/start/tok-1"

        missing_sync = client.post(f"/admin/sync-link/{uuid4()}", headers=headers)
        assert missing_sync.status_code == 404

    assert [call[0] for call in analyst.brief_calls] == [
        "pre_market",
        "post_market",
        "weekly_review",
    ]
    assert len(channel.messages) == 3
    assert len(repo.alerts) == 3


async def test_brief_holiday_guard_and_snapshot_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-12-25 is a Friday and Christmas NSE holiday
    holiday_dt = datetime(2026, 12, 25, 8, 45, tzinfo=IST)
    monkeypatch.setattr(scheduler_jobs, "now_ist", lambda: holiday_dt)

    user = _make_user()
    repo = _FakeRepo(
        users=[user],
        holdings_by_user={user.id: [_make_holding(user.id, "TCS")]},
    )
    analyst = _FakeAnalyst()
    channel = _SpyChannel()

    skipped = await scheduler_jobs.run_brief_job(
        "pre_market",
        repo=repo,
        market_provider=_FakeMarketProvider(),
        analyst=analyst,
        channel=channel,
        force=False,
    )
    assert skipped.skipped is True
    assert skipped.skip_reason == "nse_holiday"
    assert analyst.brief_calls == []

    # Sunday weekly_review runs regardless of weekday holiday logic
    sunday_dt = datetime(2026, 12, 20, 18, 0, tzinfo=IST)
    assert date(2026, 12, 20).weekday() == 6
    monkeypatch.setattr(scheduler_jobs, "now_ist", lambda: sunday_dt)
    weekly = await scheduler_jobs.run_brief_job(
        "weekly_review",
        repo=repo,
        market_provider=_FakeMarketProvider(),
        analyst=analyst,
        channel=channel,
        force=False,
    )
    assert weekly.skipped is False
    assert weekly.briefs_sent == 1

    await scheduler_jobs.run_snapshot_cleanup_job(repo=repo, keep_days=14)
    assert repo.pruned_keep_days == [14]


def test_dockerfile_uses_single_uvicorn_worker() -> None:
    dockerfile_text = (ROOT_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "app.main:app" in dockerfile_text
    assert "--workers" in dockerfile_text
    assert '"1"' in dockerfile_text or "--workers 1" in dockerfile_text
