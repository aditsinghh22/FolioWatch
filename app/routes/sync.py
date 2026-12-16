"""Zerodha 1-tap OAuth login and callback routes."""

from __future__ import annotations

import asyncio
import html
import logging
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.broker.zerodha import create_kite_client, sync_user_holdings
from app.config import Settings, get_settings
from app.crypto import decrypt_secret, encrypt_secret
from app.db.repository import PortfolioRepository
from app.time_utils import next_zerodha_expiry_utc, now_utc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sync", tags=["sync"])


def _render_html(title: str, heading: str, body: str, *, ok: bool = True) -> str:
    accent = "#15803d" if ok else "#b91c1c"
    safe_title = html.escape(title)
    safe_heading = html.escape(heading)
    safe_body = html.escape(body)
    return (
        "<!DOCTYPE html>"
        "<html lang=\"en\">"
        "<head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{safe_title}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:520px;"
        "margin:60px auto;padding:24px;color:#111827;line-height:1.5;}"
        f"h1{{color:{accent};font-size:1.5rem;margin-bottom:0.75rem;}}"
        "p{color:#374151;}"
        "</style>"
        "</head>"
        "<body>"
        f"<h1>{safe_heading}</h1>"
        f"<p>{safe_body}</p>"
        "</body>"
        "</html>"
    )


def get_settings_dep() -> Settings:
    """Provide runtime application settings."""
    return get_settings()


def get_repo(request: Request) -> PortfolioRepository:
    """Provide the PortfolioRepository, allowing app.state overrides in tests."""
    repo = getattr(request.app.state, "repo", None)
    if repo is not None:
        return repo
    return PortfolioRepository()


def get_notification_channel(request: Request) -> Any | None:
    """Provide the configured NotificationChannel if available."""
    channel = getattr(request.app.state, "channel", None)
    if channel is not None:
        return channel
    channel = getattr(request.app.state, "notification_channel", None)
    if channel is not None:
        return channel
    try:
        from app.channels import create_notification_channel

        return create_notification_channel(get_settings())
    except ImportError:
        return None


@router.get("/start/{token}")
async def sync_start(
    token: str,
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
) -> Any:
    """Validate short-lived OAuth state token and redirect user to Zerodha login."""
    user_id = await asyncio.to_thread(repo.get_valid_oauth_state, token)
    if user_id is None:
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Link Expired",
                "Sync link is invalid or expired",
                "Please reply 'sync' on WhatsApp to generate a fresh Zerodha login link.",
                ok=False,
            ),
            status_code=400,
        )

    creds = await asyncio.to_thread(repo.get_broker_credentials, user_id)
    if creds is None or not creds.api_key:
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Setup Incomplete",
                "Zerodha credentials not found",
                "Your Zerodha API credentials are not configured yet.",
                ok=False,
            ),
            status_code=400,
        )

    kite = create_kite_client(creds.api_key)
    login_url = kite.login_url()
    return RedirectResponse(url=login_url, status_code=302)


@router.get("/callback/{user_id}")
async def sync_callback(
    user_id: UUID,
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    channel: Annotated[Any | None, Depends(get_notification_channel)],
    request_token: str | None = None,
    status: str | None = None,
) -> HTMLResponse:
    """Handle Zerodha OAuth callback, cache equity holdings, and confirm on WhatsApp."""
    if status != "success" or not request_token or not request_token.strip():
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Sync Cancelled",
                "Zerodha authorization failed or was cancelled",
                "Please reply 'sync' on WhatsApp to try again.",
                ok=False,
            ),
            status_code=400,
        )

    consumed = await asyncio.to_thread(repo.consume_valid_oauth_state_for_user, user_id)
    if not consumed:
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Authorization Expired",
                "Sync session expired or already used",
                "Please reply 'sync' on WhatsApp to request a fresh login link.",
                ok=False,
            ),
            status_code=403,
        )

    creds = await asyncio.to_thread(repo.get_broker_credentials, user_id)
    if creds is None or not creds.api_key:
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Setup Incomplete",
                "Zerodha credentials not found",
                "Your Zerodha API credentials are not configured.",
                ok=False,
            ),
            status_code=400,
        )

    try:
        encryption_key = settings.require_encryption_key()
        api_secret = decrypt_secret(creds.api_secret_enc, encryption_key)
    except ValueError:
        logger.error("Credential decryption failed for user_id=%s", user_id)
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Configuration Error",
                "Unable to process broker credentials",
                "Please check your server encryption configuration.",
                ok=False,
            ),
            status_code=500,
        )

    kite = create_kite_client(creds.api_key)
    try:
        session_data = await asyncio.to_thread(
            kite.generate_session,
            request_token.strip(),
            api_secret=api_secret,
        )
    except Exception as exc:
        logger.warning(
            "Zerodha session exchange failed for user_id=%s (%s)",
            user_id,
            type(exc).__name__,
        )
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Sync Failed",
                "Could not verify Zerodha login",
                "The Zerodha request token was rejected or expired. Please try syncing again.",
                ok=False,
            ),
            status_code=400,
        )

    access_token = session_data.get("access_token") if isinstance(session_data, dict) else None
    if not access_token:
        logger.warning("Zerodha session response missing access_token for user_id=%s", user_id)
        return HTMLResponse(
            content=_render_html(
                "FolioWatch — Sync Failed",
                "Incomplete Zerodha session",
                "Zerodha did not return a valid session token. Please try syncing again.",
                ok=False,
            ),
            status_code=400,
        )

    access_token_enc = encrypt_secret(str(access_token), encryption_key)
    synced_at = now_utc()
    expires_at = next_zerodha_expiry_utc(synced_at)

    await asyncio.to_thread(
        repo.update_broker_token,
        user_id,
        access_token_enc,
        expires_at,
        synced_at,
    )

    holdings = await asyncio.to_thread(sync_user_holdings, user_id, kite, repo)
    stock_count = len(holdings)
    total_invested = sum((h.quantity * h.average_price for h in holdings), Decimal("0"))

    confirmation_text = (
        f"Zerodha sync complete! {stock_count} stocks synced "
        f"(total invested: ₹{total_invested:,.2f})."
    )

    user = await asyncio.to_thread(repo.get_user_by_id, user_id)
    if user is not None:
        if channel is not None:
            try:
                await channel.send_message(user, confirmation_text, is_proactive=True)
            except Exception as exc:
                logger.warning(
                    "Failed to send sync WhatsApp confirmation for user_id=%s (%s)",
                    user_id,
                    type(exc).__name__,
                )
        else:
            logger.info(
                "WhatsApp channel not configured; sync summary for user_id=%s: %s",
                user_id,
                confirmation_text,
            )

    return HTMLResponse(
        content=_render_html(
            "FolioWatch — Sync Complete",
            "Portfolio synced successfully",
            f"Synced {stock_count} equity holdings (total invested: ₹{total_invested:,.2f}). "
            "You can close this page and return to WhatsApp.",
            ok=True,
        ),
        status_code=200,
    )
