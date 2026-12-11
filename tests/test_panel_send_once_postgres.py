"""M2: реальные PG-блокировки, HTTP-конкуренция и новый engine после рестарта.

Запуск только на изолированном кластере FRUNZE_LOCAL_PG_CONNECTION по правилам
существующих PG-тестов. Никаких вызовов Wappi; production DB запрещена.
"""
import asyncio
import hashlib
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.admin import router as ar
from app.integrations.crm import db
from app.integrations.panel.store import PostgresConversationStore
from tests.test_entry_process_postgres import connection, database, db_url
from tests.test_panel_send_once import api, seed, client, post, concurrent_posts, UID, KEY


def test_postgres_concurrent_http_and_restart(api):
    config = connection()
    name = "frunze_e610_" + uuid.uuid4().hex[:24]
    database(config, name)

    async def run():
        url = db_url(config, name)
        # Маленький пул + много конкурентов выявляют удержание соединений ожидающими.
        engine = create_async_engine(url, pool_size=2, max_overflow=0)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        store = PostgresConversationStore(sm)
        api.monkeypatch.setattr(ar, "get_conversation_store", lambda: PostgresConversationStore(sm))
        try:
            async with engine.begin() as conn:
                await conn.run_sync(db.Base.metadata.create_all)
            await seed(store)
            await concurrent_posts(api, count=8)
            assert len((await store.get(UID)).messages) == 1
        finally:
            await engine.dispose()

        # Новый engine/store: память процесса не участвует в дедупликации.
        engine = create_async_engine(url)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        store = PostgresConversationStore(sm)
        api.monkeypatch.setattr(ar, "get_conversation_store", lambda: store)
        try:
            async with client(api) as c:
                r = await post(c)
                assert r.headers["X-Action-Outcome"] == "sent"
                assert api.send.await_count == 1
                # Авария после фиксации ключа: записи результата нет, отправлять нельзя.
                key = "f" * 32
                idem = "panel-send:" + hashlib.sha256((UID + "\0" + key + "\0" + "Synthetic message").encode()).hexdigest()
                mid, _ = await store.add_message_once(
                    UID, "manager", "Synthetic orphan", idempotency_key=idem, status="pending")
                r = await post(c, key)
                assert r.headers["X-Action-Outcome"] == "unknown"
                assert await store.message_status(mid) == "unknown"
                assert api.send.await_count == 1
        finally:
            await engine.dispose()
    try:
        asyncio.run(run())
    finally:
        database(config, name, drop=True)
