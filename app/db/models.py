"""Strict Pydantic v2 domain models for FolioWatch."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.time_utils import now_utc

AlertType = Literal[
    "intraday_pct",
    "rapid_move",
    "inr_impact",
    "volume_spike",
    "pre_market",
    "post_market",
    "weekly_review",
]
DeliveryStatus = Literal["pending", "sent", "dry_run", "failed"]


class User(BaseModel):
    """Monitored investor profile and per-user watchdog thresholds."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    display_name: str
    whatsapp_phone: str
    telegram_chat_id: str | None = None
    preferred_lang: Literal["en", "hinglish"] = "en"

    alert_pct_threshold: Decimal = Decimal("3.00")
    rapid_move_pct_threshold: Decimal = Decimal("2.00")
    alert_inr_threshold: Decimal = Decimal("5000.00")
    volume_multiplier: Decimal = Decimal("2.50")
    cooldown_minutes: int = 180

    active: bool = True
    last_whatsapp_inbound_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class BrokerCredentials(BaseModel):
    """Encrypted Zerodha Kite Connect credentials for a user."""

    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    broker: Literal["zerodha"] = "zerodha"
    api_key: str
    api_secret_enc: str
    access_token_enc: str | None = None
    token_expires_at: datetime | None = None
    last_synced_at: datetime | None = None
    updated_at: datetime | None = None


class Holding(BaseModel):
    """Cached equity holding used as the watchdog source of truth."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID | None = None
    user_id: UUID
    tradingsymbol: str
    exchange: Literal["NSE", "BSE"] = "NSE"
    isin: str | None = None
    sector: str | None = None
    quantity: Decimal
    average_price: Decimal
    last_known_price: Decimal | None = None
    source: Literal["zerodha", "manual_chat"] = "zerodha"
    updated_at: datetime | None = None


class PriceSnapshot(BaseModel):
    """Intraday quote snapshot persisted for 30-minute rapid-move checks."""

    model_config = ConfigDict(from_attributes=True)

    id: int | None = None
    tradingsymbol: str
    exchange: str = "NSE"
    price: Decimal
    prev_close: Decimal
    day_change_pct: Decimal
    volume: int | None = None
    avg_volume_20d: int | None = None
    captured_at: datetime = Field(default_factory=now_utc)


class AlertRecord(BaseModel):
    """Persisted outbound alert or brief record with deduplication metadata."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID | None = None
    user_id: UUID
    dedupe_key: str
    tradingsymbol: str | None = None
    alert_type: AlertType
    severity_tier: int = Field(default=1, ge=1, le=3)
    trigger_payload: dict[str, Any]
    message_body: str
    delivery_status: DeliveryStatus = "pending"
    provider_message_id: str | None = None
    error_detail: str | None = None
    created_at: datetime | None = None


class ChatMessage(BaseModel):
    """2-way WhatsApp message history item."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID | None = None
    user_id: UUID
    direction: Literal["inbound", "outbound"]
    wa_message_id: str | None = None
    body: str
    intent: str | None = None
    created_at: datetime | None = None


class Quote(BaseModel):
    """Live market quote returned by MarketDataProvider."""

    tradingsymbol: str
    price: float
    prev_close: float
    day_change_pct: float
    volume: int | None = None
    avg_volume_20d: int | None = None
    sector: str | None = None
    captured_at: datetime = Field(default_factory=now_utc)


class MarketContext(BaseModel):
    """Broader Indian market indices and sector performance context."""

    nifty50_pct: float
    india_vix: float
    sector_changes: dict[str, float] = Field(default_factory=dict)


class AnomalyTrigger(BaseModel):
    """Deterministic anomaly event emitted by the watchdog rules engine."""

    user_id: UUID
    tradingsymbol: str
    alert_type: Literal["intraday_pct", "rapid_move", "inr_impact", "volume_spike"]
    severity_tier: int = Field(ge=1, le=3)
    dedupe_key: str
    current_price: float
    prev_close: float
    day_change_pct: float
    change_30m_pct: float | None = None
    quantity: float
    average_price: float
    position_value_inr: float
    portfolio_weight_pct: float
    day_pnl_inr: float
    total_pnl_inr: float
    volume_ratio: float | None = None
    sector: str | None = None
    sector_change_pct: float | None = None
    nifty50_pct: float | None = None
