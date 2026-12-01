"""M6: прежний OFF-путь не пишет в теневые таблицы домена."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.channels.base import Message
from app.core import orchestrator
from app.domain import autoassign
from app.domain.models import DomainBase, Contact, ContactIdentity, Dialog, CanonicalMessage, InboxEvent, OutboxJob
from app.integrations.crm import bitrix_mirror, db
from app.integrations.panel.store import MemoryConversationStore


def _check_no_shadow_writes(monkeypatch, models, *, outbound=False):
    async def go():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(DomainBase.metadata.create_all)
        monkeypatch.setattr(db, "get_sessionmaker", lambda: sm)
        panel = MemoryConversationStore()
        monkeypatch.setattr(orchestrator, "get_conversation_store", lambda: panel)
        monkeypatch.setattr(autoassign, "maybe_autoassign", AsyncMock())
        monkeypatch.setattr(autoassign, "maybe_assign_tours_pilot", AsyncMock())
        monkeypatch.setattr(bitrix_mirror, "fire", Mock())
        adapter = SimpleNamespace(send=AsyncMock(return_value="provider-1"))
        orch = orchestrator.Orchestrator(adapter)
        msg = Message(channel="whatsapp", user_id="996700123456", chat_id="996700123456", text="нужна виза")
        try:
            await orch._log_in(msg, msg.text)
            if outbound:
                assert await orch._deliver_reply(adapter, msg, "Ответ") is True
                adapter.send.assert_awaited_once_with(msg.chat_id, "Ответ")
            conv = await panel.get(msg.user_id)
            assert conv.messages[0].text == msg.text
            assert len(conv.messages) == (2 if outbound else 1)
            async with sm() as session:
                for model in models:
                    assert await session.scalar(select(func.count()).select_from(model)) == 0
        finally:
            await engine.dispose()
    asyncio.run(go())


def test_combo_1_both_off_is_noop(monkeypatch):
    _check_no_shadow_writes(monkeypatch, (Contact, CanonicalMessage, InboxEvent, OutboxJob), outbound=True)
