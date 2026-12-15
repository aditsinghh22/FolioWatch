"""Abstract notification channel interface and shared DRY_RUN helper."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from app.db.models import User

logger = logging.getLogger(__name__)


@dataclass
class SendResult:
    """Result returned by a NotificationChannel delivery attempt."""

    status: Literal["sent", "dry_run", "failed"]
    provider_message_id: str | None = None
    error_detail: str | None = None


def format_message_body(text: str, header_title: str | None = None) -> str:
    """Format an outbound notification body with an optional bold WhatsApp header."""
    if header_title and header_title.strip():
        return f"*{header_title.strip()}*\n\n{text}"
    return text


class NotificationChannel(ABC):
    """Abstract outbound messaging channel for alerts, briefs, and chat replies."""

    @abstractmethod
    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult:
        """Deliver a formatted message to a user."""

    def _log_dry_run(
        self,
        user: User,
        formatted_body: str,
        *,
        mode: str,
    ) -> SendResult:
        """Log the exact outbound payload locally without making external HTTP calls."""
        logger.info(
            "[DRY_RUN] Notification to=%s mode=%s body=%s",
            user.whatsapp_phone,
            mode,
            formatted_body,
        )
        return SendResult(status="dry_run", provider_message_id="dry-run")
