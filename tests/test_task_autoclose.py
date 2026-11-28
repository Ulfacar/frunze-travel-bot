"""Автозакрытие автозадач «позвонить», когда менеджер уже написал клиенту (28.11.2026)."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import flags, task_autoclose
from app.domain.calendar_tasks import CalendarTaskService
from app.domain.models import CalendarTask, CalendarTaskEvent, Contact

T0 = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)


def task(**kw):
    base = dict(user_id="getvisa:996700111", created_at=T0, created_by="bot",
                kind="call", status="planned")
    base.update(kw)
    return SimpleNamespace(**base)


# --- правило ----------------------------------------------------------------------

def test_manager_reply_after_the_task_closes_it():
    t = task()
    assert task_autoclose.select_answered([t], {t.user_id: T0 + timedelta(hours=2)}) == [t]


def test_reply_before_the_task_does_not_count():
    t = task()
    assert task_autoclose.select_answered([t], {t.user_id: T0 - timedelta(minutes=1)}) == []


def test_no_manager_reply_keeps_the_task():
    assert task_autoclose.select_answered([task()], {}) == []


def test_a_task_set_by_a_person_is_never_touched():
    t = task(created_by="medina")
    assert task_autoclose.select_answered([t], {t.user_id: T0 + timedelta(hours=2)}) == []


def test_only_active_call_tasks_are_considered():
    later = {"getvisa:996700111": T0 + timedelta(hours=2)}
    assert task_autoclose.select_answered([task(kind="meeting")], later) == []
    assert task_autoclose.select_answered([task(status="completed")], later) == []
    assert task_autoclose.select_answered([task(status="cancelled")], later) == []
    assert len(task_autoclose.select_answered([task(status="rescheduled")], later)) == 1


def test_naive_timestamps_are_read_as_utc():
    t = task(created_at=T0.replace(tzinfo=None))
    assert task_autoclose.select_answered(
        [t], {t.user_id: (T0 + timedelta(minutes=5)).replace(tzinfo=None)}) == [t]


def test_a_task_without_a_client_key_is_skipped():
    assert task_autoclose.select_answered([task(user_id="")], {"": T0 + timedelta(1)}) == []


# --- сквозной прогон на базе -----------------------------------------------------

def _run(scenario):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://",
                                     connect_args={"check_same_thread": False},
                                     poolclass=StaticPool)
        from app.domain.models import DomainBase
        from app.integrations.crm.db import Base
        async with engine.begin() as conn:
            await conn.run_sync(DomainBase.metadata.create_all)
            await conn.run_sync(Base.metadata.create_all)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        try:
            await scenario(sm)
        finally:
            await engine.dispose()
    asyncio.run(main())


async def _seed(sm):
    from app.integrations.crm.db import ConvMessage, Conversation
    async with sm() as s:
        c = Contact(); s.add(c); await s.flush()
        ids = {}
        for name, uid, by in (("answered", "getvisa:996700001", "bot"),
                              ("silent", "getvisa:996700002", "bot"),
                              ("human", "getvisa:996700003", "medina"),
                              ("client_only", "getvisa:996700004", "bot"),
                              ("failed_send", "getvisa:996700005", "bot"),
                              ("replied_before", "getvisa:996700006", "bot")):
            t = await CalendarTaskService.create(
                s, manager_id="medina", direction="visa", kind="call",
                scheduled_date=date(2026, 11, 20), contact_id=c.id, user_id=uid,
                comment="Автозадача: перезвонить по ночной заявке", created_by=by)
            t.created_at = T0
            ids[name] = t.id
        for uid, sender, status, shift in (
                ("getvisa:996700001", "manager", "sent", 1), ("getvisa:996700003", "manager", "sent", 1),
                ("getvisa:996700004", "client", "", 1), ("getvisa:996700005", "manager", "failed", 1),
                ("getvisa:996700006", "manager", "sent", -1)):
            conv = Conversation(user_id=uid); s.add(conv); await s.flush()
            s.add(ConvMessage(conversation_id=conv.id, sender=sender, text="…", status=status,
                              created_at=T0 + timedelta(hours=shift)))
        await s.commit()
    return ids


def test_the_flag_off_changes_nothing():
    async def scenario(sm):
        ids = await _seed(sm)
        assert await task_autoclose.run(sessionmaker=sm) == 0
        async with sm() as s:
            assert (await s.get(CalendarTask, ids["answered"])).status == "planned"
    _run(scenario)


def test_the_job_closes_only_answered_bot_tasks_and_leaves_a_trace():
    async def scenario(sm):
        ids = await _seed(sm)
        await flags.set_flag(task_autoclose.FLAG, True)
        assert await task_autoclose.run(sessionmaker=sm) == 1
        async with sm() as s:
            status = {k: (await s.get(CalendarTask, v)).status for k, v in ids.items()}
            assert status == {"answered": "completed", "silent": "planned",
                              "human": "planned", "client_only": "planned",
                              "failed_send": "planned", "replied_before": "planned"}
            ev = (await s.scalars(select(CalendarTaskEvent).where(
                CalendarTaskEvent.task_id == ids["answered"],
                CalendarTaskEvent.event == "completed"))).one()
            assert ev.actor == task_autoclose.ACTOR
        assert await task_autoclose.run(sessionmaker=sm) == 0      # повтор ничего не делает
    _run(scenario)


def test_old_unanswered_tasks_do_not_block_new_ones(monkeypatch):
    """Ревью 28.11: окно выборки не должно забиваться старыми неотвеченными задачами."""
    async def scenario(sm):
        ids = await _seed(sm)
        monkeypatch.setattr(task_autoclose, "BATCH_LIMIT", 1)
        await flags.set_flag(task_autoclose.FLAG, True)
        assert await task_autoclose.run(sessionmaker=sm) == 1
        async with sm() as s:
            assert (await s.get(CalendarTask, ids["answered"])).status == "completed"
    _run(scenario)
