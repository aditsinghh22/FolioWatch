"""Telegram Bot API adapter, HTML formatting, chunking, and update parsing."""

from __future__ import annotations

import hmac
import html
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.channels.base import NotificationChannel, SendResult, format_message_body
from app.config import Settings, get_settings
from app.db.models import User

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE_URL = "https://api.telegram.org"
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

_WHATSAPP_BOLD_RE = re.compile(r"\*([^\s*](?:[^*\n]*[^\s*])?)\*")


@dataclass(frozen=True)
class InboundTelegramMessage:
    """Parsed inbound Telegram text message from a Bot API Update payload."""

    update_id: str
    chat_id: str
    body: str
    message_id: str | None = None


def verify_telegram_secret(
    secret_header: str | None,
    expected_secret: str,
) -> bool:
    """Verify Telegram's X-Telegram-Bot-Api-Secret-Token header using constant-time compare."""
    if not expected_secret or not secret_header:
        return False
    return hmac.compare_digest(secret_header, expected_secret)


def extract_inbound_telegram_message(payload: dict[str, Any]) -> InboundTelegramMessage | None:
    """Extract an inbound text message from a Telegram Update payload.

    Non-text, empty, non-message updates, and bot-authored messages are ignored.
    """
    raw_update_id = payload.get("update_id")
    if raw_update_id is None or isinstance(raw_update_id, bool):
        return None
    update_id = str(raw_update_id).strip()
    if not update_id:
        return None

    message = payload.get("message")
    if not isinstance(message, dict):
        return None

    sender = message.get("from")
    if isinstance(sender, dict) and sender.get("is_bot") is True:
        return None

    chat = message.get("chat")
    if not isinstance(chat, dict):
        return None
    raw_chat_id = chat.get("id")
    if raw_chat_id is None or isinstance(raw_chat_id, bool):
        return None
    chat_id = str(raw_chat_id).strip()
    if not chat_id:
        return None

    raw_text = message.get("text")
    if not isinstance(raw_text, str):
        return None
    body = raw_text.strip()
    if not body:
        return None

    raw_msg_id = message.get("message_id")
    message_id = (
        str(raw_msg_id).strip()
        if raw_msg_id is not None and not isinstance(raw_msg_id, bool)
        else None
    )
    return InboundTelegramMessage(
        update_id=update_id,
        chat_id=chat_id,
        body=body,
        message_id=message_id or None,
    )


def format_telegram_html(text: str) -> str:
    """Escape HTML special chars and convert WhatsApp *bold* spans to <b>...</b>."""
    escaped = html.escape(text, quote=False)
    return _WHATSAPP_BOLD_RE.sub(r"<b>\1</b>", escaped)


def chunk_telegram_message(
    text: str,
    *,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
) -> list[str]:
    """Split text cleanly into chunks staying within Telegram's 4,096-character limit."""
    if not text:
        return [""]
    if len(format_telegram_html(text)) <= max_length:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(format_telegram_html(remaining)) <= max_length:
            chunks.append(remaining)
            break

        upper = min(len(remaining), max_length)
        while upper > 1 and len(format_telegram_html(remaining[:upper])) > max_length:
            html_len = len(format_telegram_html(remaining[:upper]))
            next_upper = int(upper * (max_length / html_len))
            upper = min(upper - 1, max(1, next_upper))

        split_at = upper
        for sep in ("\n\n", "\n", " "):
            idx = remaining.rfind(sep, 1, upper + 1)
            if idx > 0:
                split_at = idx
                break

        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:upper]
            split_at = upper
        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    return chunks


class TelegramChannel(NotificationChannel):
    """NotificationChannel implementation backed by the Telegram Bot API."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client

    def _method_url(self, method: str) -> str:
        return f"{TELEGRAM_API_BASE_URL}/bot{self._settings.TELEGRAM_BOT_TOKEN}/{method}"

    async def _send_chunk(
        self,
        client: httpx.AsyncClient,
        *,
        url: str,
        chat_id: str,
        chunk: str,
    ) -> str | None:
        html_payload = {
            "chat_id": chat_id,
            "text": format_telegram_html(chunk),
            "parse_mode": "HTML",
        }
        response = await client.post(url, json=html_payload)
        if response.status_code == 400:
            logger.warning(
                "Telegram HTML send returned 400 for chat_id=%s; retrying as plain text",
                chat_id,
            )
            plain_payload = {
                "chat_id": chat_id,
                "text": chunk,
            }
            response = await client.post(url, json=plain_payload)
        response.raise_for_status()

        data = response.json()
        if isinstance(data, dict) and data.get("ok") is False:
            raise httpx.HTTPStatusError(
                str(data.get("description") or "Telegram API returned ok=false"),
                request=response.request,
                response=response,
            )
        result = data.get("result") if isinstance(data, dict) else None
        if isinstance(result, dict) and result.get("message_id") is not None:
            return str(result["message_id"])
        return None

    async def _send_chunks(
        self,
        client: httpx.AsyncClient,
        *,
        url: str,
        chat_id: str,
        chunks: list[str],
    ) -> str | None:
        last_message_id: str | None = None
        for chunk in chunks:
            msg_id = await self._send_chunk(client, url=url, chat_id=chat_id, chunk=chunk)
            if msg_id is not None:
                last_message_id = msg_id
        return last_message_id

    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult:
        """Send an HTML-formatted Telegram message (with plain-text fallback), honoring DRY_RUN."""
        formatted_body = format_message_body(text, header_title)
        mode = "proactive/telegram" if is_proactive else "reply/telegram"

        if self._settings.DRY_RUN:
            return self._log_dry_run(user, formatted_body, mode=mode)

        chat_id = (user.telegram_chat_id or "").strip()
        if not chat_id:
            logger.warning("Missing telegram_chat_id for user_id=%s", user.id)
            return SendResult(status="failed", error_detail="missing_telegram_chat_id")

        if not self._settings.TELEGRAM_BOT_TOKEN:
            logger.error("Telegram bot token is missing (DRY_RUN=false)")
            return SendResult(
                status="failed",
                error_detail="Telegram bot token is not configured",
            )

        chunks = chunk_telegram_message(formatted_body)
        url = self._method_url("sendMessage")

        try:
            if self._http_client is not None:
                provider_message_id = await self._send_chunks(
                    self._http_client, url=url, chat_id=chat_id, chunks=chunks
                )
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    provider_message_id = await self._send_chunks(
                        client, url=url, chat_id=chat_id, chunks=chunks
                    )
            return SendResult(status="sent", provider_message_id=provider_message_id)
        except httpx.HTTPError as exc:
            logger.warning(
                "Telegram API delivery failed for chat_id=%s mode=%s: %s",
                chat_id,
                mode,
                exc,
            )
            return SendResult(status="failed", error_detail=str(exc))
