"""Google Gemini AI analyst client, model routing, and 2-way chat handler."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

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
from app.market.news_provider import GoogleNewsRSSProvider, NewsHeadline, NewsProvider

logger = logging.getLogger(__name__)

SYNC_COMMANDS: frozenset[str] = frozenset({"sync", "/sync", "refresh"})

_PENDING_BUY_PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"Got it — buying (?P<qty>\d+(?:\.\d+)?) \*(?P<symbol>[A-Z0-9._-]+)\*\. "
        r"What was your buy price per share",
    ),
    re.compile(
        r"Samajh gaya — aapne (?P<qty>\d+(?:\.\d+)?) \*(?P<symbol>[A-Z0-9._-]+)\* "
        r"buy kiye hain\. Per share buy price",
    ),
)

_STANDALONE_PRICE_RE = re.compile(
    r"^\s*(?:(?:at|@|price(?:\s+(?:is|was))?|rate(?:\s+(?:is|was))?)\s*)?"
    r"(?:₹|rs\.?|inr)?\s*"
    r"(?P<price>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(?:rs\.?|inr|₹|per\s+share|each|only))?\s*[.!]?\s*$",
    re.IGNORECASE,
)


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
    cleaned = symbol.strip().lstrip("$").upper()
    if cleaned.endswith((".NS", ".BO")):
        cleaned = cleaned[:-3]
    return cleaned or None


def _is_complete_portfolio_update(parsed: InboundIntent) -> bool:
    """Return True if `parsed` has all required fields for a manual trade write."""
    if parsed.intent != "portfolio_update":
        return False
    if parsed.action not in ("buy", "sell"):
        return False
    if not _normalize_symbol(parsed.tradingsymbol):
        return False
    if parsed.quantity is None or parsed.quantity <= 0:
        return False
    if parsed.action == "buy" and (parsed.price is None or parsed.price < 0):
        return False
    return True


def _extract_pending_buy_from_prompt(prompt_text: str) -> tuple[str, float] | None:
    """Extract `(symbol, quantity)` from FolioWatch's outbound buy-price clarification."""
    for pattern in _PENDING_BUY_PROMPT_PATTERNS:
        match = pattern.search(prompt_text)
        if match:
            symbol = _normalize_symbol(match.group("symbol"))
            qty = float(match.group("qty"))
            if symbol and qty > 0:
                return symbol, qty
    return None


def _extract_standalone_price(text: str) -> float | None:
    """Parse a standalone per-share price reply such as '3950', '₹3,950', or 'at 3950'."""
    match = _STANDALONE_PRICE_RE.match(text)
    if not match:
        return None
    try:
        price = float(match.group("price").replace(",", ""))
    except ValueError:
        return None
    return price if price > 0 else None


def _resolve_pending_trade_from_history(
    text: str,
    parsed: InboundIntent,
    chat_history: list[ChatMessage] | None,
) -> InboundIntent:
    """Resolve a bare price reply when the immediately preceding bot message asked for it."""
    if _is_complete_portfolio_update(parsed) or parsed.intent == "sync" or not chat_history:
        return parsed

    candidate = chat_history[-1]
    if (
        candidate.direction == "inbound"
        and candidate.body.strip() == text.strip()
        and len(chat_history) >= 2
    ):
        candidate = chat_history[-2]
    if candidate.direction != "outbound":
        return parsed

    pending = _extract_pending_buy_from_prompt(candidate.body)
    if pending is None:
        return parsed

    price = (
        parsed.price
        if parsed.intent == "portfolio_update" and parsed.price is not None and parsed.price > 0
        else _extract_standalone_price(text)
    )
    if price is None:
        return parsed

    symbol, qty = pending
    return InboundIntent(
        intent="portfolio_update",
        action="buy",
        tradingsymbol=symbol,
        quantity=qty,
        price=price,
    )


