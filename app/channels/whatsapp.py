"""Meta WhatsApp Cloud API adapter, 24h window selector, and HMAC verification."""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.channels.base import NotificationChannel, SendResult, format_message_body
from app.config import Settings, get_settings
from app.db.models import User
from app.time_utils import now_utc

logger = logging.getLogger(__name__)

CUSTOMER_SERVICE_WINDOW = timedelta(hours=23, minutes=30)
GRAPH_API_BASE_URL = "https://graph.facebook.com"


@dataclass(frozen=True)
class InboundWhatsAppMessage:
    """Parsed inbound WhatsApp text message from a Meta Cloud API webhook payload."""

    wa_message_id: str
    from_phone: str
    body: str
    timestamp: str | None = None


def is_within_24h_window(
    last_inbound_at: datetime | None,
    *,
    reference_utc: datetime | None = None,
) -> bool:
    """Return True if the user's last inbound message was within the last 23.5 hours."""
    if last_inbound_at is None:
        return False
    inbound_utc = (
        last_inbound_at.astimezone(UTC)
        if last_inbound_at.tzinfo is not None
        else last_inbound_at.replace(tzinfo=UTC)
    )
    ref_utc = reference_utc if reference_utc is not None else now_utc()
    return (ref_utc - inbound_utc) <= CUSTOMER_SERVICE_WINDOW


def verify_whatsapp_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str,
) -> bool:
    """Verify Meta's X-Hub-Signature-256 HMAC-SHA256 header over raw request bytes."""
    if not app_secret or not signature_header:
        return False
    cleaned = signature_header.strip()
    if not cleaned.lower().startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, cleaned.lower())


def extract_inbound_messages(payload: dict[str, Any]) -> list[InboundWhatsAppMessage]:
    """Extract inbound text messages from a Meta WhatsApp webhook JSON payload.

    Status callbacks (delivery/read receipts) and non-text messages are ignored.
    """
    extracted: list[InboundWhatsAppMessage] = []
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            for msg in value.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") != "text":
                    continue
                text_obj = msg.get("text")
                body = text_obj.get("body") if isinstance(text_obj, dict) else None
                wa_message_id = str(msg.get("id") or "").strip()
                from_phone = str(msg.get("from") or "").strip().lstrip("+")
                body_text = str(body or "").strip()
                if wa_message_id and from_phone and body_text:
                    ts = msg.get("timestamp")
                    extracted.append(
                        InboundWhatsAppMessage(
                            wa_message_id=wa_message_id,
                            from_phone=from_phone,
                            body=body_text,
                            timestamp=str(ts) if ts is not None else None,
                        )
                    )
    return extracted


class WhatsAppChannel(NotificationChannel):
    """NotificationChannel implementation backed by Meta WhatsApp Cloud API."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client

    def _messages_url(self) -> str:
        return (
            f"{GRAPH_API_BASE_URL}/"
            f"{self._settings.WHATSAPP_API_VERSION}/"
            f"{self._settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
        )

    def _should_use_template(self, user: User, *, is_proactive: bool) -> bool:
        """Select Meta utility template only when proactive, enabled, and outside 23.5h window."""
        if not is_proactive or not self._settings.WHATSAPP_USE_TEMPLATES:
            return False
        return not is_within_24h_window(user.last_whatsapp_inbound_at)

    def build_payload(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> tuple[dict[str, Any], str, str]:
        """Build the Meta WhatsApp Cloud API request payload and return (payload, mode, body)."""
        formatted_body = format_message_body(text, header_title)
        use_template = self._should_use_template(user, is_proactive=is_proactive)
        if use_template:
            payload: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": user.whatsapp_phone,
                "type": "template",
                "template": {
                    "name": self._settings.WHATSAPP_ALERT_TEMPLATE_NAME,
                    "language": {"code": self._settings.WHATSAPP_TEMPLATE_LANG},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [{"type": "text", "text": formatted_body}],
                        }
                    ],
                },
            }
            mode = "proactive/template"
        else:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": user.whatsapp_phone,
                "type": "text",
                "text": {
                    "preview_url": False,
                    "body": formatted_body,
                },
            }
            mode = "proactive/text" if is_proactive else "reply/text"
        return payload, mode, formatted_body

    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult:
        """Send a WhatsApp message (free-form text or utility template), honoring DRY_RUN."""
        payload, mode, formatted_body = self.build_payload(
            user,
            text,
            is_proactive=is_proactive,
            header_title=header_title,
        )

        if self._settings.DRY_RUN:
            return self._log_dry_run(user, formatted_body, mode=mode)

        if not self._settings.WHATSAPP_PHONE_NUMBER_ID or not self._settings.WHATSAPP_ACCESS_TOKEN:
            logger.error("WhatsApp Cloud API credentials are missing (DRY_RUN=false)")
            return SendResult(
                status="failed",
                error_detail="WhatsApp Cloud API credentials are not configured",
            )

        headers = {
            "Authorization": f"Bearer {self._settings.WHATSAPP_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        }
        url = self._messages_url()

        try:
            if self._http_client is not None:
                response = await self._http_client.post(url, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
            messages = data.get("messages") if isinstance(data, dict) else None
            provider_message_id: str | None = None
            if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                raw_id = messages[0].get("id")
                provider_message_id = str(raw_id) if raw_id else None
            return SendResult(status="sent", provider_message_id=provider_message_id)
        except httpx.HTTPError as exc:
            logger.warning(
                "WhatsApp API delivery failed for to=%s mode=%s: %s",
                user.whatsapp_phone,
                mode,
                exc,
            )
            return SendResult(status="failed", error_detail=str(exc))
