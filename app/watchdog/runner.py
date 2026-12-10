"""Watchdog tick orchestrator, snapshot persistence, and cooldown/escalation gate."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.db.models import AnomalyTrigger, MarketContext, PriceSnapshot, Quote, User
from app.db.repository import PortfolioRepository
from app.market.base import MarketDataProvider, get_sector_for_symbol
from app.time_utils import is_market_open, now_utc
from app.watchdog.rules import evaluate_rules

logger = logging.getLogger(__name__)

_QUANT_4 = Decimal("0.0001")

OnTriggersCallback = Callable[[User, list[AnomalyTrigger], MarketContext], Awaitable[Any]]


@dataclass
class WatchdogTickResult:
    """Summary returned by a single watchdog tick execution."""

    skipped: bool = False
    skip_reason: str | None = None
    symbols_fetched: int = 0
    snapshots_saved: int = 0
    users_checked: int = 0
    triggers_emitted: list[AnomalyTrigger] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def _to_decimal_4(value: float) -> Decimal:
    """Convert a float to a 4-decimal-place Decimal matching Postgres numeric(...,4)."""
    return Decimal(str(value)).quantize(_QUANT_4, rounding=ROUND_HALF_UP)


def _quote_to_snapshot(quote: Quote) -> PriceSnapshot:
    """Convert a live Quote model into a PriceSnapshot DB record."""
    return PriceSnapshot(
        tradingsymbol=quote.tradingsymbol,
        exchange="NSE",
        price=_to_decimal_4(quote.price),
        prev_close=_to_decimal_4(quote.prev_close),
        day_change_pct=_to_decimal_4(quote.day_change_pct),
        volume=quote.volume,
        avg_volume_20d=quote.avg_volume_20d,
        captured_at=quote.captured_at,
    )


def filter_triggers_by_cooldown(
    repo: PortfolioRepository,
    user: User,
    triggers: list[AnomalyTrigger],
    *,
    current_utc: datetime | None = None,
) -> list[AnomalyTrigger]:
    """Filter candidate triggers using deterministic dedupe keys and cooldown escalation."""
    if not triggers:
        return []

    ref_utc = current_utc if current_utc is not None else now_utc()
    cooldown_since = ref_utc - timedelta(minutes=user.cooldown_minutes)
    passing: list[AnomalyTrigger] = []

    for trigger in triggers:
        if repo.alert_exists_by_dedupe_key(trigger.dedupe_key):
            logger.debug("Dropping trigger %s: dedupe_key already exists", trigger.dedupe_key)
            continue

        recent = repo.get_recent_alerts(
            user.id,
            trigger.tradingsymbol,
            since_utc=cooldown_since,
        )
        if recent:
            max_recent_tier = max(alert.severity_tier for alert in recent)
            if trigger.severity_tier <= max_recent_tier:
                logger.debug(
                    "Dropping trigger %s: tier %d <= recent max tier %d within cooldown",
                    trigger.dedupe_key,
                    trigger.severity_tier,
                    max_recent_tier,
                )
                continue

        passing.append(trigger)

    return passing


async def run_watchdog_tick(
    repo: PortfolioRepository,
    market_provider: MarketDataProvider,
    on_triggers: OnTriggersCallback | None = None,
    *,
    force: bool = False,
) -> WatchdogTickResult:
    """Execute one deterministic watchdog sweep across all active users."""
    if not force and not is_market_open():
        logger.debug("Skipping watchdog tick: NSE market is closed")
        return WatchdogTickResult(skipped=True, skip_reason="market_closed")

    active_users = repo.get_active_users()
    if not active_users:
        logger.info("Skipping watchdog tick: no active users")
        return WatchdogTickResult(skipped=True, skip_reason="no_active_users")

    symbols = repo.get_all_tracked_symbols()
    if not symbols:
        logger.info("Skipping watchdog tick: no tracked symbols")
        return WatchdogTickResult(skipped=True, skip_reason="no_tracked_symbols")

    quotes = await market_provider.fetch_quotes(symbols)
    if not quotes:
        logger.warning("Watchdog tick received zero quotes for %d tracked symbols", len(symbols))
        return WatchdogTickResult(skipped=True, skip_reason="no_quotes")

    sectors: set[str] = set()
    for sym, quote in quotes.items():
        sector = quote.sector or get_sector_for_symbol(sym)
        if sector:
            sectors.add(sector)

    market_context = await market_provider.fetch_market_context(sectors)

    # Persist snapshots once per tick before evaluating rules (§8.2 step 4).
    snapshots = [_quote_to_snapshot(quote) for quote in quotes.values()]
    repo.insert_price_snapshots(snapshots)

    snapshots_30m: dict[str, PriceSnapshot | None] = {}
    for symbol in quotes:
        try:
            snapshots_30m[symbol] = repo.get_snapshot_around_minutes_ago(
                symbol,
                minutes=30,
                tolerance_minutes=10,
            )
        except Exception as exc:
            logger.warning("Failed to load 30m snapshot for %s: %s", symbol, exc)
            snapshots_30m[symbol] = None

    result = WatchdogTickResult(
        symbols_fetched=len(quotes),
        snapshots_saved=len(snapshots),
    )

    for user in active_users:
        result.users_checked += 1
        try:
            holdings = repo.get_user_holdings(user.id)
            if not holdings:
                continue

            candidates = evaluate_rules(
                user=user,
                holdings=holdings,
                quotes=quotes,
                snapshots_30m=snapshots_30m,
                market_context=market_context,
            )
            passing = filter_triggers_by_cooldown(repo=repo, user=user, triggers=candidates)
            if passing:
                result.triggers_emitted.extend(passing)
                if on_triggers is not None:
                    await on_triggers(user, passing, market_context)
        except Exception as exc:
            logger.exception("Watchdog tick failed for user %s: %s", user.id, exc)
            result.errors[str(user.id)] = str(exc)

    return result
