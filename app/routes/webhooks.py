"""Webhook verification and inbound 2-way chat routes (WhatsApp & Telegram)."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.analyst.gemini_agent import GeminiAnalyst
from app.channels import NotificationChannel, create_notification_channel
from app.channels.telegram import (
    TELEGRAM_API_BASE_URL,
    InboundTelegramMessage,
    extract_inbound_telegram_message,
    verify_telegram_secret,
)
from app.channels.whatsapp import (
    InboundWhatsAppMessage,
    extract_inbound_messages,
    verify_whatsapp_signature,
)
from app.config import Settings, get_settings
from app.db.models import ChatMessage, User
from app.db.repository import PortfolioRepository
from app.market.base import MarketDataProvider
from app.market.yfinance_provider import YFinanceMarketDataProvider
from app.time_utils import now_utc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

_in_flight_wa_ids: set[str] = set()
_in_flight_tg_ids: set[str] = set()


def get_settings_dep() -> Settings:
    """Provide runtime application settings."""
    return get_settings()


def get_repo(request: Request) -> PortfolioRepository:
    """Provide the PortfolioRepository, allowing app.state overrides in tests."""
    repo = getattr(request.app.state, "repo", None)
    if repo is not None:
        return repo
    return PortfolioRepository()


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
    return create_notification_channel(settings)


def get_analyst(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> GeminiAnalyst:
    """Provide the GeminiAnalyst, allowing app.state overrides in tests."""
    analyst = getattr(request.app.state, "analyst", None)
    if analyst is not None:
        return analyst
    return GeminiAnalyst(settings=settings)


def get_market_provider(request: Request) -> MarketDataProvider | None:
    """Provide the MarketDataProvider, allowing app.state overrides in tests."""
    if hasattr(request.app.state, "market_provider"):
        return request.app.state.market_provider
    return YFinanceMarketDataProvider()


async def process_inbound_whatsapp_message(
    *,
    user: User,
    message: InboundWhatsAppMessage,
    repo: PortfolioRepository,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    market_provider: MarketDataProvider | None,
    base_url: str,
) -> None:
    """Process one verified inbound WhatsApp message in the background and send reply."""
    try:
        inbound_at = now_utc()
        await asyncio.to_thread(repo.touch_user_inbound_timestamp, user.id, inbound_at)
        updated_user = user.model_copy(update={"last_whatsapp_inbound_at": inbound_at})

        result = await analyst.handle_inbound_message(
            user=updated_user,
            text=message.body,
            repo=repo,
            market_provider=market_provider,
            base_url=base_url,
        )

        await asyncio.to_thread(
            repo.insert_chat_message,
            ChatMessage(
                user_id=user.id,
                direction="inbound",
                wa_message_id=message.wa_message_id,
                body=message.body,
                intent=result.intent,
            ),
        )

        send_result = await channel.send_message(
            updated_user,
            result.reply_text,
            is_proactive=False,
        )
        outbound_wa_id = (
            send_result.provider_message_id if send_result.status == "sent" else None
        )
        await asyncio.to_thread(
            repo.insert_chat_message,
            ChatMessage(
                user_id=user.id,
                direction="outbound",
                wa_message_id=outbound_wa_id,
                body=result.reply_text,
                intent=result.intent,
            ),
        )
    except Exception:
        logger.exception(
            "Failed processing inbound WhatsApp message wa_message_id=%s user_id=%s",
            message.wa_message_id,
            user.id,
        )
    finally:
        _in_flight_wa_ids.discard(message.wa_message_id)


@router.get("/whatsapp")
async def verify_whatsapp_webhook(
    settings: Annotated[Settings, Depends(get_settings_dep)],
    hub_mode: Annotated[str | None, Query(alias="hub.mode")] = None,
    hub_verify_token: Annotated[str | None, Query(alias="hub.verify_token")] = None,
    hub_challenge: Annotated[str | None, Query(alias="hub.challenge")] = None,
) -> PlainTextResponse:
    """Handle Meta WhatsApp Cloud API webhook verification handshake."""
    expected_token = settings.WHATSAPP_VERIFY_TOKEN
    if (
        expected_token
        and hub_mode == "subscribe"
        and hub_verify_token is not None
        and hmac.compare_digest(hub_verify_token, expected_token)
    ):
        return PlainTextResponse(content=hub_challenge or "", status_code=200)
    return PlainTextResponse(content="Forbidden", status_code=403)


@router.post("/whatsapp")
async def receive_whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings_dep)],
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    analyst: Annotated[GeminiAnalyst, Depends(get_analyst)],
    channel: Annotated[NotificationChannel, Depends(get_notification_channel)],
    market_provider: Annotated[MarketDataProvider | None, Depends(get_market_provider)],
) -> JSONResponse:
    """Verify Meta HMAC signature, deduplicate, and dispatch inbound WhatsApp chat."""
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    if not verify_whatsapp_signature(raw_body, signature, settings.WHATSAPP_APP_SECRET):
        return JSONResponse(content={"detail": "Invalid signature"}, status_code=403)

    try:
        payload: Any = json.loads(raw_body)
    except ValueError:
        return JSONResponse(content={"status": "ignored"}, status_code=200)

    if not isinstance(payload, dict):
        return JSONResponse(content={"status": "ignored"}, status_code=200)

    messages = extract_inbound_messages(payload)
    if not messages:
        return JSONResponse(content={"status": "ok"}, status_code=200)

    for message in messages:
        if message.wa_message_id in _in_flight_wa_ids:
            continue
        already_processed = await asyncio.to_thread(
            repo.chat_message_exists, message.wa_message_id
        )
        if already_processed:
            continue

        user = await asyncio.to_thread(repo.get_user_by_phone, message.from_phone)
        if user is None or not user.active:
            continue

        _in_flight_wa_ids.add(message.wa_message_id)
        background_tasks.add_task(
            process_inbound_whatsapp_message,
            user=user,
            message=message,
            repo=repo,
            analyst=analyst,
            channel=channel,
            market_provider=market_provider,
            base_url=settings.BASE_URL,
        )

    return JSONResponse(content={"status": "ok"}, status_code=200)


async def process_inbound_telegram_message(
    *,
    user: User,
    message: InboundTelegramMessage,
    repo: PortfolioRepository,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    market_provider: MarketDataProvider | None,
    base_url: str,
) -> None:
    """Process one verified inbound Telegram message and send reply."""
    dedupe_id = f"tg:{message.update_id}"
    try:
        result = await analyst.handle_inbound_message(
            user=user,
            text=message.body,
            repo=repo,
            market_provider=market_provider,
            base_url=base_url,
        )

        await asyncio.to_thread(
            repo.insert_chat_message,
            ChatMessage(
                user_id=user.id,
                direction="inbound",
                wa_message_id=dedupe_id,
                body=message.body,
                intent=result.intent,
            ),
        )

        send_result = await channel.send_message(
            user,
            result.reply_text,
            is_proactive=False,
        )
        outbound_msg_id = (
            f"tg:out:{message.chat_id}:{send_result.provider_message_id}"
            if send_result.status == "sent" and send_result.provider_message_id
            else None
        )
        await asyncio.to_thread(
            repo.insert_chat_message,
            ChatMessage(
                user_id=user.id,
                direction="outbound",
                wa_message_id=outbound_msg_id,
                body=result.reply_text,
                intent=result.intent,
            ),
        )
    except Exception:
        logger.exception(
            "Failed processing inbound Telegram message update_id=%s user_id=%s",
            message.update_id,
            user.id,
        )
    finally:
        _in_flight_tg_ids.discard(dedupe_id)


async def dispatch_telegram_update(
    payload: dict[str, Any],
    *,
    repo: PortfolioRepository,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    market_provider: MarketDataProvider | None,
    base_url: str,
    background_tasks: BackgroundTasks | None = None,
) -> bool:
    """Extract, deduplicate, and dispatch one Telegram Update payload."""
    message = extract_inbound_telegram_message(payload)
    if message is None:
        return False

    dedupe_id = f"tg:{message.update_id}"
    if dedupe_id in _in_flight_tg_ids:
        return False

    already_processed = await asyncio.to_thread(repo.chat_message_exists, dedupe_id)
    if already_processed:
        return False

    user = await asyncio.to_thread(repo.get_user_by_telegram_chat_id, message.chat_id)
    if user is None or not user.active:
        return False

    _in_flight_tg_ids.add(dedupe_id)
    if background_tasks is not None:
        background_tasks.add_task(
            process_inbound_telegram_message,
            user=user,
            message=message,
            repo=repo,
            analyst=analyst,
            channel=channel,
            market_provider=market_provider,
            base_url=base_url,
        )
    else:
        await process_inbound_telegram_message(
            user=user,
            message=message,
            repo=repo,
            analyst=analyst,
            channel=channel,
            market_provider=market_provider,
            base_url=base_url,
        )
    return True


@router.post("/telegram")
async def receive_telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    settings: Annotated[Settings, Depends(get_settings_dep)],
    repo: Annotated[PortfolioRepository, Depends(get_repo)],
    analyst: Annotated[GeminiAnalyst, Depends(get_analyst)],
    channel: Annotated[NotificationChannel, Depends(get_notification_channel)],
    market_provider: Annotated[MarketDataProvider | None, Depends(get_market_provider)],
) -> JSONResponse:
    """Verify Telegram secret token, deduplicate, and dispatch inbound Telegram chat."""
    secret_header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if not verify_telegram_secret(secret_header, settings.TELEGRAM_WEBHOOK_SECRET):
        return JSONResponse(content={"detail": "Invalid secret token"}, status_code=403)

    raw_body = await request.body()
    try:
        payload: Any = json.loads(raw_body)
    except ValueError:
        return JSONResponse(content={"status": "ignored"}, status_code=200)

    if not isinstance(payload, dict):
        return JSONResponse(content={"status": "ignored"}, status_code=200)

    await dispatch_telegram_update(
        payload,
        repo=repo,
        analyst=analyst,
        channel=channel,
        market_provider=market_provider,
        base_url=settings.BASE_URL,
        background_tasks=background_tasks,
    )
    return JSONResponse(content={"status": "ok"}, status_code=200)


async def poll_telegram_updates_once(
    client: httpx.AsyncClient,
    *,
    settings: Settings,
    offset: int | None,
    repo: PortfolioRepository,
    analyst: GeminiAnalyst,
    channel: NotificationChannel,
    market_provider: MarketDataProvider | None,
    poll_timeout: int = 25,
) -> int | None:
    """Fetch one batch of Telegram getUpdates and dispatch each valid update."""
    url = f"{TELEGRAM_API_BASE_URL}/bot{settings.TELEGRAM_BOT_TOKEN}/getUpdates"
    params: dict[str, Any] = {
        "timeout": poll_timeout,
        "allowed_updates": '["message"]',
    }
    if offset is not None:
        params["offset"] = offset

    response = await client.get(url, params=params)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not data.get("ok"):
        return offset
    updates = data.get("result")
    if not isinstance(updates, list):
        return offset

    next_offset = offset
    for update in updates:
        if not isinstance(update, dict):
            continue
        raw_uid = update.get("update_id")
        if isinstance(raw_uid, int) and not isinstance(raw_uid, bool):
            next_offset = raw_uid + 1
        try:
            await dispatch_telegram_update(
                update,
                repo=repo,
                analyst=analyst,
                channel=channel,
                market_provider=market_provider,
                base_url=settings.BASE_URL,
                background_tasks=None,
            )
        except Exception:
            logger.exception("Error dispatching polled Telegram update")
    return next_offset


async def run_telegram_polling_loop(
    *,
    settings: Settings,
    app_state: Any,
    poll_timeout: int = 25,
    error_backoff_seconds: float = 3.0,
    http_client: httpx.AsyncClient | None = None,
) -> None:
    """Long-poll Telegram getUpdates while enabled until cancelled."""
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.warning("Telegram polling skipped: TELEGRAM_BOT_TOKEN is not configured")
        return

    offset: int | None = None

    async def _poll_forever(client: httpx.AsyncClient) -> None:
        nonlocal offset
        while True:
            try:
                repo = getattr(app_state, "repo", None) or PortfolioRepository()
                analyst = getattr(app_state, "analyst", None) or GeminiAnalyst(settings=settings)
                channel = (
                    getattr(app_state, "channel", None)
                    or getattr(app_state, "notification_channel", None)
                    or create_notification_channel(settings)
                )
                market_provider = (
                    app_state.market_provider
                    if hasattr(app_state, "market_provider")
                    else YFinanceMarketDataProvider()
                )
                offset = await poll_telegram_updates_once(
                    client,
                    settings=settings,
                    offset=offset,
                    repo=repo,
                    analyst=analyst,
                    channel=channel,
                    market_provider=market_provider,
                    poll_timeout=poll_timeout,
                )
            except asyncio.CancelledError:
                logger.info("Telegram polling loop cancelled")
                raise
            except Exception as exc:
                logger.warning("Telegram getUpdates polling error: %s", exc)
                await asyncio.sleep(error_backoff_seconds)

    if http_client is not None:
        await _poll_forever(http_client)
    else:
        timeout = httpx.Timeout(poll_timeout + 10.0, connect=10.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            await _poll_forever(client)
