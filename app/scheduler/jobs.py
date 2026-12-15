"""APScheduler IST job definitions and orchestration helpers for FolioWatch."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.analyst.gemini_agent import GeminiAnalyst
from app.channels.base import NotificationChannel
from app.channels.whatsapp import WhatsAppChannel
from app.db.models import AlertRecord, AnomalyTrigger, MarketContext, Quote, User
from app.db.repository import PortfolioRepository
from app.market.base import MarketDataProvider, get_sector_for_symbol
from app.market.yfinance_provider import YFinanceMarketDataProvider
from app.time_utils import IST, is_nse_holiday, now_ist, today_ist_str
from app.watchdog.runner import OnTriggersCallback, WatchdogTickResult, run_watchdog_tick

logger = logging.getLogger(__name__)

BriefType = Literal["pre_market", "post_market", "weekly_review"]

JOB_WATCHDOG_TICK = "watchdog_tick"
JOB_PRE_MARKET_BRIEF = "pre_market_brief"
JOB_POST_MARKET_WRAP = "post_market_wrap"
JOB_WEEKLY_REVIEW = "weekly_review"
JOB_SNAPSHOT_CLEANUP = "snapshot_cleanup"


@dataclass
class BriefRunResult:
    """Summary returned by a scheduled or manual portfolio brief sweep."""

    brief_type: BriefType
    skipped: bool = False
    skip_reason: str | None = None
    users_checked: int = 0
    briefs_sent: int = 0
    errors: dict[str, str] = field(default_factory=dict)


def build_on_triggers_callback(
    *,
    repo: PortfolioRepository,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
) -> OnTriggersCallback:
    """Create the async callback invoked when watchdog triggers pass cooldown."""

    async def _on_triggers(
        user: User,
        triggers: list[AnomalyTrigger],
        market_context: MarketContext,
    ) -> None:
        for trigger in triggers:
            try:
                message_body = await analyst.generate_anomaly_alert(
                    user=user,
                    trigger=trigger,
                    market_context=market_context,
                )
                alert = AlertRecord(
                    user_id=user.id,
                    dedupe_key=trigger.dedupe_key,
                    tradingsymbol=trigger.tradingsymbol,
                    alert_type=trigger.alert_type,
                    severity_tier=trigger.severity_tier,
                    trigger_payload=trigger.model_dump(mode="json"),
                    message_body=message_body,
                    delivery_status="pending",
                )
                saved = await asyncio.to_thread(repo.record_alert, alert)
                header = f"FolioWatch Alert • {trigger.tradingsymbol}"
                try:
                    send_result = await channel.send_message(
                        user,
                        message_body,
                        is_proactive=True,
                        header_title=header,
                    )
                    if saved.id is not None:
                        await asyncio.to_thread(
                            repo.update_alert_delivery,
                            saved.id,
                            send_result.status,
                            send_result.provider_message_id,
                            send_result.error_detail,
                        )
                except Exception as send_exc:
                    logger.exception(
                        "Failed delivering alert %s for user %s: %s",
                        trigger.dedupe_key,
                        user.id,
                        send_exc,
                    )
                    if saved.id is not None:
                        await asyncio.to_thread(
                            repo.update_alert_delivery,
                            saved.id,
                            "failed",
                            None,
                            str(send_exc),
                        )
            except Exception as exc:
                logger.exception(
                    "Failed generating or recording alert %s for user %s: %s",
                    trigger.dedupe_key,
                    user.id,
                    exc,
                )

    return _on_triggers


async def run_watchdog_job(
    *,
    repo: PortfolioRepository,
    market_provider: MarketDataProvider,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    force: bool = False,
) -> WatchdogTickResult:
    """Run one watchdog sweep and dispatch Gemini alerts for passing triggers."""
    on_triggers = build_on_triggers_callback(
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    return await run_watchdog_tick(
        repo=repo,
        market_provider=market_provider,
        on_triggers=on_triggers,
        force=force,
    )


async def run_brief_job(
    brief_type: BriefType,
    *,
    repo: PortfolioRepository,
    market_provider: MarketDataProvider,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    force: bool = False,
) -> BriefRunResult:
    """Generate and deliver a scheduled or manual brief across all active users."""
    ist_today = now_ist().date()
    if not force and brief_type in ("pre_market", "post_market"):
        if ist_today.weekday() > 4:
            logger.info("Skipping %s brief: weekend", brief_type)
            return BriefRunResult(brief_type=brief_type, skipped=True, skip_reason="weekend")
        if is_nse_holiday(ist_today):
            logger.info("Skipping %s brief: NSE holiday (%s)", brief_type, ist_today.isoformat())
            return BriefRunResult(brief_type=brief_type, skipped=True, skip_reason="nse_holiday")

    active_users = await asyncio.to_thread(repo.get_active_users)
    if not active_users:
        logger.info("Skipping %s brief: no active users", brief_type)
        return BriefRunResult(
            brief_type=brief_type,
            skipped=True,
            skip_reason="no_active_users",
        )

    symbols = await asyncio.to_thread(repo.get_all_tracked_symbols)
    quotes: dict[str, Quote] = {}
    if symbols:
        try:
            quotes = await market_provider.fetch_quotes(symbols)
        except Exception as exc:
            logger.warning(
                "Brief %s quote fetch failed; using cached holdings: %s",
                brief_type,
                exc,
            )

    sectors: set[str] = set()
    for sym, quote in quotes.items():
        sector = quote.sector or get_sector_for_symbol(sym)
        if sector:
            sectors.add(sector)

    market_context: MarketContext | None = None
    try:
        market_context = await market_provider.fetch_market_context(sectors)
    except Exception as exc:
        logger.warning("Brief %s market context fetch failed: %s", brief_type, exc)

    result = BriefRunResult(brief_type=brief_type)
    ist_date_str = ist_today.isoformat()

    for user in active_users:
        result.users_checked += 1
        try:
            holdings = await asyncio.to_thread(repo.get_user_holdings, user.id)
            if not holdings:
                continue

            base_dedupe_key = f"{user.id}:PORTFOLIO:{ist_date_str}:{brief_type}:t1"
            already_sent = await asyncio.to_thread(
                repo.alert_exists_by_dedupe_key, base_dedupe_key
            )
            if already_sent and not force:
                logger.info("Skipping duplicate %s brief for user %s", brief_type, user.id)
                continue

            dedupe_key = (
                f"{base_dedupe_key}:manual:{uuid4().hex[:8]}"
                if already_sent and force
                else base_dedupe_key
            )

            if brief_type == "pre_market":
                body = await analyst.generate_pre_market_brief(
                    user=user,
                    holdings=holdings,
                    quotes=quotes,
                    market_context=market_context,
                )
                header = "FolioWatch Pre-Market Brief"
            elif brief_type == "post_market":
                body = await analyst.generate_post_market_wrap(
                    user=user,
                    holdings=holdings,
                    quotes=quotes,
                    market_context=market_context,
                )
                header = "FolioWatch Post-Market Wrap"
            else:
                body = await analyst.generate_weekly_review(
                    user=user,
                    holdings=holdings,
                    quotes=quotes,
                    market_context=market_context,
                )
                header = "FolioWatch Weekly Review"

            alert = AlertRecord(
                user_id=user.id,
                dedupe_key=dedupe_key,
                tradingsymbol=None,
                alert_type=brief_type,
                severity_tier=1,
                trigger_payload={
                    "brief_type": brief_type,
                    "ist_date": today_ist_str(),
                    "holdings_count": len(holdings),
                },
                message_body=body,
                delivery_status="pending",
            )
            saved = await asyncio.to_thread(repo.record_alert, alert)
            send_result = await channel.send_message(
                user,
                body,
                is_proactive=True,
                header_title=header,
            )
            if saved.id is not None:
                await asyncio.to_thread(
                    repo.update_alert_delivery,
                    saved.id,
                    send_result.status,
                    send_result.provider_message_id,
                    send_result.error_detail,
                )
            if send_result.status in ("sent", "dry_run"):
                result.briefs_sent += 1
            elif send_result.error_detail:
                result.errors[str(user.id)] = send_result.error_detail
        except Exception as exc:
            logger.exception("Brief %s failed for user %s: %s", brief_type, user.id, exc)
            result.errors[str(user.id)] = str(exc)

    return result


async def run_snapshot_cleanup_job(*, repo: PortfolioRepository, keep_days: int = 14) -> None:
    """Prune stale intraday price snapshots older than `keep_days`."""
    await asyncio.to_thread(repo.prune_old_snapshots, keep_days)


def create_scheduler(
    *,
    repo: PortfolioRepository | None = None,
    market_provider: MarketDataProvider | None = None,
    analyst: GeminiAnalyst | None = None,
    channel: NotificationChannel | None = None,
    app_state: Any | None = None,
) -> AsyncIOScheduler:
    """Build and configure the IST AsyncIOScheduler with all 5 FolioWatch jobs."""
    scheduler = AsyncIOScheduler(timezone=IST)

    def _resolve_deps() -> tuple[
        PortfolioRepository,
        MarketDataProvider,
        GeminiAnalyst,
        NotificationChannel,
    ]:
        state_repo = getattr(app_state, "repo", None) if app_state is not None else None
        state_market = (
            getattr(app_state, "market_provider", None) if app_state is not None else None
        )
        state_analyst = getattr(app_state, "analyst", None) if app_state is not None else None
        state_channel = (
            getattr(app_state, "channel", None)
            or getattr(app_state, "notification_channel", None)
            if app_state is not None
            else None
        )

        resolved_repo = repo or state_repo or PortfolioRepository()
        resolved_market = market_provider or state_market or YFinanceMarketDataProvider()
        resolved_analyst = analyst or state_analyst or GeminiAnalyst()
        resolved_channel = channel or state_channel or WhatsAppChannel()
        return resolved_repo, resolved_market, resolved_analyst, resolved_channel

    async def _watchdog_job() -> None:
        r, m, a, c = _resolve_deps()
        await run_watchdog_job(repo=r, market_provider=m, analyst=a, channel=c, force=False)

    async def _pre_market_job() -> None:
        r, m, a, c = _resolve_deps()
        await run_brief_job("pre_market", repo=r, market_provider=m, analyst=a, channel=c)

    async def _post_market_job() -> None:
        r, m, a, c = _resolve_deps()
        await run_brief_job("post_market", repo=r, market_provider=m, analyst=a, channel=c)

    async def _weekly_review_job() -> None:
        r, m, a, c = _resolve_deps()
        await run_brief_job("weekly_review", repo=r, market_provider=m, analyst=a, channel=c)

    async def _snapshot_cleanup_job() -> None:
        state_repo = getattr(app_state, "repo", None) if app_state is not None else None
        resolved_repo = repo or state_repo or PortfolioRepository()
        await run_snapshot_cleanup_job(repo=resolved_repo, keep_days=14)

    scheduler.add_job(
        _watchdog_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*/5", timezone=IST),
        id=JOB_WATCHDOG_TICK,
        name="Watchdog 5-min NSE market tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _pre_market_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone=IST),
        id=JOB_PRE_MARKET_BRIEF,
        name="Pre-market brief (08:45 IST)",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _post_market_job,
        trigger=CronTrigger(day_of_week="mon-fri", hour=16, minute=0, timezone=IST),
        id=JOB_POST_MARKET_WRAP,
        name="Post-market wrap (16:00 IST)",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _weekly_review_job,
        trigger=CronTrigger(day_of_week="sun", hour=18, minute=0, timezone=IST),
        id=JOB_WEEKLY_REVIEW,
        name="Weekly portfolio review (Sunday 18:00 IST)",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _snapshot_cleanup_job,
        trigger=CronTrigger(day_of_week="sun", hour=2, minute=0, timezone=IST),
        id=JOB_SNAPSHOT_CLEANUP,
        name="Snapshot retention cleanup (Sunday 02:00 IST)",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    return scheduler
