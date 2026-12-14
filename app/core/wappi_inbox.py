"""Сторож входящих Wappi, шаг 1: потеря клиентского сообщения не бывает молчаливой.

Карточка: ai/tasks/2026-12-14-wappi-inbox.md (ревью проекта Codex — APPROVE rev4).

При включённом `wappi_inbox_enabled`:
  1. вебхук ДО разбора пишет всю пачку клиентских событий одной транзакцией в
     `inbox_events` (`intake`); дубль id того же бота отсекается уникальным индексом;
  2. после обработки событие получает явный исход (`finish`): `dispatched` (handle
     вернулся — это НЕ «обработано», ход может выполниться позже) или `error`;
  3. сторож (`watch_once`, свой цикл раз в 2 мин) ищет события старше 10 минут без
     доставленного ответа и шлёт владельцу сводку; не доставилась — долг остаётся.

Повторной обработки НЕТ: без связи «событие → исходящее» повтор мог бы дать клиенту
второй ответ. Тело сообщения и сырой payload здесь не хранятся и не логируются.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, exists, or_, select, text, update

log = logging.getLogger(__name__)

PROVIDER = "wappi"
WATCH_SECONDS = 120
ALERT_AFTER = timedelta(minutes=10)
PURGE_AFTER = timedelta(days=30)
WATCH_BATCH = 500
# Доказательство ответа: только реально отправленное (rev3 п.1). pending/failed/пустой
# статус/пустой id доказательством не являются ни у бота, ни у менеджера.
PROOF_SENDERS = ("bot", "manager")
PROOF_STATUSES = ("sent", "delivered", "read")
OPEN_STATUSES = ("received", "dispatched", "error")

DUPLICATE = object()   # маркер «событие уже было» в результате intake

_task: asyncio.Task | None = None


class IntakeError(Exception):
    """Пачку не удалось надёжно записать — вебхук отвечает 503 и ничего не обрабатывает."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sm():
    from app.integrations.crm.db import get_sessionmaker
    return get_sessionmaker()


async def enabled() -> bool:
    """Тумблер. Сбой чтения = OFF: вебхук идёт прежним путём, а не падает из-за флага."""
    from app.config import settings
    from app.core import flags
    try:
        return bool(await flags.get_flag("wappi_inbox_enabled", settings.wappi_inbox_enabled))
    except Exception:  # noqa: BLE001
        log.warning("wappi inbox flag read failed; treating as OFF", exc_info=True)
        return False


def event_id(raw: dict) -> str:
    """Id события Wappi; `None`/пусто → '' (такое событие пишется без дедупа)."""
    value = raw.get("id")
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("", "none", "null") else text[:190]


def conv_key(bot_id: str, raw: dict) -> str:
    """Ключ беседы — ровно как у оркестратора: `"{bot_id}:{user_id}"`."""
    from app.channels.wappi import wappi_user_id
    return f"{bot_id}:{wappi_user_id(raw)}"[:190]


async def intake(items: list[tuple[str, dict]]) -> list:
    """Записать пачку `(bot_id, raw)` одной транзакцией.

    Возвращает по элементу на событие: id строки или `DUPLICATE`. Любой сбой —
    `IntakeError` (вызывающий отвечает 503). Исход коммита при обрыве соединения может
    быть неизвестен: тогда строки могли остаться `received` и попадут в сигнал сторожа.
    """
    if not items:
        return []
    from app.domain.models import InboxEvent
    table = InboxEvent.__table__
    try:
        async with _sm()() as session:
            dialect = session.bind.dialect.name
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as _insert
            elif dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as _insert
            else:  # pragma: no cover - прод и тесты только PG/SQLite
                raise IntakeError(f"unsupported dialect {dialect}")
            results: list = []
            for bot_id, raw in items:
                stmt = (_insert(table).values(
                    provider=PROVIDER, account_scope=str(bot_id or "")[:190],
                    external_event_id=event_id(raw), channel="whatsapp",
                    conv_key=conv_key(bot_id, raw), status="received", error_class="")
                    # received_at — часами БД (server_default now()), как и messages.created_at:
                    # одна точность и один источник времени для сравнения в стороже.
                    .on_conflict_do_nothing(
                        index_elements=["provider", "account_scope", "external_event_id"],
                        # Литерал, ровно как предикат индекса: параметр PG не сопоставит
                        # с частичным индексом в generic plan (ревью Codex 14.12).
                        index_where=text("external_event_id <> ''"))
                    .returning(table.c.id))
                row_id = (await session.execute(stmt)).scalar_one_or_none()
                results.append(DUPLICATE if row_id is None else row_id)
            await session.commit()
            return results
    except IntakeError:
        raise
    except Exception as exc:  # noqa: BLE001 — любой сбой записи = нет надёжного приёма
        log.error("wappi inbox intake failed: %s", type(exc).__name__)
        raise IntakeError(type(exc).__name__) from exc