def _dedupe_models(models: list[str]) -> list[str]:
    """Preserve order while removing blank or duplicate model names."""
    seen: set[str] = set()
    ordered: list[str] = []
    for model in models:
        cleaned = model.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _is_fallbackable_error(exc: Exception) -> bool:
    """Return True for rate-limit, quota exhaustion, or transient server unavailability."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 503):
        return True

    status = str(getattr(exc, "status", "") or "").upper()
    if "RESOURCE_EXHAUSTED" in status or "UNAVAILABLE" in status:
        return True

    msg = str(exc).upper()
    return any(
        token in msg for token in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE")
    )


def _is_grounding_rejected_error(exc: Exception) -> bool:
    """Return True if the API rejected the google_search grounding tool."""
    if _is_fallbackable_error(exc):
        return False

    msg = str(exc).lower()
    if any(
        token in msg
        for token in (
            "google_search",
            "grounding",
            "search_retrieval",
            "search tool",
            "tools are not supported",
            "tool is not supported",
        )
    ):
        return True

    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code in (400, 403) and ("tool" in msg or "search" in msg)


def _dedupe_headlines(headlines: list[NewsHeadline], *, limit: int = 8) -> list[NewsHeadline]:
    """Preserve order while removing duplicate news headlines by normalized title."""
    seen: set[str] = set()
    unique: list[NewsHeadline] = []
    for item in headlines:
        key = item.title.strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(item)
            if len(unique) >= limit:
                break
    return unique


def _build_generate_config(
    *,
    system_prompt: str,
    enable_search: bool,
    response_mime_type: str | None = None,
    response_schema: Any = None,
) -> types.GenerateContentConfig:
    """Build GenerateContentConfig without sampling params (safe for gemini-4-hydrogen)."""
    # Intentionally omit temperature / top_p / top_k: gemini-4-hydrogen ignores sampling
    # parameters and runs with its default high thinking configuration.
    kwargs: dict[str, Any] = {"system_instruction": system_prompt}
    if enable_search:
        kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
    if response_mime_type is not None:
        kwargs["response_mime_type"] = response_mime_type
    if response_schema is not None:
        kwargs["response_schema"] = response_schema
    return types.GenerateContentConfig(**kwargs)


class GeminiAnalyst:
    """Async Gemini analyst with model routing, fallback chain, and Search grounding."""

    def __init__(
        self,
        *,
        client: genai.Client | None = None,
        settings: Settings | None = None,
        news_provider: NewsProvider | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client
        self._news_provider: NewsProvider = news_provider or GoogleNewsRSSProvider()

    def _get_client(self) -> genai.Client:
        """Return the configured Gemini client, initializing it lazily on first LLM call."""
        if self._client is None:
            if not self._settings.GEMINI_API_KEY:
                raise ValueError("GEMINI_API_KEY is required to invoke GeminiAnalyst")
            self._client = genai.Client(api_key=self._settings.GEMINI_API_KEY)
        return self._client

    def _daily_model_chain(self) -> list[str]:
        return _dedupe_models(
            [self._settings.GEMINI_DAILY_MODEL, self._settings.GEMINI_FALLBACK_MODEL]
        )

    def _weekly_model_chain(self) -> list[str]:
        return _dedupe_models(
            [
                self._settings.GEMINI_WEEKLY_MODEL,
                self._settings.GEMINI_DAILY_MODEL,
                self._settings.GEMINI_FALLBACK_MODEL,
            ]
        )

    def _intent_model_chain(self) -> list[str]:
        return _dedupe_models(
            [self._settings.GEMINI_INTENT_MODEL, self._settings.GEMINI_FALLBACK_MODEL]
        )

    async def _safe_fetch_symbol_news(
        self,
        symbol: str,
        *,
        limit: int = 5,
        days: int = 3,
    ) -> list[NewsHeadline]:
        try:
            return await self._news_provider.fetch_symbol_news(symbol, limit=limit, days=days)
        except Exception as exc:
            logger.warning("Symbol news fetch failed for %s: %s", symbol, exc)
            return []

    async def _safe_fetch_market_news(
        self,
        *,
        limit: int = 5,
        days: int = 2,
    ) -> list[NewsHeadline]:
        try:
            return await self._news_provider.fetch_market_news(limit=limit, days=days)
        except Exception as exc:
            logger.warning("Market news fetch failed: %s", exc)
            return []

    async def _fetch_brief_news(
        self,
        holdings: list[Holding],
        *,
        quotes: dict[str, Quote] | None = None,
        days: int = 2,
        prioritize_movers: bool = False,
    ) -> list[NewsHeadline]:
        quote_map = quotes or {}

        def _sort_key(holding: Holding) -> float:
            q = quote_map.get(holding.tradingsymbol)
            if prioritize_movers and q is not None:
                return abs(q.day_change_pct)
            price = (
                q.price
                if q is not None
                else float(holding.last_known_price or holding.average_price)
            )
            return float(holding.quantity) * price

        top_symbols = [
            h.tradingsymbol
            for h in sorted(holdings, key=_sort_key, reverse=True)[:3]
        ]
        tasks = [self._safe_fetch_market_news(limit=4, days=days)]
        tasks.extend(
            self._safe_fetch_symbol_news(sym, limit=2, days=days) for sym in top_symbols
        )
        results = await asyncio.gather(*tasks)
        merged = [item for batch in results for item in batch]
        return _dedupe_headlines(merged, limit=8)

    async def _fetch_question_news(
        self,
        question: str,
        holdings: list[Holding],
    ) -> list[NewsHeadline]:
        upper_q = question.upper()
        mentioned = [
            h.tradingsymbol
            for h in holdings
            if h.tradingsymbol.upper() in upper_q
        ][:2]
        tasks = [self._safe_fetch_market_news(limit=4, days=2)]
        tasks.extend(
            self._safe_fetch_symbol_news(sym, limit=3, days=3) for sym in mentioned
        )
        results = await asyncio.gather(*tasks)
        merged = [item for batch in results for item in batch]
        return _dedupe_headlines(merged, limit=8)

    async def _call_with_fallback(
        self,
        *,
        models: list[str],
        system_prompt: str,
        user_prompt: str,
        allow_search: bool,
        on_grounding_rejected: Callable[[], Awaitable[tuple[str, str]]] | None = None,
        response_mime_type: str | None = None,
        response_schema: Any = None,
    ) -> tuple[str, Any]:
        """Call Gemini across `models`, handling grounding rejection and quota fallback."""
        client = self._get_client()
        for idx, model in enumerate(models):
            use_search = allow_search and self._settings.GEMINI_ENABLE_SEARCH_GROUNDING
            config = _build_generate_config(
                system_prompt=system_prompt,
                enable_search=use_search,
                response_mime_type=response_mime_type,
                response_schema=response_schema,
            )
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=user_prompt,
                    config=config,
                )
                return model, response
            except Exception as exc:
                if use_search and _is_grounding_rejected_error(exc):
                    logger.warning(
                        "Google Search grounding rejected for model %s (%s); "
                        "retrying once without google_search tool",
                        model,
                        exc,
                    )
                    retry_sys, retry_usr = (
                        await on_grounding_rejected()
                        if on_grounding_rejected is not None
                        else (system_prompt, user_prompt)
                    )
                    retry_config = _build_generate_config(
                        system_prompt=retry_sys,
                        enable_search=False,
                        response_mime_type=response_mime_type,
                        response_schema=response_schema,
                    )
                    try:
                        response = await client.aio.models.generate_content(
                            model=model,
                            contents=retry_usr,
                            config=retry_config,
                        )
                        return model, response
                    except Exception as retry_exc:
                        exc = retry_exc

                if _is_fallbackable_error(exc) and idx + 1 < len(models):
                    next_model = models[idx + 1]
                    logger.warning(
                        "Gemini model %s failed (%s); falling back to %s",
                        model,
                        exc,
                        next_model,
                    )
                    continue
                raise

        raise RuntimeError("No Gemini models configured in fallback chain")

    async def _generate_grounded(
        self,
        *,
        models: list[str],
        prompt_builder: Callable[[list[NewsHeadline] | None], tuple[str, str]],
        news_fetcher: Callable[[], Awaitable[list[NewsHeadline]]],
    ) -> str:
        """Invoke Gemini using native Google Search grounding or free RSS news fallback."""
        cached_news: list[NewsHeadline] | None = None

        async def _get_news() -> list[NewsHeadline]:
            nonlocal cached_news
            if cached_news is None:
                cached_news = await news_fetcher()
            return cached_news

        if not self._settings.GEMINI_ENABLE_SEARCH_GROUNDING:
            headlines = await _get_news()
            system_prompt, user_prompt = prompt_builder(headlines)
            used_model, response = await self._call_with_fallback(
                models=models,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                allow_search=False,
            )
        else:
            system_prompt, user_prompt = prompt_builder(None)

            async def _rebuild_with_rss() -> tuple[str, str]:
                headlines = await _get_news()
                return prompt_builder(headlines)

            used_model, response = await self._call_with_fallback(
                models=models,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                allow_search=True,
                on_grounding_rejected=_rebuild_with_rss,
            )

        text = (response.text or "").strip()
        if not text:
            raise ValueError(f"Gemini model '{used_model}' returned an empty response")
        return text

    async def generate_anomaly_alert(
        self,
        user: User,
        trigger: AnomalyTrigger,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate a concise WhatsApp intraday anomaly alert with daily model + fallback."""
        return await self._generate_grounded(
            models=self._daily_model_chain(),
            prompt_builder=lambda news: build_anomaly_alert_prompts(
                user=user,
                trigger=trigger,
                market_context=market_context,
                news_headlines=news,
            ),
            news_fetcher=lambda: self._safe_fetch_symbol_news(
                trigger.tradingsymbol, limit=5, days=3
            ),
        )

    async def generate_pre_market_brief(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the 08:45 IST pre-market brief with daily model + fallback."""
        return await self._generate_grounded(
            models=self._daily_model_chain(),
            prompt_builder=lambda news: build_pre_market_prompts(
                user=user,
                holdings=holdings,
                quotes=quotes,
                market_context=market_context,
                news_headlines=news,
            ),
            news_fetcher=lambda: self._fetch_brief_news(
                holdings, quotes=quotes, days=2, prioritize_movers=False
            ),
        )

    async def generate_post_market_wrap(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the 16:00 IST post-market closing wrap with daily model + fallback."""
        return await self._generate_grounded(
            models=self._daily_model_chain(),
            prompt_builder=lambda news: build_post_market_prompts(
                user=user,
                holdings=holdings,
                quotes=quotes,
                market_context=market_context,
                news_headlines=news,
            ),
            news_fetcher=lambda: self._fetch_brief_news(
                holdings, quotes=quotes, days=2, prioritize_movers=True
            ),
        )

    async def generate_weekly_review(
        self,
        user: User,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        market_context: MarketContext | None = None,
    ) -> str:
        """Generate the Sunday 18:00 IST weekly review with weekly model + fallback chain."""
        return await self._generate_grounded(
            models=self._weekly_model_chain(),
            prompt_builder=lambda news: build_weekly_review_prompts(
                user=user,
                holdings=holdings,
                quotes=quotes,
                market_context=market_context,
                news_headlines=news,
            ),
            news_fetcher=lambda: self._fetch_brief_news(
                holdings, quotes=quotes, days=7, prioritize_movers=False
            ),
        )

    async def answer_user_question(
        self,
        user: User,
        question: str,
        holdings: list[Holding],
        quotes: dict[str, Quote] | None = None,
        chat_history: list[ChatMessage] | None = None,
    ) -> str:
        """Answer a 2-way WhatsApp portfolio/market question with daily model + fallback."""
        return await self._generate_grounded(
            models=self._daily_model_chain(),
            prompt_builder=lambda news: build_chat_question_prompts(
                user=user,
                question=question,
                holdings=holdings,
                quotes=quotes,
                chat_history=(chat_history or [])[-6:],
                news_headlines=news,
            ),
            news_fetcher=lambda: self._fetch_question_news(question, holdings),
        )

    async def classify_inbound_message(
        self,
        text: str,
        chat_history: list[ChatMessage] | None = None,
    ) -> InboundIntent:
        """Classify an inbound message, using zero-LLM fast path for sync keywords."""
        if is_sync_command(text):
            return InboundIntent(intent="sync")

        system_prompt, user_prompt = build_intent_classifier_prompts(
            text, chat_history=chat_history
        )
        _, response = await self._call_with_fallback(
            models=self._intent_model_chain(),
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            allow_search=False,
            response_mime_type="application/json",
            response_schema=InboundIntent,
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
        return _resolve_pending_trade_from_history(text, result, chat_history)

    async def _fetch_recent_chat_history(
        self,
        repo: PortfolioRepository,
        user_id: UUID,
        limit: int = 6,
    ) -> list[ChatMessage]:
        """Fetch recent chat history safely, tolerating unconfigured test mocks."""
        raw_history = await asyncio.to_thread(repo.get_recent_chat_history, user_id, limit)
        if isinstance(raw_history, (list, tuple)):
            return list(raw_history)
        return []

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

        chat_history = await self._fetch_recent_chat_history(repo, user.id, limit=6)
        parsed = await self.classify_inbound_message(text, chat_history=chat_history)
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

        if action == "buy" and (parsed.price is None or parsed.price < 0):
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
