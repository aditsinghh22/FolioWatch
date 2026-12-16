"""Unit tests for Gemini AI Analyst prompts, model routing, grounding, and 2-way chat."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from google.genai import errors as genai_errors
from google.genai import types

from app.analyst.gemini_agent import GeminiAnalyst, InboundIntent
from app.analyst.prompts import (
    FALLBACK_NO_NEWS_TEXT,
    build_anomaly_alert_prompts,
    build_chat_question_prompts,
    build_intent_classifier_prompts,
    build_post_market_prompts,
    build_pre_market_prompts,
    build_weekly_review_prompts,
)
from app.config import Settings
from app.db.models import AnomalyTrigger, ChatMessage, Holding, MarketContext, Quote, User
from app.db.repository import PortfolioRepository
from app.market.news_provider import NewsHeadline, NewsProvider


def _make_user(*, preferred_lang: str = "en") -> User:
    return User(
        id=uuid4(),
        display_name="Adit",
        whatsapp_phone="919876543210",
        preferred_lang=preferred_lang,  # type: ignore[arg-type]
    )


def _make_holding(user: User, symbol: str = "TCS", qty: str = "20", avg: str = "3950") -> Holding:
    return Holding(
        user_id=user.id,
        tradingsymbol=symbol,
        exchange="NSE",
        sector="IT",
        quantity=Decimal(qty),
        average_price=Decimal(avg),
    )


def _make_quote(symbol: str = "TCS", price: float = 3800.0, prev_close: float = 3960.0) -> Quote:
    day_pct = ((price - prev_close) / prev_close) * 100.0
    return Quote(
        tradingsymbol=symbol,
        price=price,
        prev_close=prev_close,
        day_change_pct=day_pct,
        volume=2_500_000,
        avg_volume_20d=1_000_000,
        sector="IT",
    )


def _make_trigger(user: User) -> AnomalyTrigger:
    return AnomalyTrigger(
        user_id=user.id,
        tradingsymbol="TCS",
        alert_type="intraday_pct",
        severity_tier=1,
        dedupe_key=f"{user.id}:TCS:2026-12-10:intraday_pct:t1",
        current_price=3800.0,
        prev_close=3960.0,
        day_change_pct=-4.04,
        quantity=20.0,
        average_price=3950.0,
        position_value_inr=76000.0,
        portfolio_weight_pct=45.0,
        day_pnl_inr=-3200.0,
        total_pnl_inr=-3000.0,
        sector="IT",
        sector_change_pct=-1.8,
        nifty50_pct=-0.45,
    )


def _make_market_context() -> MarketContext:
    return MarketContext(
        nifty50_pct=-0.45,
        india_vix=14.2,
        sector_changes={"IT": -1.8, "BANK": 0.3},
    )


def _make_mock_client(response_text: str, parsed: object | None = None) -> MagicMock:
    client = MagicMock()
    client.aio = MagicMock()
    client.aio.models = MagicMock()
    client.aio.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(text=response_text, parsed=parsed)
    )
    return client


def _test_settings(*, enable_search_grounding: bool = True) -> Settings:
    return Settings(
        BASE_URL="https://foliowatch.example.com",
        GEMINI_API_KEY="dummy-test-key",
        GEMINI_WEEKLY_MODEL="gemini-4-hydrogen",
        GEMINI_DAILY_MODEL="gemini-3.8-flash",
        GEMINI_FALLBACK_MODEL="gemini-3.5-flash-lite",
        GEMINI_INTENT_MODEL="gemini-3.5-flash-lite",
        GEMINI_ENABLE_SEARCH_GROUNDING=enable_search_grounding,
    )


def _make_mock_news_provider() -> MagicMock:
    provider = MagicMock(spec=NewsProvider)
    provider.fetch_symbol_news = AsyncMock(
        return_value=[
            NewsHeadline(
                title="TCS signs European banking IT contract",
                source="Economic Times",
                published_at="Thu, 10 Dec 2026 06:00:00 GMT",
            )
        ]
    )
    provider.fetch_market_news = AsyncMock(
        return_value=[
            NewsHeadline(
                title="Nifty 50 trades steady ahead of RBI commentary",
                source="Mint",
                published_at="Thu, 10 Dec 2026 05:30:00 GMT",
            )
        ]
    )
    return provider


def _assert_google_search_enabled(config: types.GenerateContentConfig) -> None:
    assert config.tools is not None
    assert len(config.tools) == 1
    assert config.tools[0].google_search is not None


class _LocalTableQuery:
    """Minimal in-memory PostgREST mock supporting holdings and chat_messages."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]], table_name: str) -> None:
        self._tables = tables
        self._table_name = table_name
        self._op = "select"
        self._payload: Any = None
        self._on_conflict: str | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order_col: str | None = None
        self._order_desc = False
        self._limit: int | None = None

    def select(self, _columns: str = "*") -> _LocalTableQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict[str, Any]) -> _LocalTableQuery:
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(self, payload: dict[str, Any], on_conflict: str | None = None) -> _LocalTableQuery:
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def eq(self, col: str, val: Any) -> _LocalTableQuery:
        self._filters.append(("eq", col, val))
        return self

    def gt(self, col: str, val: Any) -> _LocalTableQuery:
        self._filters.append(("gt", col, val))
        return self

    def order(self, col: str, desc: bool = False) -> _LocalTableQuery:
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, count: int) -> _LocalTableQuery:
        self._limit = count
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for op, col, val in self._filters:
            cell = row.get(col)
            if op == "eq" and cell != val:
                return False
            if op == "gt":
                if cell is None:
                    return False
                if float(cell) <= float(val):
                    return False
        return True

    def execute(self) -> SimpleNamespace:
        rows = self._tables.setdefault(self._table_name, [])
        if self._op == "select":
            matched = [dict(r) for r in rows if self._matches(r)]
            if self._order_col is not None:
                matched.sort(key=lambda r: r.get(self._order_col) or "", reverse=self._order_desc)
            if self._limit is not None:
                matched = matched[: self._limit]
            return SimpleNamespace(data=matched)

        if self._op == "insert":
            item = dict(self._payload)
            item.setdefault("id", str(uuid4()))
            if self._table_name == "chat_messages" and "created_at" not in item:
                ts = datetime(2026, 12, 16, 9, 0, tzinfo=UTC) + timedelta(seconds=len(rows))
                item["created_at"] = ts.isoformat()
            rows.append(item)
            return SimpleNamespace(data=[dict(item)])

        if self._op == "upsert":
            item = dict(self._payload)
            item.setdefault("id", str(uuid4()))
            keys = [k.strip() for k in (self._on_conflict or "").split(",") if k.strip()]
            idx = next(
                (
                    i
                    for i, existing in enumerate(rows)
                    if all(existing.get(k) == item.get(k) for k in keys)
                ),
                None,
            )
            if idx is not None:
                rows[idx] = {**rows[idx], **item}
                return SimpleNamespace(data=[dict(rows[idx])])
            rows.append(item)
            return SimpleNamespace(data=[dict(item)])

        raise AssertionError(f"Unsupported op: {self._op}")