async def finish(row_id, status: str, error_class: str = "") -> None:
    """Проставить исход. Сбой не роняет вебхук: строка останется `received` → сигнал."""
    if not isinstance(row_id, int):
        return
    from app.domain.models import InboxEvent
    values: dict = {"status": status, "error_class": (error_class or "")[:64]}
    if status == "dispatched":
        values["dispatched_at"] = _now()
    try:
        async with _sm()() as session:
            await session.execute(update(InboxEvent).where(InboxEvent.id == row_id).values(**values))
            await session.commit()
    except Exception:  # noqa: BLE001
        log.warning("wappi inbox finish failed (row=%s, status=%s)", row_id, status, exc_info=True)


def _proof_clause(InboxEvent):
    from app.integrations.crm.db import Conversation, ConvMessage
    return exists().where(and_(
        ConvMessage.conversation_id == Conversation.id,
        Conversation.user_id == InboxEvent.conv_key,
        ConvMessage.created_at >= InboxEvent.received_at,
        ConvMessage.sender.in_(PROOF_SENDERS),
        ConvMessage.status.in_(PROOF_STATUSES),
        ConvMessage.provider_msg_id != "",
    ))


def _summary(rows: list, now: datetime) -> str:
    by_bot: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for r in rows:
        by_bot[r.account_scope or "?"] = by_bot.get(r.account_scope or "?", 0) + 1
        by_status[r.status] = by_status.get(r.status, 0) + 1
    oldest = min(_aware(r.received_at) for r in rows)
    hours = (now - oldest).total_seconds() / 3600
    bots = ", ".join(f"{b} {n}" for b, n in sorted(by_bot.items()))
    statuses = ", ".join(f"{s} {n}" for s, n in sorted(by_status.items()))
    ids = ", ".join(str(r.id) for r in rows[:20]) + (" …" if len(rows) > 20 else "")
    return (f"⚠️ WhatsApp: {len(rows)} сообщ. клиентов без доставленного ответа больше 10 мин.\n"
            f"Боты: {bots}. Исходы: {statuses}. Старейшее — {hours:.1f} ч назад.\n"
            f"Строки inbox_events: {ids}. Проверьте диалоги в панели.")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def watch_once(now: datetime | None = None) -> dict:
    """Один круг сторожа. При OFF таблицу не трогает вообще."""
    if not await enabled():
        return {"skipped": "off"}
    from app.core import flags, ops_alert
    from app.domain.models import InboxEvent
    now = now or _now()
    cutoff = now - ALERT_AFTER
    proof = _proof_clause(InboxEvent)
    async with _sm()() as session:
        answered = (await session.execute(
            update(InboxEvent)
            .where(InboxEvent.provider == PROVIDER, InboxEvent.alerted_at.is_(None),
                   InboxEvent.status.in_(OPEN_STATUSES), proof)
            .values(status="answered")
            .execution_options(synchronize_session=False))).rowcount or 0
        debt = list((await session.scalars(
            select(InboxEvent)
            .where(InboxEvent.provider == PROVIDER, InboxEvent.alerted_at.is_(None),
                   InboxEvent.status.in_(OPEN_STATUSES), InboxEvent.received_at <= cutoff)
            .order_by(InboxEvent.received_at, InboxEvent.id)
            .limit(WATCH_BATCH))).all())
        purged = (await session.execute(
            delete(InboxEvent)
            .where(InboxEvent.provider == PROVIDER, InboxEvent.received_at < now - PURGE_AFTER,
                   or_(InboxEvent.status == "answered", InboxEvent.alerted_at.is_not(None)))
            .execution_options(synchronize_session=False))).rowcount or 0
        await session.commit()

    alerted = 0
    if debt and await flags.get_flag("alerts_enabled", True):
        if await ops_alert.send(_summary(debt, now), key="wappi_inbox"):
            ids = [r.id for r in debt]
            async with _sm()() as session:
                await session.execute(update(InboxEvent).where(InboxEvent.id.in_(ids))
                                      .values(alerted_at=now)
                                      .execution_options(synchronize_session=False))
                await session.commit()
            alerted = len(ids)
    result = {"answered": answered, "debt": len(debt), "alerted": alerted, "purged": purged}
    if debt or answered or purged:
        log.info("wappi inbox watch: %s", result)
    return result


async def _loop() -> None:
    while True:
        await asyncio.sleep(WATCH_SECONDS)
        try:
            await watch_once()
        except Exception:  # noqa: BLE001 — сторож не имеет права уронить приложение
            log.error("wappi inbox watch failed", exc_info=True)


def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop())


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
