"""Unit and route tests for TelegramChannel, factory selection, webhook, and polling."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analyst.gemini_agent import InboundChatResult
from app.channels import SendResult, TelegramChannel, WhatsAppChannel, create_notification_channel
from app.channels.telegram import (
    chunk_telegram_message,
    extract_inbound_telegram_message,
    format_telegram_html,
    verify_telegram_secret,
)
from app.config import Settings
from app.db.models import ChatMessage, User
from app.db.repository import PortfolioRepository
from app.main import create_app
from app.routes import webhooks as webhook_routes


def _make_user(
    *,
    phone: str = "919876543210",
    telegram_chat_id: str | None = "123456789",
    active: bool = True,
) -> User:
    return User(
        id=uuid4(),
        display_name="Adit",
        whatsapp_phone=phone,
        telegram_chat_id=telegram_chat_id,
        preferred_lang="en",
        active=active,
    )


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "DRY_RUN": False,
        "BASE_URL": "https://foliowatch.example.com",
        "NOTIFICATION_CHANNEL": "telegram",
        "TELEGRAM_BOT_TOKEN": "12345:test-bot-token",
        "TELEGRAM_WEBHOOK_SECRET": "test-tg-webhook-secret",
        "TELEGRAM_POLLING_ENABLED": False,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _build_telegram_update(
    *,
    update_id: int = 1001,
    chat_id: int | str = 123456789,
    text: str | None = "Why did TCS fall today?",
    is_bot: bool = False,
    message_id: int = 55,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": 123456789, "is_bot": is_bot, "first_name": "Adit"},
        "chat": {"id": chat_id, "type": "private"},
        "date": 1733800000,
    }
    if text is not None:
        msg["text"] = text
    return {"update_id": update_id, "message": msg}


class _FakeRepo:
    def __init__(self, users: list[User] | None = None) -> None:
        self.users_by_tg: dict[str, User] = {
            u.telegram_chat_id: u for u in (users or []) if u.telegram_chat_id
        }
        self.chat_messages: list[ChatMessage] = []
        self.chat_exists_calls: list[str] = []
        self.tg_lookup_calls: list[str] = []

    def chat_message_exists(self, wa_message_id: str) -> bool:
        self.chat_exists_calls.append(wa_message_id)
        return any(m.wa_message_id == wa_message_id for m in self.chat_messages)

    def get_user_by_telegram_chat_id(self, chat_id: str) -> User | None:
        self.tg_lookup_calls.append(chat_id)
        return self.users_by_tg.get(str(chat_id).strip())

    def insert_chat_message(self, msg: ChatMessage) -> ChatMessage:
        saved = msg.model_copy(update={"id": msg.id or uuid4()})
        self.chat_messages.append(saved)
        return saved


class _FakeAnalyst:
    def __init__(
        self,
        reply_text: str = "*TCS* fell 3.2% due to sector weakness.",
        intent: str = "question",
    ) -> None:
        self.reply_text = reply_text
        self.intent = intent
        self.calls: list[dict[str, Any]] = []

    async def handle_inbound_message(
        self,
        user: User,
        text: str,
        repo: Any,
        market_provider: Any = None,
        *,
        base_url: str | None = None,
    ) -> InboundChatResult:
        self.calls.append({"user_id": user.id, "text": text, "base_url": base_url})
        return InboundChatResult(reply_text=self.reply_text, intent=self.intent)


class _SpyChannel:
    def __init__(self, status: str = "sent", provider_id: str = "901") -> None:
        self.status = status
        self.provider_id = provider_id
        self.sent: list[dict[str, Any]] = []

    async def send_message(
        self,
        user: User,
        text: str,
        *,
        is_proactive: bool = False,
        header_title: str | None = None,
    ) -> SendResult:
        self.sent.append(
            {
                "user": user,
                "text": text,
                "is_proactive": is_proactive,
                "header_title": header_title,
            }
        )
        return SendResult(
            status=self.status,  # type: ignore[arg-type]
            provider_message_id=self.provider_id,
        )


def _create_test_app(
    *,
    settings: Settings,
    repo: _FakeRepo,
    analyst: _FakeAnalyst,
    channel: Any,
) -> FastAPI:
    app = FastAPI()
    app.include_router(webhook_routes.router)
    app.dependency_overrides[webhook_routes.get_settings_dep] = lambda: settings
    app.state.repo = repo
    app.state.analyst = analyst
    app.state.channel = channel
    app.state.market_provider = None
    return app


# ─────────────── TELEGRAM CHANNEL DELIVERY TESTS ───────────────


async def test_telegram_dry_run_logs_locally_with_zero_http_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _make_settings(DRY_RUN=True)
    user = _make_user(phone="919876543210", telegram_chat_id="123456789")
    channel = TelegramChannel(settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        with caplog.at_level(logging.INFO):
            result = await channel.send_message(
                user,
                "*TCS* dropped 3.5% today (-₹4,200).",
                is_proactive=True,
                header_title="FolioWatch Alert",
            )

    assert len(mock.calls) == 0
    assert result == SendResult(status="dry_run", provider_message_id="dry-run")
    assert "proactive/telegram" in caplog.text
    assert "*FolioWatch Alert*" in caplog.text
    assert "*TCS* dropped 3.5% today (-₹4,200)." in caplog.text


async def test_telegram_html_bold_formatting_escaping_and_400_plain_text_fallback() -> None:
    assert format_telegram_html("*FolioWatch* & <TCS> > 3%") == (
        "<b>FolioWatch</b> &amp; &lt;TCS&gt; &gt; 3%"
    )
    # Arithmetic asterisks with spaces must not be turned into <b> tags
    assert format_telegram_html("2 * 3 = 6 and *bold*") == "2 * 3 = 6 and <b>bold</b>"

    settings = _make_settings(DRY_RUN=False)
    user = _make_user(telegram_chat_id="99887766")
    url = "https://api.telegram.org/bot12345:test-bot-token/sendMessage"

    # 1) Happy path sends HTML with <b>...</b> and escaped entities
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(url).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})
        )
        channel = TelegramChannel(settings=settings)
        res = await channel.send_message(
            user,
            "Move is *up* & > 3% <today>",
            is_proactive=True,
            header_title="FolioWatch Alert",
        )

    assert res == SendResult(status="sent", provider_message_id="777")
    payload = json.loads(route.calls[0].request.content)
    assert payload["chat_id"] == "99887766"
    assert payload["parse_mode"] == "HTML"
    assert payload["text"] == (
        "<b>FolioWatch Alert</b>\n\nMove is <b>up</b> &amp; &gt; 3% &lt;today&gt;"
    )

    # 2) HTTP 400 on entity parsing -> retries once as plain text without parse_mode
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(url).mock(
            side_effect=[
                httpx.Response(
                    400,
                    json={"ok": False, "description": "Bad Request: can't parse entities"},
                ),
                httpx.Response(200, json={"ok": True, "result": {"message_id": 778}}),
            ]
        )
        channel = TelegramChannel(settings=settings)
        fallback_res = await channel.send_message(user, "*TCS* update", is_proactive=False)

    assert fallback_res == SendResult(status="sent", provider_message_id="778")
    assert len(route.calls) == 2
    first_payload = json.loads(route.calls[0].request.content)
    second_payload = json.loads(route.calls[1].request.content)
    assert first_payload["parse_mode"] == "HTML"
    assert "parse_mode" not in second_payload
    assert second_payload["text"] == "*TCS* update"


async def test_telegram_missing_chat_id_returns_failed(caplog: pytest.LogCaptureFixture) -> None:
    settings = _make_settings(DRY_RUN=False)
    user = _make_user(telegram_chat_id=None)
    channel = TelegramChannel(settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        with caplog.at_level(logging.WARNING):
            res = await channel.send_message(user, "Hello")

    assert len(mock.calls) == 0
    assert res.status == "failed"
    assert res.error_detail == "missing_telegram_chat_id"
    assert "missing telegram_chat_id" in caplog.text.lower()


async def test_telegram_http_error_and_chunking() -> None:
    settings = _make_settings(DRY_RUN=False)
    user = _make_user(telegram_chat_id="123456789")
    url = "https://api.telegram.org/bot12345:test-bot-token/sendMessage"

    # HTTP 500 -> failed
    with respx.mock(assert_all_called=True) as mock:
        mock.post(url).mock(return_value=httpx.Response(500, json={"ok": False}))
        channel = TelegramChannel(settings=settings)
        res = await channel.send_message(user, "Hello")

    assert res.status == "failed"
    assert res.provider_message_id is None
    assert res.error_detail is not None

    # Long message > 4,096 chars chunks cleanly across multiple sendMessage requests
    long_text = ("*Item*\nLine with details & figures <100>.\n\n") * 200
    chunks = chunk_telegram_message(long_text)
    assert len(chunks) > 1
    assert all(len(format_telegram_html(c)) <= 4096 for c in chunks)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(url).mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 888}})
        )
        channel = TelegramChannel(settings=settings)
        chunked_res = await channel.send_message(user, long_text)

    assert chunked_res == SendResult(status="sent", provider_message_id="888")
    assert len(route.calls) == len(chunks)


# ─────────────── WEBHOOK & POLLING TESTS ───────────────


def test_telegram_webhook_invalid_or_missing_secret_returns_403_before_db_or_llm() -> None:
    user = _make_user(telegram_chat_id="123456789")
    repo = _FakeRepo([user])
    analyst = _FakeAnalyst()
    channel = _SpyChannel()
    body = json.dumps(_build_telegram_update()).encode("utf-8")

    app = _create_test_app(
        settings=_make_settings(TELEGRAM_WEBHOOK_SECRET="expected-secret"),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    client = TestClient(app)

    # Wrong secret
    r_bad = client.post(
        "/webhooks/telegram",
        content=body,
        headers={
            "X-Telegram-Bot-Api-Secret-Token": "wrong-secret",
            "Content-Type": "application/json",
        },
    )
    assert r_bad.status_code == 403

    # Missing secret
    r_missing = client.post(
        "/webhooks/telegram",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert r_missing.status_code == 403

    # Unconfigured server secret must fail closed even if header is empty
    unconfigured_app = _create_test_app(
        settings=_make_settings(TELEGRAM_WEBHOOK_SECRET=""),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    unconfigured_client = TestClient(unconfigured_app)
    r_unconfigured = unconfigured_client.post(
        "/webhooks/telegram",
        content=body,
        headers={"X-Telegram-Bot-Api-Secret-Token": "", "Content-Type": "application/json"},
    )
    assert r_unconfigured.status_code == 403

    assert repo.chat_exists_calls == []
    assert repo.tg_lookup_calls == []
    assert analyst.calls == []
    assert channel.sent == []


def test_telegram_webhook_valid_update_processes_and_deduplicates_update_id() -> None:
    user = _make_user(telegram_chat_id="123456789")
    repo = _FakeRepo([user])
    analyst = _FakeAnalyst(reply_text="TCS is down 3.2%.", intent="question")
    channel = _SpyChannel(status="sent", provider_id="999")
    app = _create_test_app(
        settings=_make_settings(TELEGRAM_WEBHOOK_SECRET="expected-secret"),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    client = TestClient(app)

    payload = _build_telegram_update(update_id=42001, chat_id=123456789, text="Why is TCS down?")
    raw_body = json.dumps(payload).encode("utf-8")
    headers = {
        "X-Telegram-Bot-Api-Secret-Token": "expected-secret",
        "Content-Type": "application/json",
    }

    r1 = client.post("/webhooks/telegram", content=raw_body, headers=headers)
    assert r1.status_code == 200
    assert len(analyst.calls) == 1
    assert analyst.calls[0]["text"] == "Why is TCS down?"
    assert len(channel.sent) == 1
    assert channel.sent[0]["is_proactive"] is False
    assert channel.sent[0]["text"] == "TCS is down 3.2%."
    assert len(repo.chat_messages) == 2
    assert repo.chat_messages[0].direction == "inbound"
    assert repo.chat_messages[0].wa_message_id == "tg:42001"
    assert repo.chat_messages[1].direction == "outbound"
    assert repo.chat_messages[1].wa_message_id == "tg:out:123456789:999"

    # Duplicate Telegram retry with identical update_id is ignored idempotently
    r2 = client.post("/webhooks/telegram", content=raw_body, headers=headers)
    assert r2.status_code == 200
    assert len(analyst.calls) == 1
    assert len(channel.sent) == 1
    assert len(repo.chat_messages) == 2

    # Non-text, bot, and unknown-chat updates are ignored
    assert (
        extract_inbound_telegram_message({"update_id": 1, "message": {"chat": {"id": 1}}})
        is None
    )
    assert (
        extract_inbound_telegram_message(
            _build_telegram_update(update_id=2, text="hi", is_bot=True)
        )
        is None
    )
    unknown_body = json.dumps(
        _build_telegram_update(update_id=42002, chat_id=999999999, text="sync")
    ).encode("utf-8")
    r_unknown = client.post("/webhooks/telegram", content=unknown_body, headers=headers)
    assert r_unknown.status_code == 200
    assert len(analyst.calls) == 1


async def test_telegram_polling_tracks_offset_and_dispatches_inbound() -> None:
    user = _make_user(telegram_chat_id="123456789")
    repo = _FakeRepo([user])
    analyst = _FakeAnalyst(reply_text="Synced link ready.", intent="sync")
    channel = _SpyChannel(status="sent", provider_id="321")
    settings = _make_settings(TELEGRAM_POLLING_ENABLED=True, DRY_RUN=False)
    url = "https://api.telegram.org/bot12345:test-bot-token/getUpdates"

    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(url).mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            _build_telegram_update(update_id=700, chat_id=123456789, text="sync"),
                        ],
                    },
                ),
                httpx.Response(200, json={"ok": True, "result": []}),
            ]
        )
        async with httpx.AsyncClient() as client:
            next_offset = await webhook_routes.poll_telegram_updates_once(
                client,
                settings=settings,
                offset=None,
                repo=repo,
                analyst=analyst,
                channel=channel,
                market_provider=None,
            )
            assert next_offset == 701
            second_offset = await webhook_routes.poll_telegram_updates_once(
                client,
                settings=settings,
                offset=next_offset,
                repo=repo,
                analyst=analyst,
                channel=channel,
                market_provider=None,
            )
            assert second_offset == 701

    assert route.calls[1].request.url.params["offset"] == "701"
    assert len(analyst.calls) == 1
    assert analyst.calls[0]["text"] == "sync"
    assert len(channel.sent) == 1
    assert repo.chat_messages[0].wa_message_id == "tg:700"
    assert verify_telegram_secret("abc", "abc") is True
    assert verify_telegram_secret("abc", "xyz") is False


# ─────────────── CHANNEL FACTORY & REPO LOOKUP TESTS ───────────────


def test_channel_factory_and_create_app_selection() -> None:
    wa_settings = _make_settings(NOTIFICATION_CHANNEL="whatsapp")
    tg_settings = _make_settings(NOTIFICATION_CHANNEL="telegram")

    assert isinstance(create_notification_channel(wa_settings), WhatsAppChannel)
    assert isinstance(create_notification_channel(tg_settings), TelegramChannel)

    wa_app = create_app(settings=wa_settings)
    tg_app = create_app(settings=tg_settings)
    assert isinstance(wa_app.state.channel, WhatsAppChannel)
    assert isinstance(tg_app.state.channel, TelegramChannel)


def test_lifespan_starts_and_cancels_telegram_polling_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[bool] = []
    cancelled: list[bool] = []

    async def _fake_polling_loop(**_kwargs: Any) -> None:
        started.append(True)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(webhook_routes, "run_telegram_polling_loop", _fake_polling_loop)

    # Disabled when DRY_RUN=True
    dry_app = create_app(
        settings=_make_settings(
            NOTIFICATION_CHANNEL="telegram",
            TELEGRAM_POLLING_ENABLED=True,
            DRY_RUN=True,
        )
    )
    with TestClient(dry_app):
        assert not hasattr(dry_app.state, "telegram_polling_task")
    assert started == []

    # Enabled when NOTIFICATION_CHANNEL=telegram, TELEGRAM_POLLING_ENABLED=True, DRY_RUN=False
    live_app = create_app(
        settings=_make_settings(
            NOTIFICATION_CHANNEL="telegram",
            TELEGRAM_POLLING_ENABLED=True,
            DRY_RUN=False,
        )
    )
    with TestClient(live_app):
        assert hasattr(live_app.state, "telegram_polling_task")
    assert started == [True]
    assert cancelled == [True]


def test_repository_get_user_by_telegram_chat_id() -> None:
    @dataclass
    class _Resp:
        data: list[dict[str, Any]]

    class _Query:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows
            self._filters: list[tuple[str, Any]] = []

        def select(self, _cols: str = "*") -> _Query:
            return self

        def eq(self, col: str, val: Any) -> _Query:
            self._filters.append((col, val))
            return self

        def limit(self, _n: int) -> _Query:
            return self

        def execute(self) -> _Resp:
            matched = [
                r
                for r in self._rows
                if all(r.get(col) == val for col, val in self._filters)
            ]
            return _Resp(data=matched[:1])

    class _Client:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def table(self, _name: str) -> _Query:
            return _Query(self._rows)

    uid = uuid4()
    repo = PortfolioRepository(
        client=_Client(
            [
                {
                    "id": str(uid),
                    "display_name": "Adit",
                    "whatsapp_phone": "919876543210",
                    "telegram_chat_id": "5551234",
                    "preferred_lang": "en",
                    "active": True,
                }
            ]
        )
    )

    found = repo.get_user_by_telegram_chat_id("5551234")
    assert found is not None
    assert found.id == uid
    assert found.telegram_chat_id == "5551234"
    assert repo.get_user_by_telegram_chat_id("9999999") is None
    assert repo.get_user_by_telegram_chat_id("   ") is None
