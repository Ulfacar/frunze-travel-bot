"""M2: только синтетические данные и подменённый транспорт; тесты без внешней сети."""
import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.admin import router as ar
from app.config import settings
from app.integrations.panel.store import MemoryConversationStore

UID = "test-bot:test-client"
KEY = "0123456789abcdef0123456789abcdef"
URL = f"/admin/conversation/{UID}/send"


@pytest.fixture
def api(monkeypatch):
    store = MemoryConversationStore()
    monkeypatch.setattr("app.integrations.panel.store._maybe_advance_stage", AsyncMock())
    monkeypatch.setattr(settings, "crm_standalone_enabled", False)
    monkeypatch.setattr(settings, "panel_send_once_enabled", True)
    monkeypatch.setattr(settings, "panel_send_unknown_status_enabled", False)
    monkeypatch.setattr(ar, "get_conversation_store", lambda: store)
    monkeypatch.setattr(ar, "_can_view_conversation", lambda *a: True)
    monkeypatch.setattr(ar, "_ownership_guard", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(ar, "_set_intercept", AsyncMock())
    monkeypatch.setattr(ar, "_whatsapp_unconfigured", lambda c: False)

    async def flag(key):
        return getattr(settings, key, False)

    async def render(*args, **kwargs):
        return HTMLResponse("test conversation")

    monkeypatch.setattr(ar, "_media_flag", flag)
    monkeypatch.setattr(ar, "_render_conversation", render)
    send = AsyncMock(return_value="test-provider-id")
    monkeypatch.setattr(ar.outbound, "send_to_client", send)
    app = FastAPI()
    app.include_router(ar.router)
    app.dependency_overrides[ar.require_admin] = lambda: {"login": "test-manager"}
    app.dependency_overrides[ar._load_new_look] = lambda: None
    return SimpleNamespace(app=app, store=store, send=send, monkeypatch=monkeypatch)


async def seed(store):
    await store.ensure(UID, channel="whatsapp", bot_id="test-bot", chat_id="test-chat")


def client(api):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test")


async def post(c, key=KEY):
    return await c.post(URL, data={"text": "Synthetic message", "send_key": key})


@pytest.mark.parametrize("error,expected", [
    (None, "sent"),
    (httpx.ReadTimeout("test timeout"), "unknown"),
    (TimeoutError("test timeout"), "unknown"),
    (httpx.RemoteProtocolError("test disconnect"), "unknown"),
    (httpx.ConnectError("test refusal"), "failed"),
])
def test_double_post_returns_first_result(api, error, expected):
    api.send.side_effect = error

    async def run():
        await seed(api.store)
        async with client(api) as c:
            first, second = await post(c), await post(c)
        assert first.headers["X-Action-Outcome"] == expected
        assert second.headers["X-Action-Outcome"] == expected
        assert api.send.await_count == 1
        assert ar._set_intercept.await_count == 1
        messages = (await api.store.get(UID)).messages
        assert len(messages) == 1 and messages[0].status == expected
    asyncio.run(run())


@pytest.mark.parametrize("provider", [None, "", "   "])
def test_empty_wappi_id_is_unknown(api, provider):
    api.send.return_value = provider

    async def run():
        await seed(api.store)
        async with client(api) as c:
            response = await post(c)
        assert response.headers["X-Action-Outcome"] == "unknown"
        assert (await api.store.get(UID)).messages[-1].status == "unknown"
        assert api.send.call_args.kwargs == {"unknown_without_id": True}
    asyncio.run(run())


async def concurrent_posts(api, count=2):
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(*a, **kw):
        entered.set()
        await release.wait()
        return "test-provider-id"

    api.send.side_effect = send
    async with client(api) as c:
        first = asyncio.create_task(post(c))
        await asyncio.wait_for(entered.wait(), 5)
        others = [asyncio.create_task(post(c)) for _ in range(count - 1)]
        await asyncio.sleep(0.1)
        assert api.send.await_count == 1
        assert all(not t.done() for t in others)
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(first, *others), 10)
    assert [r.headers["X-Action-Outcome"] for r in responses] == ["sent"] * count
    assert api.send.await_count == 1