class _LocalSupabaseClient:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {"holdings": [], "chat_messages": []}

    def table(self, name: str) -> _LocalTableQuery:
        return _LocalTableQuery(self.tables, name)


class TestPromptSelectionAndGuardrails:
    def test_english_and_hinglish_prompt_selection(self) -> None:
        en_user = _make_user(preferred_lang="en")
        hi_user = _make_user(preferred_lang="hinglish")
        trigger = _make_trigger(en_user)
        market_ctx = _make_market_context()

        en_sys, en_usr = build_anomaly_alert_prompts(en_user, trigger, market_ctx)
        hi_sys, hi_usr = build_anomaly_alert_prompts(hi_user, trigger, market_ctx)

        assert "crisp, clear English" in en_sys
        assert "WhatsApp Hinglish" in hi_sys
        assert "TCS" in en_usr and "TCS" in hi_usr
        assert "120 words" in en_sys
        assert FALLBACK_NO_NEWS_TEXT in en_sys
        assert "NEVER recommend buying, selling, holding" in en_sys

    def test_brief_and_review_prompts_enforce_guardrails(self) -> None:
        user = _make_user(preferred_lang="hinglish")
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        ctx = _make_market_context()

        pre_sys, pre_usr = build_pre_market_prompts(user, holdings, quotes, ctx)
        post_sys, post_usr = build_post_market_prompts(user, holdings, quotes, ctx)
        weekly_sys, weekly_usr = build_weekly_review_prompts(user, holdings, quotes, ctx)

        for sys_prompt in (pre_sys, post_sys, weekly_sys):
            assert "WhatsApp Hinglish" in sys_prompt
            assert "NEVER recommend buying, selling, holding" in sys_prompt
            assert FALLBACK_NO_NEWS_TEXT in sys_prompt

        assert "220 words" in pre_sys
        assert "220 words" in post_sys
        assert "Nifty 50" in pre_usr
        assert "TCS" in post_usr
        assert "Sector Allocation" in weekly_usr

    def test_chat_prompt_slices_last_six_messages(self) -> None:
        user = _make_user(preferred_lang="en")
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        history = [
            ChatMessage(user_id=user.id, direction="inbound", body=f"msg-{i}")
            for i in range(10)
        ]

        _, usr_prompt = build_chat_question_prompts(
            user, "Why is TCS down?", holdings, quotes, history
        )
        assert "msg-3" not in usr_prompt
        for i in range(4, 10):
            assert f"msg-{i}" in usr_prompt

    def test_chat_question_prompt_includes_read_only_anti_hallucination_guardrail(self) -> None:
        user = _make_user(preferred_lang="en")
        holdings = [_make_holding(user)]
        sys_prompt, _ = build_chat_question_prompts(
            user, "Did my TCS update?", holdings, {"TCS": _make_quote()}
        )

        assert "NO database write access" in sys_prompt
        assert (
            "NEVER claim, confirm, or imply that a holding or trade was added, updated"
            in sys_prompt
        )
        assert "Bought 2 TCS at 3950" in sys_prompt

    def test_intent_classifier_prompt_includes_recent_history_and_flexible_phrasing(self) -> None:
        user = _make_user()
        history = [
            ChatMessage(user_id=user.id, direction="inbound", body=f"turn-{i}")
            for i in range(8)
        ]
        sys_prompt, usr_prompt = build_intent_classifier_prompts("3950", chat_history=history)

        assert "bought 2 more TCS at 3950" in sys_prompt
        assert "bought 2 INFY more at 1125" in sys_prompt
        assert "at current rate" in sys_prompt
        assert "turn-1" not in usr_prompt
        for i in range(2, 8):
            assert f"turn-{i}" in usr_prompt
        assert "Current Message: 3950" in usr_prompt


