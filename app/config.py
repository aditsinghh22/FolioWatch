"""Application configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def validate_fernet_key(key: str) -> str:
    """Validate that a string is a non-empty, valid base64-encoded Fernet key."""
    if not key:
        raise ValueError("ENCRYPTION_KEY is required and cannot be empty")
    try:
        Fernet(key.encode("utf-8"))
    except (ValueError, TypeError):
        raise ValueError("ENCRYPTION_KEY must be a valid base64 Fernet key") from None
    return key


class Settings(BaseSettings):
    """Runtime settings for FolioWatch loaded via Pydantic BaseSettings."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    APP_ENV: str = "development"
    BASE_URL: str = "http://localhost:8000"
    DRY_RUN: bool = True
    INTERNAL_API_SECRET: str = "change-me-32-chars"
    ENCRYPTION_KEY: str = ""

    # Hosted Supabase Cloud (ap-south-1)
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""

    # Google Gemini
    GEMINI_API_KEY: str = ""
    GEMINI_WEEKLY_MODEL: str = "gemini-4-hydrogen"
    GEMINI_DAILY_MODEL: str = "gemini-3.8-flash"
    GEMINI_FALLBACK_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_INTENT_MODEL: str = "gemini-3.5-flash-lite"
    # false uses free Google News India RSS (Free Tier ready);
    # flip to true on Gemini Paid Tier for native Google Search grounding.
    GEMINI_ENABLE_SEARCH_GROUNDING: bool = False

    # Meta WhatsApp Cloud API
    WHATSAPP_API_VERSION: str = "v21.0"
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    WHATSAPP_USE_TEMPLATES: bool = False
    WHATSAPP_ALERT_TEMPLATE_NAME: str = "foliowatch_alert"
    WHATSAPP_TEMPLATE_LANG: str = "en"

    # Notification Channel Selector & Telegram Bot API
    NOTIFICATION_CHANNEL: Literal["whatsapp", "telegram"] = "whatsapp"
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_WEBHOOK_SECRET: str = ""
    TELEGRAM_POLLING_ENABLED: bool = False

    @field_validator("ENCRYPTION_KEY")
    @classmethod
    def _validate_optional_encryption_key(cls, value: str) -> str:
        """Validate Fernet key format whenever ENCRYPTION_KEY is provided."""
        if value:
            return validate_fernet_key(value)
        return value

    def require_encryption_key(self) -> str:
        """Return a validated ENCRYPTION_KEY or raise ValueError if missing/invalid."""
        return validate_fernet_key(self.ENCRYPTION_KEY)


@lru_cache
def get_settings() -> Settings:
    """Return the cached singleton Settings instance."""
    return Settings()
