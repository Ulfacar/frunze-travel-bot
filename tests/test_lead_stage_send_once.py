"""Авто-этап при ответе менеджера из панели (add_message_once, panel_send_once ON с 02.12).

Симуляция 12.12.2026: ответ из панели сохранялся через add_message_once, который не звал
_maybe_advance_stage — «Новый лид» не уходил «В работу» (157 случаев за модельную неделю).
Синтетика: клиент getvisa:99670077xxxx, БД — временный SQLite.
"""
import asyncio

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.lead_stage import STAGE_IN_WORK, STAGE_NEW_LEAD

UID = "getvisa:996700770201"


def _run(flag_on: bool, sender: str, stage: str = STAGE_NEW_LEAD, funnel: str = "visa",
         repeat: bool = False):
    from app.config import settings
    from app.core import flags
    from app.integrations.crm import db
    from app.integrations.panel.store import PostgresConversationStore

    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(db.Base.metadata.create_all)
            store = PostgresConversationStore(async_sessionmaker(engine, expire_on_commit=False))
            await store.add_message(UID, "client", "нужна виза", channel="whatsapp", bot_id="getvisa")
            await store.update_meta(UID, funnel=funnel, stage=stage)
            first = await store.add_message_once(UID, sender, "Здравствуйте! Уточню.",
                                                 idempotency_key="panel-send:k1", status="pending")
            if repeat:
                await store.update_meta(UID, stage=STAGE_NEW_LEAD)
                again = await store.add_message_once(UID, sender, "Здравствуйте! Уточню.",
                                                     idempotency_key="panel-send:k1", status="pending")
                assert again == (first[0], False)
            return (await store.get(UID)).stage
        finally:
            await engine.dispose()

    flags.reset()
    old = settings.auto_stage_funnels
    settings.auto_stage_funnels = ["visa"]
    try:
        if flag_on:
            asyncio.run(flags.set_flag("auto_stage_on_manager_reply_enabled", True))
        return asyncio.run(scenario())
    finally:
        settings.auto_stage_funnels = old
        flags.reset()


def test_panel_reply_moves_new_lead_into_work():
    assert _run(flag_on=True, sender="manager") == STAGE_IN_WORK


def test_flag_off_panel_reply_moves_nothing():
    assert _run(flag_on=False, sender="manager") == STAGE_NEW_LEAD


def test_bot_message_via_once_does_not_move():
    assert _run(flag_on=True, sender="bot") == STAGE_NEW_LEAD


def test_card_further_along_is_not_moved_back():
    assert _run(flag_on=True, sender="manager", stage="office") == "office"


def test_tours_card_stays_put():
    assert _run(flag_on=True, sender="manager", funnel="tours") == STAGE_NEW_LEAD


def test_repeat_of_same_form_changes_nothing():
    """Повтор с тем же ключом — не новое сообщение: этап не двигается второй раз."""
    assert _run(flag_on=True, sender="manager", repeat=True) == STAGE_NEW_LEAD


def test_flag_read_outside_open_session():
    """Ревью Codex 12.12: внутри транзакции с advisory-блокировкой второе соединение из
    пула не брать — тумблер читается до открытия сессии add_message_once."""
    from app.core import flags
    from app.integrations.crm import db
    from app.integrations.panel import store as st

    open_sessions = {"n": 0}
    seen = []

    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(db.Base.metadata.create_all)
            real = async_sessionmaker(engine, expire_on_commit=False)

            class _Tracked:
                def __init__(self):
                    self._s = real()

                async def __aenter__(self):
                    open_sessions["n"] += 1
                    return await self._s.__aenter__()

                async def __aexit__(self, *a):
                    open_sessions["n"] -= 1
                    return await self._s.__aexit__(*a)

            store = st.PostgresConversationStore(real)
            await store.add_message(UID, "client", "нужна виза", channel="whatsapp", bot_id="getvisa")
            await store.update_meta(UID, funnel="visa", stage=STAGE_NEW_LEAD)
            store._sm = lambda: _Tracked
            orig = flags.get_flag

            async def spy(*a, **k):
                seen.append(open_sessions["n"])
                return True

            flags.get_flag = spy
            try:
                await store.add_message_once(UID, "manager", "Здравствуйте!",
                                             idempotency_key="panel-send:k2", status="pending")
            finally:
                flags.get_flag = orig
            store._sm = lambda: real
            return (await store.get(UID)).stage
        finally:
            await engine.dispose()

    from app.config import settings
    old = settings.auto_stage_funnels
    settings.auto_stage_funnels = ["visa"]
    try:
        stage = asyncio.run(scenario())
    finally:
        settings.auto_stage_funnels = old
        flags.reset()
    assert seen == [0]
    assert stage == STAGE_IN_WORK
