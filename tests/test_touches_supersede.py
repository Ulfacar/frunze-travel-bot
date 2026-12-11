"""Касания: новое снимает прежнее открытое касание того же клиента (11.12.2026).

Замер на проде 11.12: 921 открытая задача на 511 клиентов, у 252 клиентов 2–4 касания
разом — «Касание 1» никто не сделал, а сверху легли 2 и 3. Тумблер
`touch_supersede_enabled`, дефолт OFF. Синтетика: номера 99670077xxxx.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select

from app.core import flags, touches
from app.domain.models import CalendarTask, CalendarTaskEvent
from tests.test_touches_sim_fixes import _run, _task

NOW = datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc)        # 12.11 12:00 Бишкека
OLD_DAY = date(2026, 11, 8)
UID = "getvisa:996700770001"


def _setup(monkeypatch):
    from app.config import settings
    from app.integrations.panel import store as store_mod
    conv = SimpleNamespace(user_id=UID, phone="996700770001", funnel="visa",
                           channel="whatsapp", archived=False, outcome="",
                           last_sender="manager", assigned_to="medina", intercepted=True,
                           last_message_at=NOW - timedelta(days=4))

    class FakeStore:
        async def all_conversations_light(self):
            return [conv]
    monkeypatch.setattr(store_mod, "get_conversation_store", lambda: FakeStore())
    monkeypatch.setattr(settings, "visa_touch_tasks_enabled", True)
    monkeypatch.setattr(settings, "followup_enabled", False)


async def _seed(sm):
    """Касание 1 бота четыре дня назад, не сделано; плюс задача человека и чужой клиент."""
    t1 = await _task(sm, uid=UID, comment="Касание 1 — клиент молчит 1 дн.", when=OLD_DAY,
                     created_at=datetime(2026, 11, 8, 6, 0, tzinfo=timezone.utc),
                     manager="medina")
    human = await _task(sm, uid=UID, by="medina", comment="позвонить", manager="medina",
                        when=date(2026, 11, 20))
    other = await _task(sm, uid="getvisa:996700770002", comment="Касание 1 — клиент молчит",
                        when=OLD_DAY, manager="medina")
    return t1, human, other


async def _status(sm, ids):
    async with sm() as s:
        rows = (await s.execute(select(CalendarTask.id, CalendarTask.status)
                                .where(CalendarTask.id.in_(ids)))).all()
    return dict(rows)


async def _new_touches(sm):
    async with sm() as s:
        return (await s.scalars(select(CalendarTask.comment).where(
            CalendarTask.user_id == UID, CalendarTask.status == "planned",
            CalendarTask.comment.like("Касание %")))).all()


def test_the_flag_defaults_off():
    from app.config import settings
    assert settings.touch_supersede_enabled is False


def test_flag_off_leaves_the_old_touch_open(monkeypatch):
    _setup(monkeypatch)

    async def scenario(sm):
        t1, human, other = await _seed(sm)
        assert await touches.run(NOW, sessionmaker=sm) == 1
        assert (await _status(sm, [t1]))[t1] == "planned"
        assert len(await _new_touches(sm)) == 2                    # как сейчас на проде
    _run(scenario)


def test_flag_on_new_touch_replaces_the_old_one(monkeypatch):
    _setup(monkeypatch)

    async def scenario(sm):
        t1, human, other = await _seed(sm)
        await flags.set_flag(touches.SUPERSEDE_FLAG, True)
        try:
            assert await touches.run(NOW, sessionmaker=sm) == 1
        finally:
            await flags.set_flag(touches.SUPERSEDE_FLAG, False)
        st = await _status(sm, [t1, human, other])
        assert st[t1] == "cancelled"
        assert st[human] == "planned"                  # задачу человека не трогаем
        assert st[other] == "planned"                  # чужого клиента не трогаем
        left = await _new_touches(sm)
        assert len(left) == 1 and left[0].startswith("Касание 2")
        async with sm() as s:
            actor = await s.scalar(select(CalendarTaskEvent.actor).where(
                CalendarTaskEvent.task_id == t1, CalendarTaskEvent.event == "cancelled"))
        assert actor == touches.SUPERSEDE_ACTOR
    _run(scenario)


def test_a_superseded_touch_still_counts_as_done(monkeypatch):
    """Иначе нумерация сбилась бы: снятое «Касание 1» пошло бы заново, а не «Касание 3»."""
    _setup(monkeypatch)

    async def scenario(sm):
        t1, _, _ = await _seed(sm)
        await flags.set_flag(touches.SUPERSEDE_FLAG, True)
        try:
            await touches.run(NOW, sessionmaker=sm)
        finally:
            await flags.set_flag(touches.SUPERSEDE_FLAG, False)
        done, _, _ = await touches._counts(sm, date(2026, 11, 12))
        assert done[UID] == 2
    _run(scenario)


# --- ревью Codex 11.12: две находки ------------------------------------------------

def test_a_failed_supersede_rolls_back_only_that_client(monkeypatch):
    """Сбой отмены у одного клиента: его новое касание откатывается, старое остаётся,
    касание другого клиента сохраняется, счётчик — только успешные."""
    from app.integrations.panel import store as store_mod
    _setup(monkeypatch)
    uid2 = "getvisa:996700770003"
    convs = [SimpleNamespace(user_id=u, phone=u.split(":")[1], funnel="visa",
                             channel="whatsapp", archived=False, outcome="",
                             last_sender="manager", assigned_to="medina", intercepted=True,
                             last_message_at=NOW - timedelta(days=4)) for u in (UID, uid2)]

    class FakeStore:
        async def all_conversations_light(self):
            return convs
    monkeypatch.setattr(store_mod, "get_conversation_store", lambda: FakeStore())
    real = touches._supersede_previous

    async def flaky(session, task):
        if task.user_id == UID:
            raise RuntimeError("boom")
        return await real(session, task)
    monkeypatch.setattr(touches, "_supersede_previous", flaky)

    async def scenario(sm):
        t1, _, _ = await _seed(sm)
        await flags.set_flag(touches.SUPERSEDE_FLAG, True)
        try:
            assert await touches.run(NOW, sessionmaker=sm) == 1
        finally:
            await flags.set_flag(touches.SUPERSEDE_FLAG, False)
        assert (await _status(sm, [t1]))[t1] == "planned"
        assert [c[:9] for c in await _new_touches(sm)] == ["Касание 1"]   # нового нет
        async with sm() as s:
            other = (await s.scalars(select(CalendarTask.comment).where(
                CalendarTask.user_id == uid2, CalendarTask.status == "planned"))).all()
        assert len(other) == 1
    _run(scenario)


def test_hygiene_after_supersede_resets_the_chain(monkeypatch):
    """Касание 1 снято заменой, касание 2 снято по исходу → клиент вернулся: счёт с нуля,
    как без замены."""
    from app.domain.calendar_tasks import CalendarTaskService
    _setup(monkeypatch)

    async def scenario(sm):
        await _seed(sm)
        await flags.set_flag(touches.SUPERSEDE_FLAG, True)
        try:
            await touches.run(NOW, sessionmaker=sm)
        finally:
            await flags.set_flag(touches.SUPERSEDE_FLAG, False)
        async with sm() as s:
            t2 = await s.scalar(select(CalendarTask).where(
                CalendarTask.user_id == UID, CalendarTask.status == "planned",
                CalendarTask.comment.like("Касание 2%")))
            await CalendarTaskService.cancel(s, t2, actor=touches.HYGIENE_ACTOR)
            await s.commit()
        done, _, _ = await touches._counts(sm, date(2026, 11, 12))
        assert done.get(UID, 0) == 0
        # новая цепочка: касание 1 после сброса снова считается
        await _task(sm, uid=UID, comment="Касание 1 — клиент молчит 1 дн.", manager="medina")
        done, _, _ = await touches._counts(sm, date(2026, 11, 12))
        assert done[UID] == 1
    _run(scenario)
