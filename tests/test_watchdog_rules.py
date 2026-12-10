"""Unit tests for deterministic watchdog rules, dust guard, cooldowns, and runner."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.db.models import (
    AlertRecord,
    AnomalyTrigger,
    Holding,
    MarketContext,
    PriceSnapshot,
    Quote,
    User,
)
from app.market.base import MarketDataProvider
from app.time_utils import now_utc
from app.watchdog import runner as runner_mod
from app.watchdog.rules import evaluate_rules
from app.watchdog.runner import filter_triggers_by_cooldown, run_watchdog_tick


def _make_user(
    *,
    user_id: UUID | None = None,
    alert_pct: str = "3.00",
    rapid_pct: str = "2.00",
    alert_inr: str = "5000.00",
    vol_mult: str = "2.50",
    cooldown_minutes: int = 180,
) -> User:
    return User(
        id=user_id or uuid4(),
        display_name="Adit",
        whatsapp_phone="919876543210",
        alert_pct_threshold=Decimal(alert_pct),
        rapid_move_pct_threshold=Decimal(rapid_pct),
        alert_inr_threshold=Decimal(alert_inr),
        volume_multiplier=Decimal(vol_mult),
        cooldown_minutes=cooldown_minutes,
    )


def _make_holding(
    user_id: UUID,
    symbol: str = "RELIANCE",
    *,
    qty: str = "10",
    avg_price: str = "1000",
    sector: str | None = "ENERGY",
) -> Holding:
    return Holding(
        user_id=user_id,
        tradingsymbol=symbol,
        exchange="NSE",
        sector=sector,
        quantity=Decimal(qty),
        average_price=Decimal(avg_price),
    )


def _make_quote(
    symbol: str = "RELIANCE",
    *,
    price: float = 1000.0,
    prev_close: float = 1000.0,
    day_change_pct: float | None = None,
    volume: int | None = 100_000,
    avg_volume_20d: int | None = 100_000,
    sector: str | None = "ENERGY",
) -> Quote:
    pct = (
        day_change_pct
        if day_change_pct is not None
        else ((price - prev_close) / prev_close) * 100.0
    )
    return Quote(
        tradingsymbol=symbol,
        price=price,
        prev_close=prev_close,
        day_change_pct=pct,
        volume=volume,
        avg_volume_20d=avg_volume_20d,
        sector=sector,
    )


def _make_context() -> MarketContext:
    return MarketContext(
        nifty50_pct=0.45,
        india_vix=13.8,
        sector_changes={"ENERGY": -0.8, "IT": 1.2, "BANK": -0.3},
    )


# ─────────────── RULES TESTS ───────────────


@pytest.mark.parametrize(
    ("day_pct", "expected_tier"),
    [
        (-2.99, None),
        (3.00, 1),
        (-3.50, 1),
        (-5.01, 2),
        (5.50, 2),
        (-8.01, 3),
        (9.00, 3),
    ],
)
def test_rule_a_intraday_pct_tiers(day_pct: float, expected_tier: int | None) -> None:
    user = _make_user(alert_pct="3.00", alert_inr="999999.00")
    holding = _make_holding(user.id, "TCS", qty="10", avg_price="3800", sector="IT")
    prev = 4000.0
    price = prev * (1.0 + day_pct / 100.0)
    quotes = {
        "TCS": _make_quote("TCS", price=price, prev_close=prev, day_change_pct=day_pct, sector="IT")
    }

    triggers = evaluate_rules(
        user,
        [holding],
        quotes,
        {"TCS": None},
        _make_context(),
        ist_date="2026-12-10",
    )

    if expected_tier is None:
        assert triggers == []
    else:
        assert len(triggers) == 1
        t = triggers[0]
        assert t.alert_type == "intraday_pct"
        assert t.severity_tier == expected_tier
        assert t.dedupe_key == f"{user.id}:TCS:2026-12-10:intraday_pct:t{expected_tier}"
        assert t.sector == "IT"
        assert t.sector_change_pct == pytest.approx(1.2)
        assert t.nifty50_pct == pytest.approx(0.45)


def test_rule_b_rapid_move_tiers_and_missing_snapshot() -> None:
    user = _make_user(alert_pct="5.00", rapid_pct="2.00", alert_inr="999999.00")
    holding = _make_holding(user.id, "INFY", qty="10", avg_price="1400", sector="IT")
    # Day change is +2.5% (below 5% intraday threshold), 30m jump from 1500 -> 1535 (+2.333%)
    quotes = {
        "INFY": _make_quote(
            "INFY", price=1535.0, prev_close=1497.56, day_change_pct=2.5, sector="IT"
        )
    }
    snap_t1 = PriceSnapshot(
        tradingsymbol="INFY",
        price=Decimal("1500.00"),
        prev_close=Decimal("1497.56"),
        day_change_pct=Decimal("0.16"),
    )

    triggers_t1 = evaluate_rules(
        user, [holding], quotes, {"INFY": snap_t1}, _make_context(), ist_date="2026-12-10"
    )
    assert len(triggers_t1) == 1
    assert triggers_t1[0].alert_type == "rapid_move"
    assert triggers_t1[0].severity_tier == 1
    assert triggers_t1[0].change_30m_pct == pytest.approx(((1535.0 - 1500.0) / 1500.0) * 100.0)

    # 30m drop >= 2 * rapid_pct (4.0%) -> Tier 2
    snap_t2 = PriceSnapshot(
        tradingsymbol="INFY",
        price=Decimal("1605.00"),
        prev_close=Decimal("1497.56"),
        day_change_pct=Decimal("7.17"),
    )
    triggers_t2 = evaluate_rules(
        user, [holding], quotes, {"INFY": snap_t2}, _make_context(), ist_date="2026-12-10"
    )
    assert len(triggers_t2) == 1
    assert triggers_t2[0].alert_type == "rapid_move"
    assert triggers_t2[0].severity_tier == 2

    # Missing 30m snapshot -> no rapid_move trigger
    triggers_none = evaluate_rules(
        user, [holding], quotes, {"INFY": None}, _make_context(), ist_date="2026-12-10"
    )
    assert triggers_none == []


@pytest.mark.parametrize(
    ("qty", "price", "prev_close", "expected_tier"),
    [
        ("1000", 504.9, 500.0, None),      # +4900 INR -> below 5000 threshold
        ("1000", 505.5, 500.0, 1),         # +5500 INR (+1.1%) -> Tier 1
        ("1000", 489.0, 500.0, 2),         # -11000 INR (-2.2%) -> Tier 2
        ("1000", 516.0, 500.0, 3),         # +16000 INR (+3.2%) -> Tier 3
    ],
)
def test_rule_c_inr_impact_tiers(
    qty: str,
    price: float,
    prev_close: float,
    expected_tier: int | None,
) -> None:
    user = _make_user(alert_pct="5.00", alert_inr="5000.00")
    holding = _make_holding(user.id, "HDFCBANK", qty=qty, avg_price="450", sector="BANK")
    day_pct = ((price - prev_close) / prev_close) * 100.0
    quotes = {
        "HDFCBANK": _make_quote(
            "HDFCBANK", price=price, prev_close=prev_close, day_change_pct=day_pct, sector="BANK"
        )
    }

    triggers = evaluate_rules(
        user, [holding], quotes, {"HDFCBANK": None}, _make_context(), ist_date="2026-12-10"
    )
    if expected_tier is None:
        assert triggers == []
    else:
        assert len(triggers) == 1
        assert triggers[0].alert_type == "inr_impact"
        assert triggers[0].severity_tier == expected_tier
        assert triggers[0].day_pnl_inr == pytest.approx((price - prev_close) * float(qty))


def test_rule_d_volume_spike() -> None:
    user = _make_user(alert_pct="4.00", alert_inr="50000.00", vol_mult="2.50")
    holding = _make_holding(user.id, "SBIN", qty="10", avg_price="700", sector="BANK")

    # Volume 3.0x AND abs(day_change_pct) >= 1.5 -> triggers volume_spike Tier 1
    quotes_trigger = {
        "SBIN": _make_quote(
            "SBIN",
            price=814.4,
            prev_close=800.0,
            day_change_pct=1.8,
            volume=300_000,
            avg_volume_20d=100_000,
            sector="BANK",
        )
    }
    triggers = evaluate_rules(
        user, [holding], quotes_trigger, {}, _make_context(), ist_date="2026-12-10"
    )
    assert len(triggers) == 1
    assert triggers[0].alert_type == "volume_spike"
    assert triggers[0].severity_tier == 1
    assert triggers[0].volume_ratio == pytest.approx(3.0)

    # Volume 4.0x BUT abs(day_change_pct) < 1.5 -> suppressed
    quotes_flat = {
        "SBIN": _make_quote(
            "SBIN",
            price=808.0,
            prev_close=800.0,
            day_change_pct=1.0,
            volume=400_000,
            avg_volume_20d=100_000,
            sector="BANK",
        )
    }
    assert evaluate_rules(user, [holding], quotes_flat, {}, _make_context()) == []


def test_rule_priority_emits_at_most_one_trigger_per_symbol() -> None:
    user = _make_user(
        alert_pct="3.00",
        rapid_pct="2.00",
        alert_inr="5000.00",
        vol_mult="2.50",
    )
    holding = _make_holding(user.id, "RELIANCE", qty="100", avg_price="1000")
    # Matches ALL 4 rules simultaneously
    quotes = {
        "RELIANCE": _make_quote(
            "RELIANCE",
            price=1060.0,
            prev_close=1000.0,
            day_change_pct=6.0,
            volume=500_000,
            avg_volume_20d=100_000,
        )
    }
    snap = PriceSnapshot(
        tradingsymbol="RELIANCE",
        price=Decimal("1000.0"),
        prev_close=Decimal("1000.0"),
        day_change_pct=Decimal("0.0"),
    )

    triggers = evaluate_rules(user, [holding], quotes, {"RELIANCE": snap}, _make_context())
    assert len(triggers) == 1
    assert triggers[0].alert_type == "intraday_pct"

    # Without intraday_pct (raise threshold to 10%), rapid_move wins over inr_impact & volume_spike
    user_no_pct = _make_user(alert_pct="10.00", rapid_pct="2.00", alert_inr="5000.00")
    triggers_b = evaluate_rules(user_no_pct, [holding], quotes, {"RELIANCE": snap}, _make_context())
    assert len(triggers_b) == 1
    assert triggers_b[0].alert_type == "rapid_move"

    # Without rapid_move too, inr_impact wins over volume_spike
    triggers_c = evaluate_rules(user_no_pct, [holding], quotes, {"RELIANCE": None}, _make_context())
    assert len(triggers_c) == 1
    assert triggers_c[0].alert_type == "inr_impact"


def test_dust_guard_skips_volume_spike_and_intraday_tier1_under_1000_inr() -> None:
    user = _make_user(alert_pct="3.00", vol_mult="2.50")
    # 5 shares * 150 = ₹750 (< ₹1,000 dust position)
    dust_holding = _make_holding(user.id, "YESBANK", qty="5", avg_price="140", sector="BANK")

    # Tier 1 intraday_pct (-3.5%) on < ₹1,000 -> skipped (and volume_spike also skipped)
    q_tier1 = {
        "YESBANK": _make_quote(
            "YESBANK",
            price=150.0,
            prev_close=155.44,
            day_change_pct=-3.5,
            volume=400_000,
            avg_volume_20d=100_000,
            sector="BANK",
        )
    }
    assert evaluate_rules(user, [dust_holding], q_tier1, {}, _make_context()) == []

    # volume_spike only on < ₹1,000 -> skipped
    q_vol = {
        "YESBANK": _make_quote(
            "YESBANK",
            price=150.0,
            prev_close=147.05,
            day_change_pct=2.0,
            volume=400_000,
            avg_volume_20d=100_000,
            sector="BANK",
        )
    }
    assert evaluate_rules(user, [dust_holding], q_vol, {}, _make_context()) == []

    # Tier 2 intraday_pct (-6.0%) on < ₹1,000 -> NOT skipped by noise guard
    q_tier2 = {
        "YESBANK": _make_quote(
            "YESBANK",
            price=150.0,
            prev_close=159.57,
            day_change_pct=-6.0,
            sector="BANK",
        )
    }
    triggers_t2 = evaluate_rules(user, [dust_holding], q_tier2, {}, _make_context())
    assert len(triggers_t2) == 1
    assert triggers_t2[0].alert_type == "intraday_pct"
    assert triggers_t2[0].severity_tier == 2

    # Exactly ₹1,000 (10 * 100 = 1000) is NOT < 1000 -> Tier 1 fires
    non_dust = _make_holding(user.id, "YESBANK", qty="10", avg_price="95", sector="BANK")
    q_boundary = {
        "YESBANK": _make_quote("YESBANK", price=100.0, prev_close=103.63, day_change_pct=-3.5)
    }
    triggers_boundary = evaluate_rules(user, [non_dust], q_boundary, {}, _make_context())
    assert len(triggers_boundary) == 1
    assert triggers_boundary[0].position_value_inr == pytest.approx(1000.0)


def test_portfolio_weight_and_missing_quote_handling() -> None:
    user = _make_user(alert_pct="3.00")
    h1 = _make_holding(user.id, "TCS", qty="10", avg_price="3000", sector="IT")       # 40,000 val
    h2 = _make_holding(user.id, "INFY", qty="10", avg_price="1500", sector="IT")      # 10,000 val
    h3 = _make_holding(user.id, "NOQUOTE", qty="50", avg_price="500", sector=None)    # missing
    quotes = {
        "TCS": _make_quote(
            "TCS", price=4000.0, prev_close=3846.15, day_change_pct=4.0, sector="IT"
        ),
        "INFY": _make_quote(
            "INFY", price=1000.0, prev_close=1000.0, day_change_pct=0.0, sector="IT"
        ),
    }

    triggers = evaluate_rules(user, [h1, h2, h3], quotes, {}, _make_context())
    assert len(triggers) == 1
    t = triggers[0]
    assert t.tradingsymbol == "TCS"
    assert t.position_value_inr == pytest.approx(40_000.0)
    assert t.portfolio_weight_pct == pytest.approx(80.0)
    assert t.total_pnl_inr == pytest.approx(10_000.0)


# ─────────────── RUNNER & COOLDOWN TESTS ───────────────


class _FakeWatchdogRepo:
    """In-memory PortfolioRepository stub for testing watchdog runner & cooldowns."""

    def __init__(
        self,
        users: list[User],
        holdings_by_user: dict[UUID, list[Holding]],
        *,
        failing_user_id: UUID | None = None,
    ) -> None:
        self.users = users
        self.holdings_by_user = holdings_by_user
        self.failing_user_id = failing_user_id
        self.saved_snapshots: list[PriceSnapshot] = []
        self.snapshots_30m: dict[str, PriceSnapshot | None] = {}
        self.alerts: list[AlertRecord] = []
        self.call_log: list[str] = []

    def get_active_users(self) -> list[User]:
        return [u for u in self.users if u.active]

    def get_all_tracked_symbols(self) -> list[str]:
        active_ids = {u.id for u in self.get_active_users()}
        symbols: set[str] = set()
        for uid, items in self.holdings_by_user.items():
            if uid in active_ids:
                for h in items:
                    if h.quantity > 0:
                        symbols.add(h.tradingsymbol)
        return sorted(symbols)

    def insert_price_snapshots(self, snapshots: list[PriceSnapshot]) -> None:
        self.call_log.append("insert_price_snapshots")
        self.saved_snapshots.extend(snapshots)

    def get_snapshot_around_minutes_ago(
        self,
        symbol: str,
        minutes: int = 30,
        tolerance_minutes: int = 10,
    ) -> PriceSnapshot | None:
        self.call_log.append(f"get_snapshot_around_minutes_ago:{symbol}")
        return self.snapshots_30m.get(symbol)

    def get_user_holdings(self, user_id: UUID) -> list[Holding]:
        self.call_log.append(f"get_user_holdings:{user_id}")
        if self.failing_user_id == user_id:
            raise RuntimeError("Simulated DB failure for user")
        return self.holdings_by_user.get(user_id, [])

    def alert_exists_by_dedupe_key(self, dedupe_key: str) -> bool:
        return any(a.dedupe_key == dedupe_key for a in self.alerts)

    def get_recent_alerts(
        self,
        user_id: UUID,
        symbol: str,
        since_utc: datetime,
    ) -> list[AlertRecord]:
        return [
            a
            for a in self.alerts
            if a.user_id == user_id
            and a.tradingsymbol == symbol
            and a.created_at is not None
            and a.created_at >= since_utc
        ]

    def record_alert(self, alert: AlertRecord) -> AlertRecord:
        self.alerts.append(alert)
        return alert


class _FakeMarketProvider(MarketDataProvider):
    def __init__(self, quotes: dict[str, Quote], context: MarketContext) -> None:
        self.quotes = quotes
        self.context = context
        self.fetch_quotes_calls = 0

    async def fetch_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        self.fetch_quotes_calls += 1
        return {sym: self.quotes[sym] for sym in symbols if sym in self.quotes}

    async def fetch_market_context(self, sectors: set[str]) -> MarketContext:
        return self.context


def test_cooldown_suppression_and_tier_escalation() -> None:
    user = _make_user(alert_pct="3.00", cooldown_minutes=180)
    holding = _make_holding(user.id, "RELIANCE", qty="10", avg_price="1000")
    repo = _FakeWatchdogRepo([user], {user.id: [holding]})
    ctx = _make_context()
    base_time = now_utc()

    # Step 1: -3.5% triggers intraday_pct Tier 1
    q_t1 = {
        "RELIANCE": _make_quote("RELIANCE", price=965.0, prev_close=1000.0, day_change_pct=-3.5)
    }
    cand_t1 = evaluate_rules(user, [holding], q_t1, {}, ctx, ist_date="2026-12-10")
    passed_t1 = filter_triggers_by_cooldown(repo, user, cand_t1, current_utc=base_time)  # type: ignore[arg-type]
    assert len(passed_t1) == 1
    assert passed_t1[0].severity_tier == 1

    # Persist Tier 1 alert
    repo.record_alert(
        AlertRecord(
            user_id=user.id,
            dedupe_key=passed_t1[0].dedupe_key,
            tradingsymbol="RELIANCE",
            alert_type="intraday_pct",
            severity_tier=1,
            trigger_payload={},
            message_body="Tier 1 alert",
            delivery_status="sent",
            created_at=base_time,
        )
    )

    # Step 2: Re-run 5 min later at -3.5% -> dropped by dedupe_key
    cand_dup = evaluate_rules(user, [holding], q_t1, {}, ctx, ist_date="2026-12-10")
    assert (
        filter_triggers_by_cooldown(
            repo, user, cand_dup, current_utc=base_time + timedelta(minutes=5)  # type: ignore[arg-type]
        )
        == []
    )

    # Step 3: Different Tier 1 rule (rapid_move T1) within cooldown -> suppressed by recent T1
    user_rapid = _make_user(
        user_id=user.id, alert_pct="10.00", rapid_pct="2.00", cooldown_minutes=180
    )
    snap = PriceSnapshot(
        tradingsymbol="RELIANCE",
        price=Decimal("1000.0"),
        prev_close=Decimal("1000.0"),
        day_change_pct=Decimal("0.0"),
    )
    cand_rapid = evaluate_rules(
        user_rapid, [holding], q_t1, {"RELIANCE": snap}, ctx, ist_date="2026-12-10"
    )
    assert len(cand_rapid) == 1 and cand_rapid[0].alert_type == "rapid_move"
    assert (
        filter_triggers_by_cooldown(
            repo, user_rapid, cand_rapid, current_utc=base_time + timedelta(minutes=10)  # type: ignore[arg-type]
        )
        == []
    )

    # Step 4: Escalation from -3.5% (Tier 1) to -5.5% (Tier 2) within cooldown -> PASSES!
    q_t2 = {
        "RELIANCE": _make_quote("RELIANCE", price=945.0, prev_close=1000.0, day_change_pct=-5.5)
    }
    cand_t2 = evaluate_rules(user, [holding], q_t2, {}, ctx, ist_date="2026-12-10")
    passed_t2 = filter_triggers_by_cooldown(
        repo, user, cand_t2, current_utc=base_time + timedelta(minutes=15)  # type: ignore[arg-type]
    )
    assert len(passed_t2) == 1
    assert passed_t2[0].alert_type == "intraday_pct"
    assert passed_t2[0].severity_tier == 2

    # Step 5: Once cooldown expires (>180m), rapid_move T1 passes; same-day T1 dedupe stays blocked
    passed_after_cd = filter_triggers_by_cooldown(
        repo, user_rapid, cand_rapid, current_utc=base_time + timedelta(minutes=185)  # type: ignore[arg-type]
    )
    assert len(passed_after_cd) == 1
    assert passed_after_cd[0].alert_type == "rapid_move"
    assert (
        filter_triggers_by_cooldown(
            repo, user, cand_dup, current_utc=base_time + timedelta(minutes=185)  # type: ignore[arg-type]
        )
        == []
    )


async def test_runner_skips_when_market_closed_unless_forced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "is_market_open", lambda: False)
    user = _make_user()
    holding = _make_holding(user.id, "TCS", qty="10", avg_price="3500", sector="IT")
    repo = _FakeWatchdogRepo([user], {user.id: [holding]})
    provider = _FakeMarketProvider(
        {
            "TCS": _make_quote(
                "TCS", price=4200.0, prev_close=4000.0, day_change_pct=5.0, sector="IT"
            )
        },
        _make_context(),
    )

    res_closed = await run_watchdog_tick(repo, provider)  # type: ignore[arg-type]
    assert res_closed.skipped is True
    assert res_closed.skip_reason == "market_closed"
    assert provider.fetch_quotes_calls == 0

    captured: list[tuple[User, list[AnomalyTrigger], MarketContext]] = []

    async def _on_triggers(u: User, trigs: list[AnomalyTrigger], ctx: MarketContext) -> None:
        captured.append((u, trigs, ctx))

    res_forced = await run_watchdog_tick(repo, provider, _on_triggers, force=True)  # type: ignore[arg-type]
    assert res_forced.skipped is False
    assert res_forced.snapshots_saved == 1
    assert len(res_forced.triggers_emitted) == 1
    assert len(captured) == 1
    assert captured[0][1][0].tradingsymbol == "TCS"


async def test_runner_persists_snapshots_before_eval_and_isolates_user_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "is_market_open", lambda: True)

    user_fail = _make_user()
    user_ok = _make_user()
    h_fail = _make_holding(user_fail.id, "INFY", qty="10", avg_price="1400", sector="IT")
    h_ok = _make_holding(user_ok.id, "RELIANCE", qty="10", avg_price="1000", sector="ENERGY")

    repo = _FakeWatchdogRepo(
        [user_fail, user_ok],
        {user_fail.id: [h_fail], user_ok.id: [h_ok]},
        failing_user_id=user_fail.id,
    )
    provider = _FakeMarketProvider(
        {
            "INFY": _make_quote("INFY", price=1600.0, prev_close=1500.0, sector="IT"),
            "RELIANCE": _make_quote("RELIANCE", price=950.0, prev_close=1000.0, sector="ENERGY"),
        },
        _make_context(),
    )

    callback_users: list[UUID] = []

    async def _on_triggers(u: User, trigs: list[AnomalyTrigger], _ctx: MarketContext) -> None:
        callback_users.append(u.id)
        for t in trigs:
            repo.record_alert(
                AlertRecord(
                    user_id=u.id,
                    dedupe_key=t.dedupe_key,
                    tradingsymbol=t.tradingsymbol,
                    alert_type=t.alert_type,
                    severity_tier=t.severity_tier,
                    trigger_payload={},
                    message_body="Sent",
                    delivery_status="dry_run",
                    created_at=now_utc(),
                )
            )

    result = await run_watchdog_tick(repo, provider, _on_triggers)  # type: ignore[arg-type]

    # Snapshots persisted once per tick BEFORE user rules evaluation
    assert repo.call_log[0] == "insert_price_snapshots"
    assert result.snapshots_saved == 2
    assert result.users_checked == 2

    # User 1 failure isolated; User 2 processed cleanly
    assert str(user_fail.id) in result.errors
    assert callback_users == [user_ok.id]
    assert len(result.triggers_emitted) == 1
    assert result.triggers_emitted[0].tradingsymbol == "RELIANCE"
    assert len(repo.alerts) == 1
    assert repo.alerts[0].severity_tier == 1

    # Second tick immediately after suppresses duplicate alert via dedupe_key
    result_second = await run_watchdog_tick(repo, provider, _on_triggers)  # type: ignore[arg-type]
    assert result_second.triggers_emitted == []


async def test_runner_isolates_on_triggers_callback_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "is_market_open", lambda: True)
    u1 = _make_user()
    u2 = _make_user()
    repo = _FakeWatchdogRepo(
        [u1, u2],
        {
            u1.id: [_make_holding(u1.id, "TCS", qty="10", avg_price="3500", sector="IT")],
            u2.id: [_make_holding(u2.id, "SBIN", qty="10", avg_price="700", sector="BANK")],
        },
    )
    provider = _FakeMarketProvider(
        {
            "TCS": _make_quote("TCS", price=3800.0, prev_close=4000.0, sector="IT"),
            "SBIN": _make_quote("SBIN", price=760.0, prev_close=800.0, sector="BANK"),
        },
        _make_context(),
    )

    delivered_to: list[UUID] = []

    async def _flaky_callback(u: User, _trigs: list[AnomalyTrigger], _ctx: MarketContext) -> None:
        if u.id == u1.id:
            raise RuntimeError("WhatsApp transport error")
        delivered_to.append(u.id)

    result = await run_watchdog_tick(repo, provider, _flaky_callback)  # type: ignore[arg-type]
    assert str(u1.id) in result.errors
    assert delivered_to == [u2.id]
