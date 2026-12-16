"""Notification channel factory and exports."""

from __future__ import annotations

from app.channels.base import NotificationChannel, SendResult
from app.channels.telegram import TelegramChannel
from app.channels.whatsapp import WhatsAppChannel
from app.config import Settings, get_settings


def create_notification_channel(settings: Settings | None = None) -> NotificationChannel:
    """Instantiate the configured NotificationChannel based on NOTIFICATION_CHANNEL."""
    resolved = settings or get_settings()
    if resolved.NOTIFICATION_CHANNEL == "telegram":
        return TelegramChannel(settings=resolved)
    return WhatsAppChannel(settings=resolved)


__all__ = [
    "NotificationChannel",
    "SendResult",
    "TelegramChannel",
    "WhatsAppChannel",
    "create_notification_channel",
]
