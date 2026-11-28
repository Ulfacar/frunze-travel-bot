"""Автозакрытие автозадач «позвонить», когда менеджер уже написал клиенту.

Зачем (замер 28.11.2026): бот создаёт 60–100 задач «позвонить» в день — по ночной
заявке (`calendar_brief`) и касания 1/3/6 (`touches`). Менеджеры отвечают клиентам с
телефона в WhatsApp, ответ попадает в нашу базу (`manager_sync`, sender='manager'), а
задача остаётся висеть: за всё время выполнена одна из 4723, завал закрыли вручную
28.11. Без автозакрытия он вырастет снова за пару недель.

Правило одно и намеренно узкое: задачу, которую создал БОТ, закрываем как выполненную,
если ПОСЛЕ её создания менеджер написал этому клиенту. Цель задачи — связаться с
клиентом — достигнута, кто бы из менеджеров это ни сделал.

Чего НЕ делаем:
* задачи, поставленные человеком, не трогаем — у них может быть другая цель
  («позвонить после посольства»), и одно сообщение её не закрывает;
* если клиент написал сам, а менеджер ещё нет, задачу не трогаем — клиенту нужен ответ;
* клиенту ничего не уходит.

Тумблер `task_autoclose_on_reply_enabled`, дефолт OFF. Закрытие идёт через
`CalendarTaskService.complete` — у задачи остаётся событие с actor=ACTOR.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.config import settings

log = logging.getLogger(__name__)

FLAG = "task_autoclose_on_reply_enabled"
ACTOR = "system:autoclose_manager_replied"
ACTIVE = ("planned", "rescheduled")
BATCH_LIMIT = 500
UNSENT = ("failed", "pending")   # реплика не ушла клиенту — контакта не было


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def select_answered(tasks: list, last_manager_message: dict[str, datetime]) -> list:
    """Задачи, по которым менеджер написал клиенту ПОСЛЕ создания задачи.

    `tasks` — объекты с user_id, created_at, created_by, kind, status.
    `last_manager_message` — user_id → время последней реплики менеджера.
    """
    out = []
    for t in tasks:
        if (getattr(t, "created_by", "") != "bot" or getattr(t, "kind", "") != "call"
                or getattr(t, "status", "") not in ACTIVE):
            continue
        uid = (getattr(t, "user_id", "") or "").strip()
        replied = _aware(last_manager_message.get(uid)) if uid else None
        created = _aware(getattr(t, "created_at", None))
        if replied is not None and created is not None and replied > created:
            out.append(t)
    return out


async def run(*, sessionmaker=None) -> int:
    """Фоновая задача планировщика. Возвращает число закрытых задач.

    Ревью 28.11 (Claude, без кросс-вендора), учтено:
    * условие «менеджер ответил после создания задачи» — в SQL (EXISTS) ДО лимита:
      иначе окно навсегда занимали бы старые неотвеченные задачи;
    * считается только реплика, которая ушла: `failed` и `pending` не закрывают задачу
      (мёртвый канал — менеджер «ответил», а клиент ничего не получил);
    * строки берутся под `FOR UPDATE SKIP LOCKED` (Postgres; SQLite игнорирует), статус
      перепроверяется — ручное действие менеджера в ту же секунду не перезаписывается;
    * сбой одной задачи не откатывает остальные.
    """
    from app.core import flags
    if not await flags.get_flag(FLAG, settings.task_autoclose_on_reply_enabled):
        return 0
    from sqlalchemy import and_, exists, select
    from app.domain.calendar_tasks import CalendarTaskService
    from app.domain.models import CalendarTask
    from app.integrations.crm.db import ConvMessage, Conversation
    if sessionmaker is None:
        from app.integrations.crm.db import get_sessionmaker
        sessionmaker = get_sessionmaker()
    replied = exists().where(and_(
        Conversation.user_id == CalendarTask.user_id,
        ConvMessage.conversation_id == Conversation.id,
        ConvMessage.sender == "manager",
        ConvMessage.status.notin_(UNSENT),
        ConvMessage.created_at > CalendarTask.created_at))
    closed = 0
    async with sessionmaker() as session:
        ids = (await session.scalars(select(CalendarTask.id).where(
            CalendarTask.status.in_(ACTIVE), CalendarTask.created_by == "bot",
            CalendarTask.kind == "call", CalendarTask.user_id != "", replied)
            .order_by(CalendarTask.id.desc()).limit(BATCH_LIMIT))).all()
    for task_id in ids:
        try:
            async with sessionmaker() as session:
                task = (await session.scalars(select(CalendarTask).where(
                    CalendarTask.id == task_id).with_for_update(skip_locked=True))).first()
                if task is None or task.status not in ACTIVE:
                    continue
                await CalendarTaskService.complete(session, task, actor=ACTOR)
                await session.commit()
                closed += 1
        except Exception:  # noqa: BLE001 — одна задача не должна держать остальные
            log.warning("task autoclose failed task_id=%s", task_id, exc_info=True)
    if closed:
        log.info("task autoclose: closed=%d (manager replied)", closed)
    return closed
