"""Еженедельная проверка использования CRM; только владельцу, флаг по умолчанию OFF."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.config import settings
from app.domain.models import CalendarTask, CalendarTaskEvent, ServiceCase, ServicePayment
from app.integrations.crm.db import AuditLog, Conversation, ConvMessage

log = logging.getLogger("usage_report")
BISHKEK = timezone(timedelta(hours=6))
_PANEL_KEYS = ("panel-send:", "crm-send:", "file:")
_SENT_STATUSES = ("sent", "delivered", "read")
_MATCH_WINDOW = timedelta(minutes=5)
_FILE_PREFIX = "📎 "  # router.FILE_MESSAGE_PREFIX; не импортируем HTTP-роутер в джобу


def _utc(now: datetime) -> datetime:
    return (now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now).astimezone(timezone.utc)


def _human(column):
    actor = func.lower(func.trim(column))
    return (actor != "", actor != "bot", ~actor.startswith("system"))


def _panel_sends(messages, audits):
    # router.send_message пишет audit send даже при ошибке (в send_once — ДО отправки).
    # А WhatsApp echo в main.py тоже пишет manager/status=sent. Поэтому считаем
    # успешные messages с ключом панели; legacy без ключа — только с send-аудитом
    # того же диалога/текста в пределах 5 минут. Один аудит подтверждает одну строку,
    # с ключом панели в приоритете, затем ближайшую по времени: echo/повтор аудита
    # не должны удваивать счётчик.
    # Неуспешные попытки тоже участвуют в сопоставлении, но НЕ в счётчике: иначе
    # их аудит мог бы ошибочно подтвердить похожее внешнее сообщение.
    # Прямой связи message→actor нет: legacy-сопоставление приблизительное; без
    # однозначного автора показываем «неизвестно», не текущего владельца диалога.
    by_user = defaultdict(list)
    for msg in messages:
        if not (msg.idempotency_key or "").startswith("wappi:"):
            by_user[msg.user_id].append(msg)
    matched = defaultdict(set)
    for audit in audits:
        candidates = []
        for msg in by_user[audit.user_id]:
            if audit.action == "send":
                same_text = audit.detail == (msg.text or "")[:120]
            else:
                # send_file detail = filename + size + outcome; message = 📎 filename.
                same_text = ((msg.text or "").startswith(_FILE_PREFIX)
                             and audit.detail.startswith(msg.text[len(_FILE_PREFIX):] + " "))
            distance = abs(_utc(audit.created_at) - _utc(msg.created_at))
            if same_text and distance <= _MATCH_WINDOW:
                candidates.append((not (msg.idempotency_key or "").startswith(_PANEL_KEYS),
                                   distance, msg.id, msg))
        if candidates:
            msg = min(candidates, key=lambda row: row[:3])[3]
            matched[msg.id].add(audit.manager.strip().lower())
    return [(msg, next(iter(matched[msg.id])) if len(matched[msg.id]) == 1 else "неизвестно")
            for msg in messages
            if msg.status in _SENT_STATUSES
            and ((msg.idempotency_key or "").startswith(_PANEL_KEYS) or msg.id in matched)]


async def collect(sessionmaker, now) -> dict:
    """Окна полуоткрытые, UTC; просрочка — текущий остаток по дате Бишкека."""
    now = _utc(now)
    start = now - timedelta(days=7)
    previous_start = start - timedelta(days=7)
    periods = [{}, {}]
    managers = [defaultdict(lambda: {"panel_messages": 0, "human_completions": 0})
                for _ in periods]
    async with sessionmaker() as session:
        messages = (await session.execute(select(
            ConvMessage.id, ConvMessage.text, ConvMessage.status, ConvMessage.idempotency_key,
            ConvMessage.created_at, Conversation.user_id,
        ).join(Conversation, Conversation.id == ConvMessage.conversation_id).where(
            ConvMessage.sender == "manager",
            ConvMessage.created_at >= previous_start, ConvMessage.created_at < now,
        ))).all()
        audits = (await session.scalars(select(AuditLog).where(
            AuditLog.action.in_(("send", "send_file")), *_human(AuditLog.manager),
            AuditLog.created_at >= previous_start - _MATCH_WINDOW,
            AuditLog.created_at < now + _MATCH_WINDOW,
        ))).all()
        for msg, actor in _panel_sends(messages, audits):
            index = 0 if _utc(msg.created_at) >= start else 1
            managers[index][actor]["panel_messages"] += 1

        for index, (lower, upper) in enumerate(((start, now), (previous_start, start))):
            row = periods[index]
            for key, model, stamp, conditions in (
                ("manager_messages", ConvMessage, ConvMessage.created_at, (ConvMessage.sender == "manager",)),
                ("service_cases", ServiceCase, ServiceCase.created_at, ()),
                ("service_payments", ServicePayment, ServicePayment.recorded_at, ()),
                ("outcomes", AuditLog, AuditLog.created_at, (AuditLog.action == "outcome", *_human(AuditLog.manager))),
            ):
                row[key] = await session.scalar(select(func.count()).select_from(model).where(
                    stamp >= lower, stamp < upper, *conditions))
            completions = (await session.execute(select(
                func.lower(func.trim(CalendarTaskEvent.actor)), func.count(),
            ).where(
                CalendarTaskEvent.event == "completed", *_human(CalendarTaskEvent.actor),
                CalendarTaskEvent.created_at >= lower, CalendarTaskEvent.created_at < upper,
            ).group_by(func.lower(func.trim(CalendarTaskEvent.actor))))).all()
            for actor, count in completions:
                managers[index][actor]["human_completions"] = count
            for key in ("panel_messages", "human_completions"):
                row[key] = sum(actor[key] for actor in managers[index].values())

        overdue = await session.scalar(select(func.count()).select_from(CalendarTask).where(
            CalendarTask.status.in_(("planned", "rescheduled")),
            CalendarTask.scheduled_date < now.astimezone(BISHKEK).date(),
        ))
    actors = set(managers[0]) | set(managers[1])
    top = sorted(actors, key=lambda actor: (
        -sum(managers[0][actor].values()), -sum(managers[1][actor].values()), actor,
    ))[:8]
    return {"start": start, "end": now, "current": periods[0], "previous": periods[1],
            "overdue_tasks": overdue,
            "managers": [{"actor": actor, "current": dict(managers[0][actor]),
                          "previous": dict(managers[1][actor])} for actor in top]}


def render(data) -> str:
    current, previous = data["current"], data["previous"]
    lines = ["CRM за 7 дней · " + data["end"].astimezone(BISHKEK).strftime("%d.%m.%Y"),
             "В скобках — предыдущие 7 дней."]
    for key, label in (("panel_messages", "Сообщений из панели"),
                       ("manager_messages", "Всех сообщений менеджеров"),
                       ("human_completions", "Задач завершено людьми"),
                       ("service_cases", "Услуг создано"),
                       ("service_payments", "Записей платежей"),
                       ("outcomes", "Исходов отмечено людьми")):
        lines.append(f"{label}: {current[key]} ({previous[key]})")
    # Исторический остаток не восстанавливаем из сегодняшнего статуса задач.
    lines.append(f"Открытых просроченных задач сейчас: {data['overdue_tasks']}")
    if data["managers"]:
        lines.append("По менеджерам: сообщения из панели / выполненные задачи (до 8)")
        for row in data["managers"]:
            c, p = row["current"], row["previous"]
            actor = " ".join(row["actor"].split())[:64]
            lines.append(f"{actor}: {c['panel_messages']} ({p['panel_messages']}) / "
                         f"{c['human_completions']} ({p['human_completions']})")
    total, panel = current["manager_messages"], current["panel_messages"]
    if total > panel:
        lines.append(f"Работа идёт мимо панели: из {total} сообщений из панели — {panel}.")
    elif total:
        lines.append(f"Переписка идёт через панель: {panel} из {total} сообщений.")
    else:
        lines.append("За неделю сообщений менеджеров нет.")
    return "\n".join(lines)


async def run(now=None, *, sessionmaker=None):
    """Последовательный scheduler; sent-флаг в БД, как у morning/calendar_brief."""
    try:
        from app.core import flags, ops_alert
        from app.core.calendar_brief import _token

        if not await flags.get_flag("usage_report_enabled", settings.usage_report_enabled):
            return
        now = _utc(now if now is not None else datetime.now(timezone.utc))
        local = now.astimezone(BISHKEK)
        if local.weekday() != 0 or not 9 <= local.hour < 12:
            return
        # Не фильтруем список: пустой первый id НЕ делает следующего адресата владельцем.
        owner = str(settings.ops_alert_chat_ids[0]).strip() if settings.ops_alert_chat_ids else ""
        token = _token()
        if not owner or not token:
            return
        year, week, _ = local.isocalendar()
        sent_key = f"usage_report_sent_{year}W{week:02d}"
        if await flags.get_flag(sent_key, False):
            return
        if sessionmaker is None:
            from app.integrations.crm.db import get_sessionmaker
            sessionmaker = get_sessionmaker()
        data = await collect(sessionmaker, now)
        if await ops_alert._push(token, owner, render(data)):
            await flags.set_flag(sent_key, True)
    except Exception:  # noqa: BLE001 — отчёт не должен ронять scheduler
        log.warning("usage report failed", exc_info=True)
