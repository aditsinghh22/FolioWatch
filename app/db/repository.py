"""Database repository encapsulating all Supabase queries and domain mapping."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from uuid import UUID

from app.db.client import get_supabase_client
from app.db.models import (
    AlertRecord,
    BrokerCredentials,
    ChatMessage,
    Holding,
    PriceSnapshot,
    User,
)
from app.time_utils import now_utc

_QUANT_4 = Decimal("0.0001")


def _to_utc_iso(dt: datetime) -> str:
    """Serialize a datetime to an ISO-8601 UTC string."""
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


def _parse_utc_dt(value: datetime | str) -> datetime:
    """Parse an ISO timestamp string or datetime into a UTC-aware datetime."""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.astimezone(UTC)


class PortfolioRepository:
    """Repository for all FolioWatch Postgres read/write operations."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client if client is not None else get_supabase_client()

    # ─────────────── USERS & CREDENTIALS ───────────────

    def get_active_users(self) -> list[User]:
        """Return all active users."""
        resp = self._client.table("users").select("*").eq("active", True).execute()
        return [User.model_validate(row) for row in (resp.data or [])]

    def get_user_by_id(self, user_id: UUID) -> User | None:
        """Fetch a single user by UUID, or None if not found."""
        resp = (
            self._client.table("users")
            .select("*")
            .eq("id", str(user_id))
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return User.model_validate(rows[0]) if rows else None

    def get_user_by_phone(self, whatsapp_phone: str) -> User | None:
        """Fetch a user by WhatsApp E.164 digits, or None if unknown."""
        resp = (
            self._client.table("users")
            .select("*")
            .eq("whatsapp_phone", whatsapp_phone)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return User.model_validate(rows[0]) if rows else None

    def get_user_by_telegram_chat_id(self, chat_id: str) -> User | None:
        """Fetch a user by Telegram chat ID, or None if unknown."""
        normalized = str(chat_id).strip()
        if not normalized:
            return None
        resp = (
            self._client.table("users")
            .select("*")
            .eq("telegram_chat_id", normalized)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return User.model_validate(rows[0]) if rows else None

    def touch_user_inbound_timestamp(self, user_id: UUID, at: datetime) -> None:
        """Update last_whatsapp_inbound_at for 24-hour messaging window tracking."""
        now_iso = _to_utc_iso(now_utc())
        (
            self._client.table("users")
            .update({"last_whatsapp_inbound_at": _to_utc_iso(at), "updated_at": now_iso})
            .eq("id", str(user_id))
            .execute()
        )

    def get_broker_credentials(self, user_id: UUID) -> BrokerCredentials | None:
        """Fetch encrypted Zerodha credentials for a user."""
        resp = (
            self._client.table("broker_credentials")
            .select("*")
            .eq("user_id", str(user_id))
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return BrokerCredentials.model_validate(rows[0]) if rows else None

    def update_broker_token(
        self,
        user_id: UUID,
        access_token_enc: str,
        expires_at: datetime,
        synced_at: datetime,
    ) -> None:
        """Persist a newly exchanged encrypted Zerodha access token and expiry."""
        (
            self._client.table("broker_credentials")
            .update(
                {
                    "access_token_enc": access_token_enc,
                    "token_expires_at": _to_utc_iso(expires_at),
                    "last_synced_at": _to_utc_iso(synced_at),
                    "updated_at": _to_utc_iso(now_utc()),
                }
            )
            .eq("user_id", str(user_id))
            .execute()
        )

    # ─────────────── OAUTH STATES ───────────────

    def create_oauth_state(self, user_id: UUID, ttl_minutes: int = 15) -> str:
        """Create and persist a short-lived, single-use OAuth sync token."""
        token = secrets.token_urlsafe(32)
        expires_at = now_utc() + timedelta(minutes=ttl_minutes)
        (
            self._client.table("oauth_states")
            .insert(
                {
                    "token": token,
                    "user_id": str(user_id),
                    "expires_at": _to_utc_iso(expires_at),
                    "consumed": False,
                }
            )
            .execute()
        )
        return token

    def get_valid_oauth_state(self, token: str) -> UUID | None:
        """Return the associated user_id if the OAuth token is unconsumed and unexpired."""
        now_dt = now_utc()
        resp = (
            self._client.table("oauth_states")
            .select("*")
            .eq("token", token)
            .eq("consumed", False)
            .gt("expires_at", _to_utc_iso(now_dt))
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        if not rows:
            return None
        row = rows[0]
        if row.get("consumed"):
            return None
        if _parse_utc_dt(row["expires_at"]) <= now_dt:
            return None
        return UUID(str(row["user_id"]))

    def consume_valid_oauth_state_for_user(self, user_id: UUID) -> bool:
        """Consume the newest valid OAuth state for a user during callback."""
        now_dt = now_utc()
        resp = (
            self._client.table("oauth_states")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("consumed", False)
            .gt("expires_at", _to_utc_iso(now_dt))
            .order("expires_at", desc=True)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        if not rows:
            return False
        row = rows[0]
        if row.get("consumed") or _parse_utc_dt(row["expires_at"]) <= now_dt:
            return False

        update_resp = (
            self._client.table("oauth_states")
            .update({"consumed": True})
            .eq("token", row["token"])
            .eq("consumed", False)
            .execute()
        )
        return bool(update_resp.data)

    # ─────────────── HOLDINGS ───────────────

    def get_user_holdings(self, user_id: UUID) -> list[Holding]:
        """Return active holdings (quantity > 0) for a user."""
        resp = (
            self._client.table("holdings")
            .select("*")
            .eq("user_id", str(user_id))
            .gt("quantity", 0)
            .execute()
        )
        holdings = [Holding.model_validate(row) for row in (resp.data or [])]
        return [h for h in holdings if h.quantity > 0]

    def get_all_tracked_symbols(self) -> list[str]:
        """Return distinct tradingsymbols with quantity > 0 across active users."""
        active_users = self.get_active_users()
        if not active_users:
            return []
        active_ids = [str(u.id) for u in active_users]
        resp = (
            self._client.table("holdings")
            .select("tradingsymbol, user_id, quantity")
            .in_("user_id", active_ids)
            .gt("quantity", 0)
            .execute()
        )
        symbols = {
            row["tradingsymbol"]
            for row in (resp.data or [])
            if Decimal(str(row.get("quantity", 0))) > 0
        }
        return sorted(symbols)

    def replace_zerodha_holdings(self, user_id: UUID, holdings: list[Holding]) -> int:
        """Replace cached Zerodha holdings for a user while preserving manual_chat entries."""
        (
            self._client.table("holdings")
            .delete()
            .eq("user_id", str(user_id))
            .eq("source", "zerodha")
            .execute()
        )
        if not holdings:
            return 0

        now_iso = _to_utc_iso(now_utc())
        rows = [
            {
                "user_id": str(user_id),
                "tradingsymbol": h.tradingsymbol,
                "exchange": h.exchange,
                "isin": h.isin,
                "sector": h.sector,
                "quantity": str(h.quantity),
                "average_price": str(h.average_price),
                "last_known_price": (
                    str(h.last_known_price) if h.last_known_price is not None else None
                ),
                "source": "zerodha",
                "updated_at": now_iso,
            }
            for h in holdings
        ]
        self._client.table("holdings").upsert(
            rows, on_conflict="user_id,tradingsymbol,exchange"
        ).execute()
        return len(rows)

    def apply_manual_trade(
        self,
        user_id: UUID,
        symbol: str,
        action: Literal["buy", "sell"],
        quantity: Decimal,
        price: Decimal | None,
    ) -> Holding | None:
        """Apply a WhatsApp-reported buy or sell trade to cached holdings."""
        if quantity <= 0:
            raise ValueError("Trade quantity must be positive")

        normalized_symbol = symbol.strip().upper()
        resp = (
            self._client.table("holdings")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("tradingsymbol", normalized_symbol)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        existing = Holding.model_validate(rows[0]) if rows else None
        now_iso = _to_utc_iso(now_utc())

        if action == "buy":
            if price is None or price < 0:
                raise ValueError("Buy price is required and must be non-negative")

            if existing is not None:
                old_qty = existing.quantity
                old_avg = existing.average_price
                new_qty = (old_qty + quantity).quantize(_QUANT_4, rounding=ROUND_HALF_UP)
                new_avg = (
                    ((old_qty * old_avg) + (quantity * price)) / (old_qty + quantity)
                ).quantize(_QUANT_4, rounding=ROUND_HALF_UP)
                exchange = existing.exchange
                isin = existing.isin
                sector = existing.sector
            else:
                new_qty = quantity.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
                new_avg = price.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
                exchange = "NSE"
                isin = None
                sector = None

            payload = {
                "user_id": str(user_id),
                "tradingsymbol": normalized_symbol,
                "exchange": exchange,
                "isin": isin,
                "sector": sector,
                "quantity": str(new_qty),
                "average_price": str(new_avg),
                "last_known_price": str(price.quantize(_QUANT_4, rounding=ROUND_HALF_UP)),
                "source": "manual_chat",
                "updated_at": now_iso,
            }
            upsert_resp = (
                self._client.table("holdings")
                .upsert(payload, on_conflict="user_id,tradingsymbol,exchange")
                .execute()
            )
            saved_rows = upsert_resp.data or [payload]
            return Holding.model_validate(saved_rows[0])

        # action == "sell"
        if existing is None:
            return None

        remaining_qty = (existing.quantity - quantity).quantize(
            _QUANT_4, rounding=ROUND_HALF_UP
        )
        if remaining_qty <= 0:
            (
                self._client.table("holdings")
                .delete()
                .eq("user_id", str(user_id))
                .eq("tradingsymbol", normalized_symbol)
                .eq("exchange", existing.exchange)
                .execute()
            )
            return None

        update_payload: dict[str, Any] = {
            "quantity": str(remaining_qty),
            "source": "manual_chat",
            "updated_at": now_iso,
        }
        if price is not None and price >= 0:
            update_payload["last_known_price"] = str(
                price.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
            )

        update_resp = (
            self._client.table("holdings")
            .update(update_payload)
            .eq("user_id", str(user_id))
            .eq("tradingsymbol", normalized_symbol)
            .eq("exchange", existing.exchange)
            .execute()
        )
        if update_resp.data:
            return Holding.model_validate(update_resp.data[0])
        return existing.model_copy(
            update={
                "quantity": remaining_qty,
                "source": "manual_chat",
                "last_known_price": (
                    price.quantize(_QUANT_4, rounding=ROUND_HALF_UP)
                    if price is not None and price >= 0
                    else existing.last_known_price
                ),
            }
        )

    # ─────────────── PRICE SNAPSHOTS ───────────────

    def insert_price_snapshots(self, snapshots: list[PriceSnapshot]) -> None:
        """Persist a batch of intraday price snapshots."""
        if not snapshots:
            return
        rows = [
            {
                "tradingsymbol": s.tradingsymbol,
                "exchange": s.exchange,
                "price": str(s.price),
                "prev_close": str(s.prev_close),
                "day_change_pct": str(s.day_change_pct),
                "volume": s.volume,
                "avg_volume_20d": s.avg_volume_20d,
                "captured_at": _to_utc_iso(s.captured_at),
            }
            for s in snapshots
        ]
        self._client.table("price_snapshots").insert(rows).execute()

    def get_snapshot_around_minutes_ago(
        self,
        symbol: str,
        minutes: int = 30,
        tolerance_minutes: int = 10,
    ) -> PriceSnapshot | None:
        """Fetch the snapshot closest to `minutes` ago within +/- `tolerance_minutes`."""
        target = now_utc() - timedelta(minutes=minutes)
        window_start = target - timedelta(minutes=tolerance_minutes)
        window_end = target + timedelta(minutes=tolerance_minutes)

        resp = (
            self._client.table("price_snapshots")
            .select("*")
            .eq("tradingsymbol", symbol)
            .gte("captured_at", _to_utc_iso(window_start))
            .lte("captured_at", _to_utc_iso(window_end))
            .execute()
        )
        candidates = [PriceSnapshot.model_validate(row) for row in (resp.data or [])]
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda s: abs((_parse_utc_dt(s.captured_at) - target).total_seconds()),
        )

    def prune_old_snapshots(self, keep_days: int = 14) -> None:
        """Delete price snapshots older than `keep_days`."""
        cutoff = now_utc() - timedelta(days=keep_days)
        (
            self._client.table("price_snapshots")
            .delete()
            .lt("captured_at", _to_utc_iso(cutoff))
            .execute()
        )

    # ─────────────── ALERTS & CHAT ───────────────

    def get_recent_alerts(
        self,
        user_id: UUID,
        symbol: str,
        since_utc: datetime,
    ) -> list[AlertRecord]:
        """Return alerts for a user & symbol created at or after `since_utc`."""
        resp = (
            self._client.table("alerts")
            .select("*")
            .eq("user_id", str(user_id))
            .eq("tradingsymbol", symbol)
            .gte("created_at", _to_utc_iso(since_utc))
            .order("created_at", desc=True)
            .execute()
        )
        return [AlertRecord.model_validate(row) for row in (resp.data or [])]

    def alert_exists_by_dedupe_key(self, dedupe_key: str) -> bool:
        """Check whether an alert with the given deterministic dedupe_key already exists."""
        resp = (
            self._client.table("alerts")
            .select("id")
            .eq("dedupe_key", dedupe_key)
            .limit(1)
            .execute()
        )
        return bool(resp.data)

    def record_alert(self, alert: AlertRecord) -> AlertRecord:
        """Insert a new alert record and return the persisted AlertRecord."""
        payload = alert.model_dump(mode="json", exclude_none=True)
        resp = self._client.table("alerts").insert(payload).execute()
        rows = resp.data or [payload]
        return AlertRecord.model_validate(rows[0])

    def update_alert_delivery(
        self,
        alert_id: UUID,
        status: str,
        provider_msg_id: str | None,
        error_detail: str | None,
    ) -> None:
        """Update delivery status, provider message ID, or error detail for an alert."""
        (
            self._client.table("alerts")
            .update(
                {
                    "delivery_status": status,
                    "provider_message_id": provider_msg_id,
                    "error_detail": error_detail,
                }
            )
            .eq("id", str(alert_id))
            .execute()
        )

    def chat_message_exists(self, wa_message_id: str) -> bool:
        """Return True if a WhatsApp message ID has already been processed."""
        resp = (
            self._client.table("chat_messages")
            .select("id")
            .eq("wa_message_id", wa_message_id)
            .limit(1)
            .execute()
        )
        return bool(resp.data)

    def insert_chat_message(self, msg: ChatMessage) -> ChatMessage:
        """Insert a chat message record and return the persisted ChatMessage."""
        payload = msg.model_dump(mode="json", exclude_none=True)
        resp = self._client.table("chat_messages").insert(payload).execute()
        rows = resp.data or [payload]
        return ChatMessage.model_validate(rows[0])

    def get_recent_chat_history(self, user_id: UUID, limit: int = 8) -> list[ChatMessage]:
        """Return the latest `limit` chat messages ordered chronologically (oldest first)."""
        resp = (
            self._client.table("chat_messages")
            .select("*")
            .eq("user_id", str(user_id))
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        messages = [ChatMessage.model_validate(row) for row in (resp.data or [])]
        messages.reverse()
        return messages
