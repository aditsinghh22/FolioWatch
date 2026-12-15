"""FastAPI entrypoint and APScheduler lifespan management for FolioWatch."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routes import admin, health, sync, webhooks
from app.scheduler.jobs import create_scheduler

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Start the IST APScheduler on startup and shut it down cleanly on exit."""
    scheduler = create_scheduler(app_state=fastapi_app.state)
    fastapi_app.state.scheduler = scheduler
    scheduler.start()
    logger.info(
        "FolioWatch scheduler started with %d IST jobs: %s",
        len(scheduler.get_jobs()),
        [job.id for job in scheduler.get_jobs()],
    )
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        logger.info("FolioWatch scheduler stopped")


def create_app() -> FastAPI:
    """Create and configure the FolioWatch FastAPI application."""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )

    application = FastAPI(
        title="FolioWatch",
        description="Read-only proactive Indian equity portfolio watchdog and Gemini analyst.",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.include_router(health.router)
    application.include_router(sync.router)
    application.include_router(webhooks.router)
    application.include_router(admin.router)
    return application


app = create_app()
