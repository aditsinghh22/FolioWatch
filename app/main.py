"""FastAPI entrypoint and APScheduler lifespan management for FolioWatch."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.channels import create_notification_channel
from app.config import Settings, get_settings
from app.routes import admin, health, sync, webhooks
from app.scheduler.jobs import create_scheduler

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Start the IST APScheduler (and optional Telegram polling) cleanly on exit."""
    settings: Settings = getattr(fastapi_app.state, "settings", None) or get_settings()
    scheduler = create_scheduler(app_state=fastapi_app.state)
    fastapi_app.state.scheduler = scheduler
    scheduler.start()
    logger.info(
        "FolioWatch scheduler started with %d IST jobs: %s",
        len(scheduler.get_jobs()),
        [job.id for job in scheduler.get_jobs()],
    )

    polling_task: asyncio.Task[None] | None = None
    if (
        settings.NOTIFICATION_CHANNEL == "telegram"
        and settings.TELEGRAM_POLLING_ENABLED
        and not settings.DRY_RUN
    ):
        polling_task = asyncio.create_task(
            webhooks.run_telegram_polling_loop(
                settings=settings,
                app_state=fastapi_app.state,
            )
        )
        fastapi_app.state.telegram_polling_task = polling_task
        logger.info("Telegram getUpdates polling task started")

    try:
        yield
    finally:
        if polling_task is not None:
            polling_task.cancel()
            with suppress(asyncio.CancelledError):
                await polling_task
            logger.info("Telegram getUpdates polling task stopped")
        if scheduler.running:
            scheduler.shutdown(wait=False)
        logger.info("FolioWatch scheduler stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FolioWatch FastAPI application."""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    resolved_settings = settings or get_settings()
    application = FastAPI(
        title="FolioWatch",
        description="Read-only proactive Indian equity portfolio watchdog and Gemini analyst.",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.channel = create_notification_channel(resolved_settings)
    application.include_router(health.router)
    application.include_router(sync.router)
    application.include_router(webhooks.router)
    application.include_router(admin.router)
    return application


app = create_app()