class TestModelRoutingAndGrounding:
    @pytest.mark.asyncio
    async def test_daily_routing_to_3_8_flash_with_google_search_grounding(self) -> None:
        user = _make_user()
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        ctx = _make_market_context()
        trigger = _make_trigger(user)
        client = _make_mock_client("*TCS Alert* • Down 4.04% today.")
        news_provider = _make_mock_news_provider()
        analyst = GeminiAnalyst(
            client=client,
            settings=_test_settings(enable_search_grounding=True),
            news_provider=news_provider,
        )

        out_alert = await analyst.generate_anomaly_alert(user, trigger, ctx)
        out_pre = await analyst.generate_pre_market_brief(user, holdings, quotes, ctx)
        out_post = await analyst.generate_post_market_wrap(user, holdings, quotes, ctx)
        out_qa = await analyst.answer_user_question(user, "How is TCS?", holdings, quotes, [])

        assert out_alert == "*TCS Alert* • Down 4.04% today."
        assert out_pre and out_post and out_qa
        assert client.aio.models.generate_content.await_count == 4
        news_provider.fetch_symbol_news.assert_not_called()
        news_provider.fetch_market_news.assert_not_called()

        for call in client.aio.models.generate_content.await_args_list:
            assert call.kwargs["model"] == "gemini-3.8-flash"
            _assert_google_search_enabled(call.kwargs["config"])

    @pytest.mark.asyncio
    async def test_weekly_review_routes_to_4_hydrogen_without_sampling_params(self) -> None:
        user = _make_user()
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        ctx = _make_market_context()
        client = _make_mock_client("*Weekly Review* • IT sector moved -1.8%.")
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        review = await analyst.generate_weekly_review(user, holdings, quotes, ctx)

        assert "Weekly Review" in review
        call = client.aio.models.generate_content.await_args
        assert call.kwargs["model"] == "gemini-4-hydrogen"
        cfg = call.kwargs["config"]
        _assert_google_search_enabled(cfg)
        assert cfg.temperature is None
        assert cfg.top_p is None
        assert cfg.top_k is None

    @pytest.mark.asyncio
    async def test_daily_fallback_to_3_5_flash_lite_on_429_resource_exhausted(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user()
        trigger = _make_trigger(user)
        ctx = _make_market_context()

        quota_exc = genai_errors.ClientError(
            429,
            {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
        )
        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                quota_exc,
                SimpleNamespace(text="*TCS Alert* • Fallback response.", parsed=None),
            ]
        )
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        with caplog.at_level(logging.WARNING):
            result = await analyst.generate_anomaly_alert(user, trigger, ctx)

        assert result == "*TCS Alert* • Fallback response."
        calls = client.aio.models.generate_content.await_args_list
        assert [c.kwargs["model"] for c in calls] == [
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
        ]
        assert "gemini-3.5-flash-lite" in caplog.text

    @pytest.mark.asyncio
    async def test_weekly_fallback_chain_4_hydrogen_to_3_8_flash_to_3_5_flash_lite(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user()
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        ctx = _make_market_context()

        err_429 = genai_errors.ClientError(
            429,
            {"error": {"code": 429, "message": "Rate limited", "status": "RESOURCE_EXHAUSTED"}},
        )
        err_503 = genai_errors.ServerError(
            503,
            {"error": {"code": 503, "message": "Model overloaded", "status": "UNAVAILABLE"}},
        )
        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                err_429,
                err_503,
                SimpleNamespace(text="*Weekly Review* • Served by lite.", parsed=None),
            ]
        )
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        with caplog.at_level(logging.WARNING):
            review = await analyst.generate_weekly_review(user, holdings, quotes, ctx)

        assert review == "*Weekly Review* • Served by lite."
        calls = client.aio.models.generate_content.await_args_list
        assert [c.kwargs["model"] for c in calls] == [
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
        ]
        assert "gemini-3.8-flash" in caplog.text
        assert "gemini-3.5-flash-lite" in caplog.text

    @pytest.mark.asyncio
    async def test_grounding_rejected_retries_same_model_without_google_search(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user()
        trigger = _make_trigger(user)
        ctx = _make_market_context()

        grounding_err = genai_errors.ClientError(
            400,
            {
                "error": {
                    "code": 400,
                    "message": "google_search tool is not supported on Free Tier",
                    "status": "INVALID_ARGUMENT",
                }
            },
        )
        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                grounding_err,
                SimpleNamespace(text="*TCS Alert* • Retried without search.", parsed=None),
            ]
        )
        news_provider = _make_mock_news_provider()
        analyst = GeminiAnalyst(
            client=client,
            settings=_test_settings(enable_search_grounding=True),
            news_provider=news_provider,
        )

        with caplog.at_level(logging.WARNING):
            result = await analyst.generate_anomaly_alert(user, trigger, ctx)

        assert result == "*TCS Alert* • Retried without search."
        calls = client.aio.models.generate_content.await_args_list
        assert [c.kwargs["model"] for c in calls] == [
            "gemini-3.8-flash",
            "gemini-3.8-flash",
        ]
        _assert_google_search_enabled(calls[0].kwargs["config"])
        assert "Recent Public Headlines (India):" not in calls[0].kwargs["contents"]
        assert calls[1].kwargs["config"].tools is None
        assert "Recent Public Headlines (India):" in calls[1].kwargs["contents"]
        assert "TCS signs European banking IT contract" in calls[1].kwargs["contents"]
        news_provider.fetch_symbol_news.assert_awaited_once_with("TCS", limit=5, days=3)
        assert "retrying once without google_search" in caplog.text

    @pytest.mark.asyncio
    async def test_search_grounding_toggle_false_injects_rss_and_skips_search_tool(self) -> None:
        assert Settings().GEMINI_ENABLE_SEARCH_GROUNDING is False

        user = _make_user()
        holdings = [_make_holding(user)]
        quotes = {"TCS": _make_quote()}
        ctx = _make_market_context()
        client = _make_mock_client("*Pre-Market Brief* • Flat cues.")
        news_provider = _make_mock_news_provider()
        analyst = GeminiAnalyst(
            client=client,
            settings=_test_settings(enable_search_grounding=False),
            news_provider=news_provider,
        )

        brief = await analyst.generate_pre_market_brief(user, holdings, quotes, ctx)

        assert "Pre-Market Brief" in brief
        call = client.aio.models.generate_content.await_args
        assert call.kwargs["model"] == "gemini-3.8-flash"
        assert call.kwargs["config"].tools is None
        assert "Recent Public Headlines (India):" in call.kwargs["contents"]
        assert "Nifty 50 trades steady ahead of RBI commentary" in call.kwargs["contents"]
        assert "TCS signs European banking IT contract" in call.kwargs["contents"]
        news_provider.fetch_market_news.assert_awaited_once()
        news_provider.fetch_symbol_news.assert_awaited_once()


