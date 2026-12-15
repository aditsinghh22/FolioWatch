"""Public health check endpoint reporting IST clock and market status."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.time_utils import is_market_open, now_ist

router = APIRouter(tags=["health"])


def get_settings_dep() -> Settings:
    """Provide runtime application settings."""
    return get_settings()


@router.get("/health")
async def health_check(
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> dict[str, Any]:
    """Return service status, NSE market status, DRY_RUN flag, and IST timestamp."""
    current_ist = now_ist()
    return {
        "status": "ok",
        "market_open": is_market_open(current_ist),
        "dry_run": settings.DRY_RUN,
        "time_ist": current_ist.isoformat(),
    }
