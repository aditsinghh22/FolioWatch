"""Unit and route tests for NotificationChannel, WhatsAppChannel, and webhook routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analyst.gemini_agent import InboundChatResult
from app.channels.base import SendResult
from app.channels.whatsapp import (
    WhatsAppChannel,
    extract_inbound_messages,
    is_within_24h_window,
    verify_whatsapp_signature,
)
from app.config import Settings
from app.db.models import ChatMessage, User
from app.routes import webhooks as webhook_routes


def _make_user(
    *,
    phone: str = "919876543210",
    last_inbound_at: datetime | None = None,
    active: bool = True,
) -> User:
    return User(
        id=uuid4(),
        display_name="Adit",
        whatsapp_phone=phone,
        preferred_lang="en",
        active=active,
        last_whatsapp_inbound_at=last_inbound_at,
    )


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "DRY_RUN": False,
        "BASE_URL": "https://foliowatch.example.com",
        "WHATSAPP_API_VERSION": "v21.0",
        "WHATSAPP_PHONE_NUMBER_ID": "1234567890",
        "WHATSAPP_ACCESS_TOKEN": "test-wa-access-token",
        "WHATSAPP_APP_SECRET": "test-app-secret",
        "WHATSAPP_VERIFY_TOKEN": "test-verify-token",
        "WHATSAPP_USE_TEMPLATES": True,
        "WHATSAPP_ALERT_TEMPLATE_NAME": "foliowatch_alert",
        "WHATSAPP_TEMPLATE_LANG": "en",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _sign_body(raw_body: bytes, secret: str = "test-app-secret") -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _build_text_webhook_payload(
    *,
    wa_message_id: str = "wamid.inbound.001",
    from_phone: str = "919876543210",
    body: str = "Why did TCS fall today?",
) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": "1234567890",
                            },
                            "messages": [
                                {
                                    "from": from_phone,
                                    "id": wa_message_id,
                                    "timestamp": "1733800000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


class _FakeRepo:
    def __init__(self, users: list[User] | None = None) -> None:
        self.users_by_phone: dict[str, User] = {u.whatsapp_phone: u for u in (users or [])}
        self.chat_messages: list[ChatMessage] = []
        self.chat_exists_calls: list[str] = []
        self.phone_lookup_calls: list[str] = []
        self.touched_timestamps: list[tuple[UUID, datetime]] = []

    def chat_message_exists(self, wa_message_id: str) -> bool:
        self.chat_exists_calls.append(wa_message_id)
        return any(m.wa_message_id == wa_message_id for m in self.chat_messages)

    def get_user_by_phone(self, whatsapp_phone: str) -> User | None:
        self.phone_lookup_calls.append(whatsapp_phone)
        return self.users_by_phone.get(whatsapp_phone)

    def touch_user_inbound_timestamp(self, user_id: UUID, at: datetime) -> None:
        self.touched_timestamps.append((user_id, at))
        for phone, u in self.users_by_phone.items():
            if u.id == user_id:
                self.users_by_phone[phone] = u.model_copy(
                    update={"last_whatsapp_inbound_at": at}
                )

    def insert_chat_message(self, msg: ChatMessage) -> ChatMessage:
        saved = msg.model_copy(update={"id": msg.id or uuid4()})
        self.chat_messages.append(saved)
        return saved


class _FakeAnalyst:
    def __init__(
        self,
        reply_text: str = "TCS fell 3.2% due to sector weakness.",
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
        self.calls.append(
            {
                "user_id": user.id,
                "text": text,
                "last_whatsapp_inbound_at": user.last_whatsapp_inbound_at,
                "base_url": base_url,
            }
        )
        return InboundChatResult(reply_text=self.reply_text, intent=self.intent)


class _SpyChannel:
    def __init__(self, status: str = "sent", provider_id: str = "wamid.reply.1") -> None:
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


# ─────────────── DRY_RUN & 24-HOUR WINDOW TESTS ───────────────


async def test_dry_run_logs_locally_with_zero_http_calls(caplog: pytest.LogCaptureFixture) -> None:
    settings = _make_settings(DRY_RUN=True, WHATSAPP_USE_TEMPLATES=False)
    user = _make_user(phone="919876543210")
    channel = WhatsAppChannel(settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        with caplog.at_level(logging.INFO):
            result = await channel.send_message(
                user,
                "TCS dropped 3.5% today (-₹4,200).",
                is_proactive=True,
                header_title="FolioWatch Alert",
            )

    assert len(mock.calls) == 0
    assert result == SendResult(status="dry_run", provider_message_id="dry-run")
    assert "919876543210" in caplog.text
    assert "proactive/text" in caplog.text
    assert "*FolioWatch Alert*" in caplog.text
    assert "TCS dropped 3.5% today (-₹4,200)." in caplog.text


async def test_24h_window_switches_between_freeform_text_and_template() -> None:
    settings = _make_settings(DRY_RUN=False, WHATSAPP_USE_TEMPLATES=True)
    url = "https://graph.facebook.com/v21.0/1234567890/messages"

    user_outside_none = _make_user(last_inbound_at=None)
    user_outside_old = _make_user(
        last_inbound_at=datetime.now(tz=UTC) - timedelta(hours=24),
    )
    user_inside = _make_user(
        last_inbound_at=datetime.now(tz=UTC) - timedelta(hours=2),
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(url).mock(
            return_value=httpx.Response(200, json={"messages": [{"id": "wamid.out.123"}]})
        )
        channel = WhatsAppChannel(settings=settings)

        # 1) Proactive outside window (never messaged) -> Meta template
        res_none = await channel.send_message(
            user_outside_none, "Alert: INFY down 4%", is_proactive=True
        )
        assert res_none == SendResult(status="sent", provider_message_id="wamid.out.123")
        payload_none = json.loads(route.calls[0].request.content)
        assert payload_none["type"] == "template"
        assert payload_none["template"]["name"] == "foliowatch_alert"
        assert payload_none["template"]["language"] == {"code": "en"}

        # 2) Proactive outside window (> 23.5h ago) -> Meta template
        await channel.send_message(user_outside_old, "Alert: INFY down 4%", is_proactive=True)
        payload_old = json.loads(route.calls[1].request.content)
        assert payload_old["type"] == "template"

        # 3) Proactive inside 23.5h window -> free-form text
        await channel.send_message(user_inside, "Alert: INFY down 4%", is_proactive=True)
        payload_inside = json.loads(route.calls[2].request.content)
        assert payload_inside["type"] == "text"
        assert payload_inside["text"]["body"] == "Alert: INFY down 4%"

        # 4) Non-proactive reply even without inbound timestamp -> free-form text
        await channel.send_message(user_outside_none, "Here is your answer", is_proactive=False)
        payload_reply = json.loads(route.calls[3].request.content)
        assert payload_reply["type"] == "text"

    # 5) WHATSAPP_USE_TEMPLATES=False -> always free-form text even when proactive outside window
    no_tpl_settings = _make_settings(DRY_RUN=False, WHATSAPP_USE_TEMPLATES=False)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(url).mock(
            return_value=httpx.Response(200, json={"messages": [{"id": "wamid.out.999"}]})
        )
        channel = WhatsAppChannel(settings=no_tpl_settings)
        await channel.send_message(user_outside_none, "Alert: TCS up 3.1%", is_proactive=True)
        payload_no_tpl = json.loads(route.calls[0].request.content)
        assert payload_no_tpl["type"] == "text"


async def test_whatsapp_http_error_returns_failed_send_result() -> None:
    settings = _make_settings(DRY_RUN=False)
    user = _make_user(last_inbound_at=datetime.now(tz=UTC))
    url = "https://graph.facebook.com/v21.0/1234567890/messages"

    with respx.mock(assert_all_called=True) as mock:
        mock.post(url).mock(return_value=httpx.Response(500, json={"error": "Meta outage"}))
        channel = WhatsAppChannel(settings=settings)
        result = await channel.send_message(user, "Hello", is_proactive=False)

    assert result.status == "failed"
    assert result.provider_message_id is None
    assert result.error_detail is not None


def test_24h_window_boundary_and_hmac_helpers() -> None:
    ref = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert is_within_24h_window(ref - timedelta(hours=23, minutes=29), reference_utc=ref) is True
    assert is_within_24h_window(ref - timedelta(hours=23, minutes=31), reference_utc=ref) is False
    assert is_within_24h_window(None, reference_utc=ref) is False

    body = b'{"hello":"world"}'
    sig = _sign_body(body, "my-secret")
    assert verify_whatsapp_signature(body, sig, "my-secret") is True
    assert verify_whatsapp_signature(body, "sha256=deadbeef", "my-secret") is False
    assert verify_whatsapp_signature(body, sig, "") is False
    assert verify_whatsapp_signature(body, None, "my-secret") is False


# ─────────────── WEBHOOK ROUTE TESTS ───────────────


def test_webhook_get_verification_handshake() -> None:
    settings = _make_settings(WHATSAPP_VERIFY_TOKEN="expected-token")
    app = _create_test_app(
        settings=settings,
        repo=_FakeRepo(),
        analyst=_FakeAnalyst(),
        channel=_SpyChannel(),
    )
    client = TestClient(app)

    ok_resp = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "expected-token",
            "hub.challenge": "challenge-12345",
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.text == "challenge-12345"

    bad_token_resp = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "challenge-12345",
        },
    )
    assert bad_token_resp.status_code == 403

    bad_mode_resp = client.get(
        "/webhooks/whatsapp",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": "expected-token",
            "hub.challenge": "challenge-12345",
        },
    )
    assert bad_mode_resp.status_code == 403


def test_webhook_post_invalid_signature_returns_403_before_db_or_llm() -> None:
    user = _make_user()
    repo = _FakeRepo([user])
    analyst = _FakeAnalyst()
    channel = _SpyChannel()
    app = _create_test_app(
        settings=_make_settings(),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    client = TestClient(app)

    raw_body = json.dumps(_build_text_webhook_payload()).encode("utf-8")

    # Invalid HMAC signature
    resp_invalid = client.post(
        "/webhooks/whatsapp",
        content=raw_body,
        headers={"X-Hub-Signature-256": "sha256=0000", "Content-Type": "application/json"},
    )
    assert resp_invalid.status_code == 403

    # Missing signature header
    resp_missing = client.post(
        "/webhooks/whatsapp",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert resp_missing.status_code == 403

    # Neither DB nor LLM nor outbound channel touched
    assert repo.chat_exists_calls == []
    assert repo.phone_lookup_calls == []
    assert analyst.calls == []
    assert channel.sent == []


def test_webhook_post_valid_signature_processes_and_deduplicates_wa_message_id() -> None:
    user = _make_user(phone="919876543210", last_inbound_at=None)
    repo = _FakeRepo([user])
    analyst = _FakeAnalyst(reply_text="TCS is down 3.2% amid IT selling.", intent="question")
    channel = _SpyChannel(status="sent", provider_id="wamid.outbound.1")
    app = _create_test_app(
        settings=_make_settings(),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    client = TestClient(app)

    payload = _build_text_webhook_payload(
        wa_message_id="wamid.inbound.unique.42",
        from_phone="919876543210",
        body="Why is TCS down?",
    )
    raw_body = json.dumps(payload).encode("utf-8")
    headers = {
        "X-Hub-Signature-256": _sign_body(raw_body),
        "Content-Type": "application/json",
    }

    first_resp = client.post("/webhooks/whatsapp", content=raw_body, headers=headers)
    assert first_resp.status_code == 200
    assert len(analyst.calls) == 1
    assert analyst.calls[0]["text"] == "Why is TCS down?"
    assert analyst.calls[0]["last_whatsapp_inbound_at"] is not None
    assert len(repo.touched_timestamps) == 1
    assert len(channel.sent) == 1
    assert channel.sent[0]["is_proactive"] is False
    assert channel.sent[0]["text"] == "TCS is down 3.2% amid IT selling."
    assert len(repo.chat_messages) == 2
    assert repo.chat_messages[0].direction == "inbound"
    assert repo.chat_messages[0].wa_message_id == "wamid.inbound.unique.42"
    assert repo.chat_messages[1].direction == "outbound"
    assert repo.chat_messages[1].wa_message_id == "wamid.outbound.1"

    # Duplicate Meta retry with identical wa_message_id is ignored idempotently
    second_resp = client.post("/webhooks/whatsapp", content=raw_body, headers=headers)
    assert second_resp.status_code == 200
    assert len(analyst.calls) == 1
    assert len(channel.sent) == 1
    assert len(repo.chat_messages) == 2


def test_webhook_post_ignores_status_callbacks_and_unknown_numbers() -> None:
    known_user = _make_user(phone="919876543210")
    repo = _FakeRepo([known_user])
    analyst = _FakeAnalyst()
    channel = _SpyChannel()
    app = _create_test_app(
        settings=_make_settings(),
        repo=repo,
        analyst=analyst,
        channel=channel,
    )
    client = TestClient(app)

    # 1) Status callback (delivery receipt)
    status_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [{"id": "wamid.1", "status": "delivered"}],
                        },
                    }
                ],
            }
        ],
    }
    status_bytes = json.dumps(status_payload).encode("utf-8")
    r_status = client.post(
        "/webhooks/whatsapp",
        content=status_bytes,
        headers={
            "X-Hub-Signature-256": _sign_body(status_bytes),
            "Content-Type": "application/json",
        },
    )
    assert r_status.status_code == 200
    assert extract_inbound_messages(status_payload) == []

    # 2) Unknown phone number
    unknown_bytes = json.dumps(
        _build_text_webhook_payload(
            wa_message_id="wamid.unknown.1",
            from_phone="919999999999",
            body="Hello",
        )
    ).encode("utf-8")
    r_unknown = client.post(
        "/webhooks/whatsapp",
        content=unknown_bytes,
        headers={
            "X-Hub-Signature-256": _sign_body(unknown_bytes),
            "Content-Type": "application/json",
        },
    )
    assert r_unknown.status_code == 200
    assert analyst.calls == []
    assert channel.sent == []
    assert repo.chat_messages == []