class TestInboundChatAndIntentParsing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw_text", ["sync", "  SYNC  ", "/sync", "Refresh"])
    async def test_sync_fast_path_skips_llm(self, raw_text: str) -> None:
        user = _make_user(preferred_lang="en")
        repo = MagicMock()
        repo.create_oauth_state.return_value = "tok-abc123"
        news_provider = _make_mock_news_provider()
        # No GEMINI_API_KEY and no client injected: proves zero LLM or RSS calls happen.
        analyst = GeminiAnalyst(
            settings=Settings(BASE_URL="https://foliowatch.example.com"),
            news_provider=news_provider,
        )

        classified = await analyst.classify_inbound_message(raw_text)
        result = await analyst.handle_inbound_message(user, raw_text, repo)

        assert classified == InboundIntent(intent="sync")
        assert result.intent == "sync"
        assert "https://foliowatch.example.com/sync/start/tok-abc123" in result.reply_text
        repo.create_oauth_state.assert_called_once_with(user.id)
        news_provider.fetch_symbol_news.assert_not_called()
        news_provider.fetch_market_news.assert_not_called()

    @pytest.mark.asyncio
    async def test_bought_20_tcs_at_3950_structured_json_parsing_and_trade_apply(self) -> None:
        user = _make_user(preferred_lang="en")
        json_payload = (
            '{"intent": "portfolio_update", "action": "buy", '
            '"tradingsymbol": "tcs", "quantity": 20, "price": 3950}'
        )
        client = _make_mock_client(json_payload)
        news_provider = _make_mock_news_provider()
        analyst = GeminiAnalyst(
            client=client,
            settings=_test_settings(),
            news_provider=news_provider,
        )

        parsed = await analyst.classify_inbound_message("Bought 20 TCS at 3950")
        news_provider.fetch_symbol_news.assert_not_called()
        news_provider.fetch_market_news.assert_not_called()
        assert parsed == InboundIntent(
            intent="portfolio_update",
            action="buy",
            tradingsymbol="TCS",
            quantity=20.0,
            price=3950.0,
        )

        call = client.aio.models.generate_content.await_args
        assert call.kwargs["model"] == "gemini-3.5-flash-lite"
        cfg = call.kwargs["config"]
        assert cfg.response_mime_type == "application/json"
        assert cfg.response_schema is InboundIntent
        assert cfg.tools is None

        repo = MagicMock()
        repo.apply_manual_trade.return_value = _make_holding(user, "TCS", "20", "3950.0000")

        chat_result = await analyst.handle_inbound_message(user, "Bought 20 TCS at 3950", repo)
        repo.apply_manual_trade.assert_called_once_with(
            user.id,
            "TCS",
            "buy",
            Decimal("20"),
            Decimal("3950.0"),
        )
        assert chat_result.intent == "portfolio_update"
        assert "TCS" in chat_result.reply_text
        assert "20 shares" in chat_result.reply_text

    @pytest.mark.asyncio
    async def test_buy_without_price_prompts_for_buy_price(self) -> None:
        user = _make_user(preferred_lang="hinglish")
        json_payload = (
            '{"intent": "portfolio_update", "action": "buy", '
            '"tradingsymbol": "INFY", "quantity": 10, "price": null}'
        )
        client = _make_mock_client(json_payload)
        analyst = GeminiAnalyst(client=client, settings=_test_settings())
        repo = MagicMock()

        chat_result = await analyst.handle_inbound_message(user, "Bought 10 INFY", repo)

        repo.apply_manual_trade.assert_not_called()
        assert chat_result.intent == "portfolio_update"
        assert "INFY" in chat_result.reply_text
        assert "price" in chat_result.reply_text.lower()

    @pytest.mark.asyncio
    async def test_question_intent_passes_holdings_quotes_and_history(self) -> None:
        user = _make_user(preferred_lang="en")
        holdings = [_make_holding(user, "TCS")]
        history = [
            ChatMessage(user_id=user.id, direction="inbound", body=f"prev-{i}")
            for i in range(6)
        ]

        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    text='{"intent": "question", "action": null, '
                    '"tradingsymbol": null, "quantity": null, "price": null}',
                    parsed=None,
                ),
                SimpleNamespace(
                    text="• *TCS* is down 4.04% amid IT sector weakness.",
                    parsed=None,
                ),
            ]
        )

        repo = MagicMock()
        repo.get_user_holdings.return_value = holdings
        repo.get_recent_chat_history.return_value = history

        market_provider = MagicMock()
        market_provider.fetch_quotes = AsyncMock(return_value={"TCS": _make_quote("TCS")})

        analyst = GeminiAnalyst(client=client, settings=_test_settings())
        result = await analyst.handle_inbound_message(
            user,
            "Why did TCS fall today?",
            repo,
            market_provider=market_provider,
        )

        assert result.intent == "question"
        assert "TCS" in result.reply_text
        repo.get_user_holdings.assert_called_once_with(user.id)
        repo.get_recent_chat_history.assert_called_once_with(user.id, 6)
        market_provider.fetch_quotes.assert_awaited_once_with(["TCS"])

        qa_call = client.aio.models.generate_content.await_args_list[1]
        assert qa_call.kwargs["model"] == "gemini-3.8-flash"
        _assert_google_search_enabled(qa_call.kwargs["config"])
        assert "prev-5" in qa_call.kwargs["contents"]
        assert "ltp=₹3,800.00" in qa_call.kwargs["contents"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("phrase", "symbol", "qty", "price", "ret_qty", "ret_avg"),
        [
            ("bought 2 more TCS at 3950", "TCS", 2.0, 3950.0, "12", "3825.0000"),
            ("bought 2 INFY more at 1125", "INFY", 2.0, 1125.0, "2", "1125.0000"),
        ],
    )
    async def test_flexible_trade_phrasings_parse_and_confirm_from_repository(
        self,
        phrase: str,
        symbol: str,
        qty: float,
        price: float,
        ret_qty: str,
        ret_avg: str,
    ) -> None:
        user = _make_user(preferred_lang="en")
        json_payload = (
            f'{{"intent": "portfolio_update", "action": "buy", '
            f'"tradingsymbol": "{symbol}", "quantity": {qty}, "price": {price}}}'
        )
        client = _make_mock_client(json_payload)
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        repo = MagicMock()
        repo.get_recent_chat_history.return_value = []
        repo.apply_manual_trade.return_value = _make_holding(user, symbol, ret_qty, ret_avg)

        result = await analyst.handle_inbound_message(user, phrase, repo)

        repo.apply_manual_trade.assert_called_once_with(
            user.id,
            symbol,
            "buy",
            Decimal(str(qty)),
            Decimal(str(price)),
        )
        assert result.intent == "portfolio_update"
        expected_reply = (
            f"Updated *{symbol}*: {ret_qty} shares @ ₹{float(ret_avg):,.2f} avg."
        )
        assert result.reply_text == expected_reply

    @pytest.mark.asyncio
    async def test_two_turn_trade_flow_passes_history_and_updates_tcs_10_to_12(self) -> None:
        user = _make_user(preferred_lang="en")
        db_client = _LocalSupabaseClient()
        db_client.tables["holdings"].append(
            {
                "id": str(uuid4()),
                "user_id": str(user.id),
                "tradingsymbol": "TCS",
                "exchange": "NSE",
                "isin": None,
                "sector": "IT",
                "quantity": "10.0000",
                "average_price": "3800.0000",
                "last_known_price": "3800.0000",
                "source": "zerodha",
            }
        )
        repo = PortfolioRepository(client=db_client)

        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    text=(
                        '{"intent": "portfolio_update", "action": "buy", '
                        '"tradingsymbol": "TCS", "quantity": 2, "price": null}'
                    ),
                    parsed=None,
                ),
                SimpleNamespace(
                    text=(
                        '{"intent": "portfolio_update", "action": "buy", '
                        '"tradingsymbol": "TCS", "quantity": 2, "price": 3950}'
                    ),
                    parsed=None,
                ),
            ]
        )
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        # Turn 1: user omits numeric price ("at current rate") -> bot asks for price, no DB write.
        turn1 = await analyst.handle_inbound_message(
            user, "Bought 2 more TCS at current rate", repo
        )
        assert turn1.intent == "portfolio_update"
        assert "What was your buy price per share" in turn1.reply_text
        holdings_after_t1 = repo.get_user_holdings(user.id)
        assert len(holdings_after_t1) == 1
        assert holdings_after_t1[0].quantity == Decimal("10.0000")

        # Persist Turn 1 messages just as the webhook handler does.
        repo.insert_chat_message(
            ChatMessage(
                user_id=user.id,
                direction="inbound",
                body="Bought 2 more TCS at current rate",
                intent=turn1.intent,
            )
        )
        repo.insert_chat_message(
            ChatMessage(
                user_id=user.id,
                direction="outbound",
                body=turn1.reply_text,
                intent=turn1.intent,
            )
        )

        # Turn 2: user replies only with the price -> recent chat history is passed to extractor.
        turn2 = await analyst.handle_inbound_message(user, "3950", repo)
        assert turn2.intent == "portfolio_update"
        assert turn2.reply_text == "Updated *TCS*: 12 shares @ ₹3,825.00 avg."

        turn2_call = client.aio.models.generate_content.await_args_list[1]
        assert "Bought 2 more TCS at current rate" in turn2_call.kwargs["contents"]
        assert "What was your buy price per share" in turn2_call.kwargs["contents"]
        assert "Current Message: 3950" in turn2_call.kwargs["contents"]

        holdings_after_t2 = repo.get_user_holdings(user.id)
        assert len(holdings_after_t2) == 1
        assert holdings_after_t2[0].quantity == Decimal("12.0000")
        assert holdings_after_t2[0].average_price == Decimal("3825.0000")

    @pytest.mark.asyncio
    async def test_two_turn_trade_flow_rescues_bare_price_when_classifier_returns_question(
        self,
    ) -> None:
        user = _make_user(preferred_lang="en")
        db_client = _LocalSupabaseClient()
        db_client.tables["holdings"].append(
            {
                "id": str(uuid4()),
                "user_id": str(user.id),
                "tradingsymbol": "TCS",
                "exchange": "NSE",
                "isin": None,
                "sector": "IT",
                "quantity": "10.0000",
                "average_price": "3800.0000",
                "last_known_price": "3800.0000",
                "source": "zerodha",
            }
        )
        repo = PortfolioRepository(client=db_client)
        repo.insert_chat_message(
            ChatMessage(
                user_id=user.id,
                direction="inbound",
                body="Bought 2 more TCS at current rate",
                intent="portfolio_update",
            )
        )
        repo.insert_chat_message(
            ChatMessage(
                user_id=user.id,
                direction="outbound",
                body="Got it — buying 2 *TCS*. What was your buy price per share (in ₹)?",
                intent="portfolio_update",
            )
        )

        # Simulate the intent model failing to use history and returning "question" on "3950".
        client = _make_mock_client(
            '{"intent": "question", "action": null, "tradingsymbol": null, '
            '"quantity": null, "price": null}'
        )
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        turn2 = await analyst.handle_inbound_message(user, "3950", repo)

        assert turn2.intent == "portfolio_update"
        assert turn2.reply_text == "Updated *TCS*: 12 shares @ ₹3,825.00 avg."
        assert client.aio.models.generate_content.await_count == 1  # Never fell through to Q&A.
        holdings = repo.get_user_holdings(user.id)
        assert holdings[0].quantity == Decimal("12.0000")
        assert holdings[0].average_price == Decimal("3825.0000")

    @pytest.mark.asyncio
    async def test_portfolio_qa_never_writes_to_repository_and_enforces_guardrail(self) -> None:
        user = _make_user(preferred_lang="en")
        db_client = _LocalSupabaseClient()
        db_client.tables["holdings"].append(
            {
                "id": str(uuid4()),
                "user_id": str(user.id),
                "tradingsymbol": "TCS",
                "exchange": "NSE",
                "isin": None,
                "sector": "IT",
                "quantity": "10.0000",
                "average_price": "3800.0000",
                "last_known_price": "3800.0000",
                "source": "zerodha",
            }
        )
        repo = PortfolioRepository(client=db_client)

        client = MagicMock()
        client.aio = MagicMock()
        client.aio.models = MagicMock()
        client.aio.models.generate_content = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    text=(
                        '{"intent": "question", "action": null, '
                        '"tradingsymbol": null, "quantity": null, "price": null}'
                    ),
                    parsed=None,
                ),
                SimpleNamespace(
                    text=(
                        "I couldn't record a trade here — please restate it clearly "
                        '(e.g., "Bought 2 TCS at 3950").'
                    ),
                    parsed=None,
                ),
            ]
        )
        analyst = GeminiAnalyst(client=client, settings=_test_settings())

        with patch.object(repo, "apply_manual_trade", wraps=repo.apply_manual_trade) as spy_trade:
            result = await analyst.handle_inbound_message(
                user, "Did my 2 TCS shares at 3950 get added?", repo
            )

        spy_trade.assert_not_called()
        assert result.intent == "question"
        holdings = repo.get_user_holdings(user.id)
        assert len(holdings) == 1
        assert holdings[0].quantity == Decimal("10.0000")
        assert holdings[0].average_price == Decimal("3800.0000")

        qa_call = client.aio.models.generate_content.await_args_list[1]
        sys_instruction = qa_call.kwargs["config"].system_instruction
        assert "NO database write access" in sys_instruction
        assert (
            "NEVER claim, confirm, or imply that a holding or trade was added, updated"
            in sys_instruction
        )
