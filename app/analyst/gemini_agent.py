"""Google Gemini AI analyst client, model routing, and 2-way chat handler."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.analyst.prompts import (
    build_anomaly_alert_prompts,
    build_chat_question_prompts,
    build_intent_classifier_prompts,
    build_post_market_prompts,
    build_pre_market_prompts,
    build_weekly_review_prompts,
)
from app.config import Settings, get_settings
from app.db.models import AnomalyTrigger, ChatMessage, Holding, MarketContext, Quote, User
from app.db.repository import PortfolioRepository
from app.market.base import MarketDataProvider

logger = logging.getLogger(__name__)

SYNC_COMMANDS: frozenset[str] = frozenset({"sync", "/sync", "refresh"})


class InboundIntent(BaseModel):
    """Structured JSON intent parsed from an inbound WhatsApp message."""

    intent: Literal["portfolio_update", "question", "sync"]
    action: Literal["buy", "sell"] | None = None
    tradingsymbol: str | None = None
    quantity: float | None = None
    price: float | None = None


@dataclass
class InboundChatResult:
    """Result returned by handling an inbound WhatsApp message."""

    reply_text: str
    intent: str
    parsed_intent: InboundIntent | None = None


def is_sync_command(text: str) -> bool:
    """Return True if the message matches the deterministic Zerodha sync fast path."""
    return text.strip().lower() in SYNC_COMMANDS


def _normalize_symbol(symbol: str | None) -> str | None:
    """Normalize an extracted NSE tradingsymbol by uppercasing and stripping suffixes."""
    if not symbol:
        return None
    cleaned = symbol.strip().upper()
    if cleaned.endswith((".NS", ".BO")):
        cleaned = cleaned[:-3]
    return cleaned or None


class GeminiAnalyst:
    """Async Gemini Flash/Pro analyst with Google Search grounding and structured chat routing."""

    def __init__(
        self,
        *,
        client: genai.Client | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client

    def _get_client(self) -> genai.Client:
        """Return the configured Gemini client, initializing it lazily on first LLM call."""
        if self._client is None:
            if not self._settings.GEMINI_API_KEY:
                raise ValueError("GEMINI_API_KEY is required to invoke GeminiAnalyst")
            self._client = genai.Client(api_key=self._settings.GEMINI_API_KEY)
        return self._client

    async def _generate_grounded(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        """Invoke Gemini with Google Search grounding enabled and return stripped text."""
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        )
        response = await self._get_client().aio.models.generate_content(
            model=model,
            contents=user_prompt,
            config=config,
        )
        text = (response.text or "").strip()
        if not text:
            raise ValueError(f"Gemini model '{model}' returned an empty response")
        return text

    async def generate_anomaly_alert(
        self,
        user: User,
        trigger: AnomalyTrigger,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate a concise WhatsApp intraday anomaly alert using Gemini Flash + Search."""
        system_prompt, user_prompt = build_anomaly_alert_prompts(
            user=user,
            trigger=trigger,
            market_context=market_context,
        )
        return await self._generate_grounded(
            model=self._settings.GEMINI_FLASH_MODEL,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    async def generate_pre_market_brief(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the 08:45 IST pre-market brief using Gemini Flash + Search."""
        system_prompt, user_prompt = build_pre_market_prompts(
            user=user,
            holdings=holdings,
            quotes=quotes,
            market_context=market_context,
        )
        return await self._generate_grounded(
            model=self._settings.GEMINI_FLASH_MODEL,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    async def generate_post_market_wrap(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the 16:00 IST post-market closing wrap using Gemini Flash + Search."""
        system_prompt, user_prompt = build_post_market_prompts(
            user=user,
            holdings=holdings,
            quotes=quotes,
            market_context=market_context,
        )
        return await self._generate_grounded(
            model=self._settings.GEMINI_FLASH_MODEL,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    async def generate_weekly_review(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the Sunday 18:00 IST weekly review using Gemini Pro + Search."""
        system_prompt, user_prompt = build_weekly_review_prompts(
            user=user,
            holdings=holdings,
            quotes=quotes,
            market_context=market_context,
        )
        return await self._generate_grounded(
            model=self._settings.GEMINI_PRO_MODEL,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    async def answer_user_question(
        self,
        user: User,
        question: str,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        chat_history: list[ChatMessage] | None = None,
    ) -> str:
        """Answer a 2-way WhatsApp portfolio/market question using Gemini Flash + Search."""
        system_prompt, user_prompt = build_chat_question_prompts(
            user=user,
            question=question,
            holdings=holdings,
            quotes=quotes,
            chat_history=(chat_history or [])[-6:],
        )
        return await self._generate_grounded(
            model=self._settings.GEMINI_FLASH_MODEL,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

    async def classify_inbound_message(self, text: str) -> InboundIntent:
        """Classify an inbound message, using zero-LLM fast path for sync keywords."""
        if is_sync_command(text):
            return InboundIntent(intent="sync")

        system_prompt, user_prompt = build_intent_classifier_prompts(text)
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema=InboundIntent,
        )
        response = await self._get_client().aio.models.generate_content(
            model=self._settings.GEMINI_FLASH_MODEL,
            contents=user_prompt,
            config=config,
        )

        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, InboundIntent):
            result = parsed
        else:
            raw_json = (response.text or "").strip()
            if not raw_json:
                raise ValueError("Gemini intent classifier returned an empty response")
            result = InboundIntent.model_validate_json(raw_json)

        normalized_symbol = _normalize_symbol(result.tradingsymbol)
        if normalized_symbol != result.tradingsymbol:
            result = result.model_copy(update={"tradingsymbol": normalized_symbol})
        return result

    async def handle_inbound_message(
        self,
        user: User,
        text: str,
        repo: PortfolioRepository,
        market_provider: MarketDataProvider | None = None,
        *,
        base_url: str | None = None,
    ) -> InboundChatResult:
        """Process an inbound WhatsApp message via sync fast path or Gemini intent routing."""
        if is_sync_command(text):
            return await self._handle_sync_request(user=user, repo=repo, base_url=base_url)

        parsed = await self.classify_inbound_message(text)
        if parsed.intent == "sync":
            return await self._handle_sync_request(
                user=user,
                repo=repo,
                base_url=base_url,
                parsed_intent=parsed,
            )

        if parsed.intent == "portfolio_update":
            return await self._handle_portfolio_update(user=user, repo=repo, parsed=parsed)

        holdings = await asyncio.to_thread(repo.get_user_holdings, user.id)
        quotes: dict[str, Quote] = {}
        if market_provider is not None and holdings:
            try:
                quotes = await market_provider.fetch_quotes([h.tradingsymbol for h in holdings])
            except Exception as exc:
                logger.warning(
                    "Failed to fetch live quotes during chat Q&A for user %s: %s",
                    user.id,
                    exc,
                )

        chat_history = await asyncio.to_thread(repo.get_recent_chat_history, user.id, 6)
        reply = await self.answer_user_question(
            user=user,
            question=text,
            holdings=holdings,
            quotes=quotes,
            chat_history=chat_history,
        )
        return InboundChatResult(reply_text=reply, intent="question", parsed_intent=parsed)

    async def _handle_sync_request(
        self,
        *,
        user: User,
        repo: PortfolioRepository,
        base_url: str | None,
        parsed_intent: InboundIntent | None = None,
    ) -> InboundChatResult:
        token = await asyncio.to_thread(repo.create_oauth_state, user.id)
        root_url = (base_url or self._settings.BASE_URL).rstrip("/")
        sync_url = f"{root_url}/sync/start/{token}"
        if user.preferred_lang == "hinglish":
            reply = (
                "Apne Zerodha holdings sync karne ke liye is link par tap karein "
                f"(15 mins mein expire hoga):\n{sync_url}"
            )
        else:
            reply = (
                "Tap here to sync your Zerodha holdings (link expires in 15 mins):\n"
                f"{sync_url}"
            )
        return InboundChatResult(
            reply_text=reply,
            intent="sync",
            parsed_intent=parsed_intent or InboundIntent(intent="sync"),
        )

    async def _handle_portfolio_update(
        self,
        *,
        user: User,
        repo: PortfolioRepository,
        parsed: InboundIntent,
    ) -> InboundChatResult:
        symbol = _normalize_symbol(parsed.tradingsymbol)
        action = parsed.action
        qty = parsed.quantity

        if action not in ("buy", "sell") or not symbol or qty is None or qty <= 0:
            if user.preferred_lang == "hinglish":
                reply = (
                    "Trade update karne ke liye please ticker, quantity, aur buy/sell "
                    "clear likhein (jaise: 'Bought 20 TCS at 3950')."
                )
            else:
                reply = (
                    "Please share the stock ticker, quantity, and whether you bought or sold "
                    "(e.g., 'Bought 20 TCS at 3950')."
                )
            return InboundChatResult(
                reply_text=reply,
                intent="portfolio_update",
                parsed_intent=parsed,
            )

        if action == "buy" and parsed.price is None:
            if user.preferred_lang == "hinglish":
                reply = (
                    f"Samajh gaya — aapne {qty:g} *{symbol}* buy kiye hain. "
                    "Per share buy price (₹ mein) kya tha?"
                )
            else:
                reply = (
                    f"Got it — buying {qty:g} *{symbol}*. "
                    "What was your buy price per share (in ₹)?"
                )
            return InboundChatResult(
                reply_text=reply,
                intent="portfolio_update",
                parsed_intent=parsed,
            )

        price_dec = Decimal(str(parsed.price)) if parsed.price is not None else None
        updated = await asyncio.to_thread(
            repo.apply_manual_trade,
            user.id,
            symbol,
            action,
            Decimal(str(qty)),
            price_dec,
        )

        if updated is None:
            if user.preferred_lang == "hinglish":
                reply = (
                    f"*{symbol}* update ho gaya: position close ho gayi hai "
                    "(0 shares bache hain)."
                )
            else:
                reply = f"Updated *{symbol}*: position closed (0 shares remaining)."
        else:
            qty_str = f"{float(updated.quantity):g}"
            avg_str = f"₹{float(updated.average_price):,.2f}"
            if user.preferred_lang == "hinglish":
                reply = (
                    f"*{updated.tradingsymbol}* update ho gaya: "
                    f"{qty_str} shares @ {avg_str} avg."
                )
            else:
                reply = f"Updated *{updated.tradingsymbol}*: {qty_str} shares @ {avg_str} avg."

        return InboundChatResult(
            reply_text=reply,
            intent="portfolio_update",
            parsed_intent=parsed,
        )
