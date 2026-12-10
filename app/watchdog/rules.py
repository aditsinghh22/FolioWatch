"""Pure deterministic anomaly detection rules for the FolioWatch Watchdog."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from app.db.models import AnomalyTrigger, Holding, MarketContext, PriceSnapshot, Quote, User
from app.market.base import get_sector_for_symbol
from app.time_utils import today_ist_str

AlertRuleType = Literal["intraday_pct", "rapid_move", "inr_impact", "volume_spike"]

DUST_POSITION_INR = 1000.0
VOLUME_SPIKE_MIN_DAY_CHANGE_PCT = 1.5


def build_dedupe_key(
    user_id: UUID,
    tradingsymbol: str,
    ist_date: str,
    alert_type: AlertRuleType,
    severity_tier: int,
) -> str:
    """Build the deterministic daily dedupe key for an intraday anomaly trigger."""
    return f"{user_id}:{tradingsymbol}:{ist_date}:{alert_type}:t{severity_tier}"


def _evaluate_holding_rule(
    user: User,
    day_change_pct: float,
    change_30m_pct: float | None,
    day_pnl_inr: float,
    volume_ratio: float | None,
    position_val: float,
) -> tuple[AlertRuleType, int] | None:
    """Evaluate the 4 anomaly rules in priority order and apply the dust noise guard."""
    is_dust = position_val < DUST_POSITION_INR

    # Rule A — intraday_pct
    pct_threshold = float(user.alert_pct_threshold)
    abs_day_pct = abs(day_change_pct)
    if abs_day_pct >= pct_threshold:
        if abs_day_pct >= pct_threshold * 2.67:
            tier = 3
        elif abs_day_pct >= pct_threshold * 1.67:
            tier = 2
        else:
            tier = 1
        if not (is_dust and tier == 1):
            return ("intraday_pct", tier)

    # Rule B — rapid_move
    rapid_threshold = float(user.rapid_move_pct_threshold)
    if change_30m_pct is not None:
        abs_30m = abs(change_30m_pct)
        if abs_30m >= rapid_threshold:
            tier = 2 if abs_30m >= rapid_threshold * 2.0 else 1
            return ("rapid_move", tier)

    # Rule C — inr_impact
    inr_threshold = float(user.alert_inr_threshold)
    abs_inr = abs(day_pnl_inr)
    if abs_inr >= inr_threshold:
        if abs_inr >= inr_threshold * 3.0:
            tier = 3
        elif abs_inr >= inr_threshold * 2.0:
            tier = 2
        else:
            tier = 1
        return ("inr_impact", tier)

    # Rule D — volume_spike
    vol_multiplier = float(user.volume_multiplier)
    if (
        not is_dust
        and volume_ratio is not None
        and volume_ratio >= vol_multiplier
        and abs_day_pct >= VOLUME_SPIKE_MIN_DAY_CHANGE_PCT
    ):
        return ("volume_spike", 1)

    return None


def evaluate_rules(
    user: User,
    holdings: list[Holding],
    quotes: dict[str, Quote],
    snapshots_30m: dict[str, PriceSnapshot | None],
    market_context: MarketContext,
    *,
    ist_date: str | None = None,
) -> list[AnomalyTrigger]:
    """Evaluate deterministic watchdog rules for one user's cached holdings.

    Emits at most one highest-priority AnomalyTrigger per (user, symbol).
    """
    active_items: list[tuple[Holding, Quote]] = []
    for holding in holdings:
        if holding.quantity <= 0:
            continue
        quote = quotes.get(holding.tradingsymbol)
        if quote is None or quote.price <= 0 or quote.prev_close <= 0:
            continue
        active_items.append((holding, quote))

    if not active_items:
        return []

    total_val = sum(float(h.quantity) * q.price for h, q in active_items)
    if total_val <= 0:
        return []

    resolved_ist_date = ist_date if ist_date is not None else today_ist_str()
    triggers: list[AnomalyTrigger] = []
    seen_symbols: set[str] = set()

    for holding, quote in active_items:
        symbol = holding.tradingsymbol
        if symbol in seen_symbols:
            continue

        qty = float(holding.quantity)
        avg_price = float(holding.average_price)
        position_val = qty * quote.price
        weight_pct = (position_val / total_val) * 100.0
        day_pnl_inr = (quote.price - quote.prev_close) * qty
        total_pnl_inr = (quote.price - avg_price) * qty

        snap = snapshots_30m.get(symbol)
        change_30m_pct: float | None = None
        if snap is not None:
            snap_price = float(snap.price)
            if snap_price > 0:
                change_30m_pct = ((quote.price - snap_price) / snap_price) * 100.0

        volume_ratio: float | None = None
        if (
            quote.volume is not None
            and quote.avg_volume_20d is not None
            and quote.avg_volume_20d > 0
        ):
            volume_ratio = quote.volume / quote.avg_volume_20d

        rule_match = _evaluate_holding_rule(
            user=user,
            day_change_pct=quote.day_change_pct,
            change_30m_pct=change_30m_pct,
            day_pnl_inr=day_pnl_inr,
            volume_ratio=volume_ratio,
            position_val=position_val,
        )
        if rule_match is None:
            continue

        alert_type, severity_tier = rule_match
        seen_symbols.add(symbol)

        sector = holding.sector or quote.sector or get_sector_for_symbol(symbol)
        sector_change_pct = (
            market_context.sector_changes.get(sector) if sector is not None else None
        )

        triggers.append(
            AnomalyTrigger(
                user_id=user.id,
                tradingsymbol=symbol,
                alert_type=alert_type,
                severity_tier=severity_tier,
                dedupe_key=build_dedupe_key(
                    user_id=user.id,
                    tradingsymbol=symbol,
                    ist_date=resolved_ist_date,
                    alert_type=alert_type,
                    severity_tier=severity_tier,
                ),
                current_price=quote.price,
                prev_close=quote.prev_close,
                day_change_pct=quote.day_change_pct,
                change_30m_pct=change_30m_pct,
                quantity=qty,
                average_price=avg_price,
                position_value_inr=position_val,
                portfolio_weight_pct=weight_pct,
                day_pnl_inr=day_pnl_inr,
                total_pnl_inr=total_pnl_inr,
                volume_ratio=volume_ratio,
                sector=sector,
                sector_change_pct=sector_change_pct,
                nifty50_pct=market_context.nifty50_pct,
            )
        )

    return triggers
