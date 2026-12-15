"""Secret-protected internal admin routes for manual watchdog, brief, and sync triggers."""

from __future__ import annotations

import asyncio
import hmac
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.analyst.gemini_agent import GeminiAnalyst
from app.channels.base import NotificationChannel
from app.channels.whatsapp import WhatsAppChannel
from app.config import Settings, get_settings
from app.db.repository import PortfolioRepository
from app.market.base import MarketDataProvider
from app.market.yfinance_provider import YFinanceMarketDataProvider
from app.scheduler.jobs import BriefType, run_brief_job, run_watchdog_job


def get_settings_dep() -> Settings:
    """Provide runtime application settings."""
    return get_settings()


def verify_internal_secret(
    settings: Annotated[Settings, Depends(get_settings_dep)],
    x_internal_secret: Annotated[str | None, Header(alias="X-Internal-Secret")] = None,
) -> None:
    """Validate X-Internal-Secret header using constant-time comparison."""
    expected = settings.INTERNAL_API_SECRET
    if (
        not expected
        or x_internal_secret is None
        or not hmac.compare_digest(x_internal_secret, expected)
    ):
        raise HTTPException(status_code=403, detail="Forbidden")


def get_repo(request: Request) -> PortfolioRepository:
    """Provide the PortfolioRepository, allowing app.state overrides in tests."""
    repo = getattr(request.app.state, "repo", None)
    if repo is not None:
        return repo
    return PortfolioRepository()


def get_market_provider(request: Request) -> MarketDataProvider:
    """Provide the MarketDataProvider, allowing app.state overrides in tests."""
    provider = getattr(request.app.state, "market_provider", None)
    if provider is not None:
        return provider
    return YFinanceMarketDataProvider()


def get_analyst(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> GeminiAnalyst:
    """Provide the GeminiAnalyst, allowing app.state overrides in tests."""
    analyst = getattr(request.app.state, "analyst", None)
    if analyst is not None:
        return analyst
    return GeminiAnalyst(settings=settings)


def get_notification_channel(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> NotificationChannel:
    """Provide the configured NotificationChannel, allowing app.state overrides in tests."""
    channel = getattr(request.app.state, "channel", None)
    if channel is not None:
        return channel
    channel = getattr(request.app.state, "notification_channel", None)
    if channel is not None:
        return channel
    return WhatsAppChannel(settings=settings)


router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(verify_internal_secret)],
)


@router.post("/run-watchdog")
async def trigger_watchdog(
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    market_provider: Annotated[MarketDataProvider, Depends(get_market_provider)],
    analyst: Annotated[GeminiAnalyst, Depends(get_analyst)],
    channel: Annotated[NotificationChannel, Depends(get_notification_channel)],
    force: bool = False,
) -> dict[str, Any]:
    """Manually trigger one deterministic watchdog tick."""
    result = await run_watchdog_job(
        repo=repo,
        market_provider=market_provider,
        analyst=analyst,
        channel=channel,
        force=force,
    )
    return {
        "status": "ok",
        "skipped": result.skipped,
        "skip_reason": result.skip_reason,
        "symbols_fetched": result.symbols_fetched,
        "snapshots_saved": result.snapshots_saved,
        "users_checked": result.users_checked,
        "triggers_count": len(result.triggers_emitted),
        "errors": result.errors,
    }


@router.post("/run-brief/{brief_type}")
async def trigger_brief(
    brief_type: BriefType,
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    market_provider: Annotated[MarketDataProvider, Depends(get_market_provider)],
    analyst: Annotated[GeminiAnalyst, Depends(get_analyst)],
    channel: Annotated[NotificationChannel, Depends(get_notification_channel)],
    force: bool = True,
) -> dict[str, Any]:
    """Manually trigger pre_market, post_market, or weekly_review brief across active users."""
    result = await run_brief_job(
        brief_type,
        repo=repo,
        market_provider=market_provider,
        analyst=analyst,
        channel=channel,
        force=force,
    )
    return {
        "status": "ok",
        "brief_type": result.brief_type,
        "skipped": result.skipped,
        "skip_reason": result.skip_reason,
        "users_checked": result.users_checked,
        "briefs_sent": result.briefs_sent,
        "errors": result.errors,
    }


@router.post("/sync-link/{user_id}")
async def generate_sync_link(
    user_id: UUID,
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> dict[str, Any]:
    """Generate and return a short-lived 1-tap Zerodha sync URL for a user."""
    user = await asyncio.to_thread(repo.get_user_by_id, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    token = await asyncio.to_thread(repo.create_oauth_state, user.id)
    sync_url = f"{settings.BASE_URL.rstrip('/')}/sync/start/{token}"
    return {
        "status": "ok",
        "user_id": str(user.id),
        "sync_url": sync_url,
    }