def test_concurrent_posts_send_once(api):
    async def run():
        await seed(api.store)
        await concurrent_posts(api)
        assert len((await api.store.get(UID)).messages) == 1
    asyncio.run(run())


@pytest.mark.parametrize("provider,error,expected", [
    ("test-provider-id", None, "sent"),
    ("", None, "sent"),
    (None, httpx.ReadTimeout("test"), "failed"),
])
def test_off_keeps_legacy_behavior(api, provider, error, expected):
    api.monkeypatch.setattr(settings, "panel_send_once_enabled", False)
    api.send.return_value, api.send.side_effect = provider, error

    async def run():
        await seed(api.store)
        async with client(api) as c:
            responses = [await post(c), await post(c)]
        assert [r.headers["X-Action-Outcome"] for r in responses] == [expected, expected]
        assert api.send.await_count == 2
        assert api.send.call_args.kwargs == {}
    asyncio.run(run())


@pytest.mark.parametrize("key", ["", "short", "x" * 65, "!" * 32])
def test_invalid_key_is_denied(api, key):
    async def run():
        await seed(api.store)
        async with client(api) as c:
            r = await post(c, key)
        assert r.headers["X-Action-Outcome"] == "denied"
        api.send.assert_not_awaited()
    asyncio.run(run())


def test_orphaned_pending_becomes_unknown_without_sending(api):
    async def run():
        await seed(api.store)
        idem = "panel-send:" + hashlib.sha256(
            (UID + "\0" + KEY + "\0" + "Synthetic message").encode()).hexdigest()
        mid, _ = await api.store.add_message_once(
            UID, "manager", "Synthetic message", idempotency_key=idem, status="pending")
        async with client(api) as c:
            r = await post(c)
        assert r.headers["X-Action-Outcome"] == "unknown"
        assert await api.store.message_status(mid) == "unknown"
        api.send.assert_not_awaited()
    asyncio.run(run())


def test_cancelled_send_is_unknown_and_not_repeated(api):
    api.send.side_effect = asyncio.CancelledError()

    async def run():
        await seed(api.store)
        async with client(api) as c:
            with pytest.raises(asyncio.CancelledError):
                await post(c)
            r = await post(c)
        assert r.headers["X-Action-Outcome"] == "unknown"
        assert api.send.await_count == 1
    asyncio.run(run())


@pytest.mark.parametrize("redesign", [False, True])
@pytest.mark.parametrize("on", [False, True])
def test_form_has_server_rendered_key_only_when_on(redesign, on):
    from app.integrations.panel.store import ConversationView
    template = ar.templates.env.get_template("_conversation.html")
    html = template.render(
        c=ConversationView(user_id=UID), manager={"login": "test-manager"},
        chat_redesign=redesign, send_once_on=on, send_form_key=KEY,
        quick_replies={}, visa_fields={}, tasks=[], active_tasks=[], outcomes=[],
        lost_reasons=[], task_kinds=[], task_priorities=[],
    )
    assert (f'name="send_key" value="{KEY}"' in html) is on
    assert ('data-panel-send-once="1"' in html) is on


def test_new_key_sends_new_message(api):
    async def run():
        await seed(api.store)
        async with client(api) as c:
            await post(c)
            await post(c, "f" * 32)
        assert api.send.await_count == 2
        assert len((await api.store.get(UID)).messages) == 2
    asyncio.run(run())


def test_denied_ownership_does_not_claim_key(api):
    ar._ownership_guard.return_value = (False, "test denied")

    async def run():
        await seed(api.store)
        async with client(api) as c:
            r = await post(c)
        assert r.headers["X-Action-Outcome"] == "denied"
        assert not (await api.store.get(UID)).messages
        api.send.assert_not_awaited()
    asyncio.run(run())


def test_same_key_new_text_is_a_new_message(api):
    """Ответ потерян, ключ формы не сменился, менеджер написал другой текст — он уходит."""
    async def run():
        await seed(api.store)
        async with client(api) as c:
            await post(c)
            await c.post(URL, data={"text": "Another synthetic message", "send_key": KEY})
            await post(c)  # повтор первого текста — по-прежнему не уходит
        assert api.send.await_count == 2
        assert len((await api.store.get(UID)).messages) == 2
    asyncio.run(run())
