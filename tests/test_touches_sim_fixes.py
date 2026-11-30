"""Касания: три дефекта, найденные симуляцией месяца 30.11.2026 (`docs/sim/2026-11-30-itog.md`).

1. Суточный бюджет касаний считался по `date(created_at)` в UTC, а сутки — бишкекские:
   с 00:00 до 06:00 Бишкека менеджер получал вторую порцию (прод 12.11: 106 у Элизы).
2. Исход «Оплатил»/«Слился» не снимал уже созданные касания (тумблер гигиены).
3. Касание ставилось клиенту с уже открытой задачей на сегодня/просроченной (тумблер гигиены).
"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import flags, touches
from app.domain.calendar_tasks import CalendarTaskService
from app.domain.models import CalendarTask, Contact

DAY = date(2026, 11, 12)                                       # сутки Бишкека
NIGHT = datetime(2026, 11, 11, 20, 0, tzinfo=timezone.utc)     # 12.11 02:00 Бишкека
EVENING_BEFORE = datetime(2026, 11, 11, 17, 0, tzinfo=timezone.utc)  # 11.11 23:00 Бишкека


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


async def _task(sm, *, uid, created_at=None, by="bot", comment="Касание 1 — клиент молчит",
                when=DAY, status="planned", manager="eliza"):
    async with sm() as s:
        c = Contact(); s.add(c); await s.flush()
        t = await CalendarTaskService.create(
            s, manager_id=manager, direction="visa", kind="call", scheduled_date=when,
            contact_id=c.id, user_id=uid, comment=comment, created_by=by)
        if created_at is not None:
            t.created_at = created_at
        t.status = status
        await s.commit()
        return t.id


# --- 1. Суточный бюджет — по суткам Бишкека ----------------------------------------

def test_bishkek_day_starts_at_18_utc_the_day_before():
    start, end = touches.bishkek_day_bounds(DAY)
    assert start == datetime(2026, 11, 11, 18, 0, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1)


def test_a_touch_created_at_night_counts_for_the_bishkek_day():
    """Ровно сценарий прода: задача в 02:00 Бишкека — это СЕГОДНЯ, а не «вчера по UTC»."""
    async def scenario(sm):
        await _task(sm, uid="getvisa:1", created_at=NIGHT)
        await _task(sm, uid="getvisa:2", created_at=EVENING_BEFORE)
        _done, today, _last = await touches._counts(sm, DAY)
        assert today == {"eliza": 1}
        _done, yesterday, _last = await touches._counts(sm, DAY - timedelta(days=1))
        assert yesterday == {"eliza": 1}
    _run(scenario)


def test_ten_touches_created_overnight_exhaust_the_daily_budget():
    """Ночная порция сжигает бюджет дня — днём новых касаний этому менеджеру нет."""
    async def scenario(sm):
        for i in range(10):
            await _task(sm, uid=f"getvisa:n{i}", created_at=NIGHT + timedelta(minutes=i))
        _done, today, _last = await touches._counts(sm, DAY)
        assert today["eliza"] == 10
        convs = [SimpleNamespace(user_id="getvisa:new", phone="1", funnel="visa",
                                 archived=False, outcome="", last_sender="manager",
                                 assigned_to="eliza", intercepted=True,
                                 last_message_at=NIGHT - timedelta(days=2))]
        cfg = SimpleNamespace(touch_after_days=[1, 3, 6], touch_funnels=["visa"],
                              touch_batch_limit=20, touch_max_age_days=30,
                              touch_daily_limit=10)
        now = NIGHT + timedelta(hours=8)          # 10:00 Бишкека того же дня
        assert touches.select_touch_targets(convs, now, cfg, today_by_owner=today) == []
    _run(scenario)


# --- 3. Занятые клиенты (тумблер гигиены) ------------------------------------------

def _conv(uid, days=2):
    now = datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc)
    return SimpleNamespace(user_id=uid, phone=uid, funnel="visa", archived=False,
                           outcome="", last_sender="manager", assigned_to="medina",
                           intercepted=True, last_message_at=now - timedelta(days=days))


def test_a_busy_client_is_skipped_and_does_not_eat_the_budget():
    now = datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc)
    cfg = SimpleNamespace(touch_after_days=[1, 3, 6], touch_funnels=["visa"],
                          touch_batch_limit=20, touch_max_age_days=30, touch_daily_limit=1)
    convs = [_conv("getvisa:busy", days=1), _conv("getvisa:free", days=2)]
    out = touches.select_touch_targets(convs, now, cfg, busy_users={"getvisa:busy"})
    assert [t["conv"].user_id for t in out] == ["getvisa:free"]
    # без тумблера (busy_users=None) — прежнее поведение
    out = touches.select_touch_targets(convs, now, cfg)
    assert [t["conv"].user_id for t in out] == ["getvisa:busy"]


def test_busy_means_an_open_task_set_by_a_person_for_today_or_overdue():
    async def scenario(sm):
        await _task(sm, uid="getvisa:today", by="medina", comment="перезвонить")
        await _task(sm, uid="getvisa:overdue", by="medina", comment="",
                    when=DAY - timedelta(days=3))
        await _task(sm, uid="getvisa:night", by="bot",
                    comment="Автозадача: перезвонить по ночной заявке")
        await _task(sm, uid="getvisa:future", by="medina", comment="",
                    when=DAY + timedelta(days=2))
        await _task(sm, uid="getvisa:done", by="medina", comment="", status="completed")
        await _task(sm, uid="getvisa:touch", comment="Касание 1 — клиент молчит")
        busy = await touches._busy_users(sm, DAY)
        # автозадача бота (ночная заявка) НЕ занимает: их завал остановил бы касания
        assert busy == {"getvisa:today", "getvisa:overdue"}
    _run(scenario)


# --- 2. Исход снимает касания (тумблер гигиены) --------------------------------------

async def _seed_outcomes(sm):
    from app.integrations.crm.db import Conversation
    async with sm() as s:
        for uid, outcome in (("getvisa:won", "won"), ("getvisa:lost", "lost"),
                             ("getvisa:open", ""), ("getvisa:office", "office")):
            s.add(Conversation(user_id=uid, outcome=outcome))
        await s.commit()
    return {
        "won_touch": await _task(sm, uid="getvisa:won"),
        "lost_touch": await _task(sm, uid="getvisa:lost", status="rescheduled"),
        "won_human": await _task(sm, uid="getvisa:won", by="medina", comment="договор"),
        "open_touch": await _task(sm, uid="getvisa:open"),
        "office_touch": await _task(sm, uid="getvisa:office"),
        "lost_done": await _task(sm, uid="getvisa:lost", status="completed"),
    }


def test_the_hygiene_flag_off_changes_nothing():
    async def scenario(sm):
        ids = await _seed_outcomes(sm)
        assert await touches.cancel_for_finished(sessionmaker=sm) == 0
        async with sm() as s:
            assert (await s.get(CalendarTask, ids["won_touch"])).status == "planned"
    _run(scenario)


def test_won_and_lost_cancel_only_open_bot_touches():
    async def scenario(sm):
        ids = await _seed_outcomes(sm)
        await flags.set_flag(touches.HYGIENE_FLAG, True)
        try:
            assert await touches.cancel_for_finished(sessionmaker=sm) == 2
            async with sm() as s:
                status = {k: (await s.get(CalendarTask, v)).status for k, v in ids.items()}
            assert status == {"won_touch": "cancelled", "lost_touch": "cancelled",
                              "won_human": "planned", "open_touch": "planned",
                              "office_touch": "planned", "lost_done": "completed"}
            assert await touches.cancel_for_finished(sessionmaker=sm) == 0   # повтор
        finally:
            await flags.set_flag(touches.HYGIENE_FLAG, False)
    _run(scenario)


def test_the_hygiene_flag_defaults_off():
    from app.config import settings
    assert settings.touch_hygiene_enabled is False


def test_a_hygiene_cancelled_touch_does_not_count_as_done():
    """Клиент вернулся после «Слился» — касания снова доступны, а не «все три сделаны»."""
    async def scenario(sm):
        from app.integrations.crm.db import Conversation
        async with sm() as s:
            s.add(Conversation(user_id="getvisa:back", outcome="lost"))
            await s.commit()
        await _task(sm, uid="getvisa:back", comment="Касание 1 — клиент молчит")
        await _task(sm, uid="getvisa:back", comment="Касание 2 — клиент молчит",
                    status="completed")
        await flags.set_flag(touches.HYGIENE_FLAG, True)
        try:
            assert await touches.cancel_for_finished(sessionmaker=sm) == 1
        finally:
            await flags.set_flag(touches.HYGIENE_FLAG, False)
        done, _today, _last = await touches._counts(sm, DAY)
        assert done == {"getvisa:back": 1}          # выполненное считается, отменённое — нет
    _run(scenario)


def test_closed_today_counts_night_closures_for_the_bishkek_day():
    async def scenario(sm):
        from app.integrations.crm.db import AuditLog
        async with sm() as s:
            s.add(AuditLog(manager="bot", action="outcome", user_id="getvisa:a",
                           detail="lost:no_answer", created_at=NIGHT))
            s.add(AuditLog(manager="bot", action="outcome", user_id="getvisa:b",
                           detail="lost:no_answer", created_at=EVENING_BEFORE))
            await s.commit()
        assert await touches._closed_today(sm, DAY) == 1
        assert await touches._closed_today(sm, DAY - timedelta(days=1)) == 1
    _run(scenario)


def test_run_skips_busy_clients_only_with_the_flag(monkeypatch):
    """Проводка тумблера в `run()`: OFF — касание ставится, ON — нет (человек уже звонит)."""
    from app.config import settings
    from app.integrations.panel import store as store_mod
    now = datetime(2026, 11, 12, 6, 0, tzinfo=timezone.utc)
    conv = SimpleNamespace(user_id="getvisa:996700777001", phone="996700777001",
                           funnel="visa", channel="whatsapp", archived=False, outcome="",
                           last_sender="manager", assigned_to="medina", intercepted=True,
                           last_message_at=now - timedelta(days=2))

    class FakeStore:
        async def all_conversations_light(self):
            return [conv]
    monkeypatch.setattr(store_mod, "get_conversation_store", lambda: FakeStore())
    monkeypatch.setattr(settings, "visa_touch_tasks_enabled", True)
    monkeypatch.setattr(settings, "followup_enabled", False)

    async def scenario(sm):
        await _task(sm, uid=conv.user_id, by="medina", comment="позвонить", manager="medina")
        assert await touches.run(now, sessionmaker=sm) == 1        # тумблер OFF
    _run(scenario)

    async def scenario_on(sm):
        await _task(sm, uid=conv.user_id, by="medina", comment="позвонить", manager="medina")
        await flags.set_flag(touches.HYGIENE_FLAG, True)
        try:
            assert await touches.run(now, sessionmaker=sm) == 0
        finally:
            await flags.set_flag(touches.HYGIENE_FLAG, False)
    _run(scenario_on)
