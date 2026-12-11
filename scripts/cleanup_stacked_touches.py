#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Разовая чистка завала автозадач в календаре.

ПИШЕТ В БОЕВЫЕ ДАННЫЕ. По умолчанию только показывает: нужен явный `--apply`.

Зачем (замер прода 11.12.2026). На «Сегодня» висела 921 открытая задача, все поставлены
ботом: касания 1/2/3 и «перезвонить по ночной заявке». 907 просрочены, 338 старше двух
недель. 921 задача приходилась на 511 клиентов: у 252 клиентов висело 2–4 касания
разом — «Касание 1» никто не сделал, а сверху легли «2» и «3». У Медины 394 задачи,
у Элизы 435. Таким списком пользоваться нельзя, а CRM отдаём людям в работу.

Что делает:
* `stacked` (всегда): у клиента несколько открытых касаний бота — остаётся самое
  новое, прежние отменяются с тем же actor, что и тумблер `touch_supersede_enabled`
  (`system:touch_superseded`): для нумерации касаний они считаются сделанными, и
  следующее касание не начнётся заново с первого.
* `--stale-days N` (по желанию): открытые задачи БОТА (касания и ночные автозадачи),
  стоящие на дату старше N дней назад, отменяются с actor `system:cleanup_stale_2026-12`.

Задачи, поставленные людьми, не трогаются никогда. Клиенту ничего не уходит.

Запуск в боевом контейнере (скрипты в образ не копируются — кладём руками):

    scp scripts/cleanup_stacked_touches.py frunze:/root/
    ssh frunze 'docker cp /root/cleanup_stacked_touches.py frunze-travel-app-1:/tmp/cst.py'
    ssh frunze 'docker exec -e PYTHONPATH=/app frunze-travel-app-1 python /tmp/cst.py'                 # показ
    ssh frunze 'docker exec -e PYTHONPATH=/app frunze-travel-app-1 python /tmp/cst.py --apply --backup-dir /tmp'

Сразу после `--apply` забрать бэкап из контейнера (`docker cp ...:/tmp/cleanup-touches-*.json
/root/backups/`), иначе ближайший деплой пересоздаст файловую систему вместе с ним.
Откат: `--restore <файл>` — задачи из бэкапа, отменённые ЭТИМ скриптом, снова открываются.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
import secrets

ACTIVE = ("planned", "rescheduled")
STACKED_ACTOR = "system:touch_superseded"          # = touches.SUPERSEDE_ACTOR
STALE_ACTOR = "system:cleanup_stale_2026-12"
OUR_ACTORS = (STACKED_ACTOR, STALE_ACTOR)
# Сознательно принятое ограничение (ревью Codex 11.12, P2): касание, снятое по давности,
# считается сделанным (`_counts`), иначе бот поставил бы «Касание 1» заново — он трогает
# клиентов, молчащих до touch_max_age_days=30, и завал вернулся бы на следующем прогоне.
# Цена: если ПОСЛЕ чистки клиенту поставят «Слился», а потом он вернётся и снова замолчит,
# новой цепочки касаний у него не будет (гигиена сбрасывает только открытые касания).
# Исходы люди ставят ~6 в месяц — случай редкий; менеджер может поставить задачу руками.


def _select(rows, *, stale_days, today):
    """Отбор кандидатов по текущему состоянию строк — один для показа и для записи."""
    newest: dict[str, int] = {}
    for r in rows:
        if r.user_id and (r.comment or "").startswith("Касание "):
            newest[r.user_id] = max(newest.get(r.user_id, 0), r.id)
    cutoff = today - timedelta(days=stale_days) if stale_days else None
    stacked, stale = [], []
    for r in rows:
        if (r.comment or "").startswith("Касание ") and r.user_id and r.id != newest[r.user_id]:
            stacked.append(r)
        elif cutoff is not None and r.scheduled_date and r.scheduled_date < cutoff:
            stale.append(r)
    return stacked, stale


def _query(lock: bool):
    from sqlalchemy import select
    from app.domain.models import CalendarTask
    q = (select(CalendarTask)
         .where(CalendarTask.created_by == "bot", CalendarTask.status.in_(ACTIVE))
         .order_by(CalendarTask.id))
    return q.with_for_update() if lock else q


def _item(t):
    return {"id": t.id, "manager": t.manager_id, "status": t.status,
            "date": t.scheduled_date.isoformat() if t.scheduled_date else None}


async def plan(sessionmaker, *, stale_days: int | None, today) -> dict:
    """Что будет отменено. Только чтение."""
    async with sessionmaker() as session:
        rows = (await session.scalars(_query(lock=False))).all()
    stacked, stale = _select(rows, stale_days=stale_days, today=today)
    return {"open_bot_tasks": len(rows), "open_by_manager": dict(Counter(r.manager_id for r in rows)),
            "stacked": [_item(t) for t in stacked], "stale": [_item(t) for t in stale]}


def report(p: dict) -> str:
    gone = Counter(x["manager"] for x in p["stacked"] + p["stale"])
    lines = [f"Открытых задач бота: {p['open_bot_tasks']}",
             f"Отменить: {len(p['stacked'])} лишних касаний (у клиента остаётся самое новое)"
             + (f" + {len(p['stale'])} старых задач бота" if p["stale"] else ""),
             "По менеджерам (было → станет):"]
    for m, n in sorted(p["open_by_manager"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  {m}: {n} → {n - gone.get(m, 0)}")
    return "\n".join(lines)


async def apply(sessionmaker, *, stale_days: int | None, today,
                backup_dir: pathlib.Path) -> pathlib.Path:
    """Отбор заново под блокировкой строк, бэкап, отмена — в одной транзакции.

    Показ мог устареть (менеджер перенёс или закрыл задачу), поэтому кандидаты
    пересчитываются по строкам, заблокированным `FOR UPDATE` (ревью Codex 11.12, P1).
    Каждая отмена помечена номером запуска: откат трогает только свои отмены.
    """
    from app.domain.calendar_tasks import _log_event, _now

    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(4)
    path = backup_dir / f"cleanup-touches-{run_id}.json"
    async with sessionmaker() as session:
        rows = (await session.scalars(_query(lock=True))).all()
        stacked, stale = _select(rows, stale_days=stale_days, today=today)
        todo = [(t, STACKED_ACTOR) for t in stacked] + [(t, STALE_ACTOR) for t in stale]
        # Бэкап — до первой записи, с фактическим состоянием и номером запуска.
        with path.open("x", encoding="utf-8") as fh:
            json.dump({"run_id": run_id, "tasks": [dict(_item(t), actor=a) for t, a in todo]},
                      fh, ensure_ascii=False, indent=1)
        for task, actor in todo:
            prev = task.status
            task.status, task.cancelled_at = "cancelled", _now()
            await session.flush()
            await _log_event(session, task, "cancelled", actor=actor, from_status=prev,
                             to_status="cancelled", detail=f"cleanup_run={run_id}")
        await session.commit()
    print(f"Отменено: {len(todo)}. Запуск {run_id}. Бэкап: {path}")
    return path


async def restore(sessionmaker, path: pathlib.Path) -> int:
    """Вернуть задачи, отменённые ЭТИМ запуском, если после отмены с ними ничего не было."""
    from sqlalchemy import select
    from app.domain.calendar_tasks import _log_event
    from app.domain.models import CalendarTask, CalendarTaskEvent

    data = json.loads(path.read_text(encoding="utf-8"))
    mark = f"cleanup_run={data['run_id']}"
    back = 0
    async with sessionmaker() as session:
        for item in data["tasks"]:
            task = await session.scalar(select(CalendarTask).where(
                CalendarTask.id == item["id"]).with_for_update())
            if task is None or task.status != "cancelled":
                continue
            last = (await session.execute(
                select(CalendarTaskEvent.event, CalendarTaskEvent.detail)
                .where(CalendarTaskEvent.task_id == task.id)
                .order_by(CalendarTaskEvent.id.desc()).limit(1))).first()
            if last is None or last.event != "cancelled" or last.detail != mark:
                continue                    # отменил не этот запуск или после были события
            task.status, task.cancelled_at = item["status"], None
            await session.flush()
            await _log_event(session, task, "restored", actor="system:cleanup_restore",
                             from_status="cancelled", to_status=item["status"], detail=mark)
            back += 1
        await session.commit()
    print(f"Возвращено: {back} из {len(data['tasks'])}")
    return back


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="записать (иначе только показ)")
    ap.add_argument("--stale-days", type=int, default=None,
                    help="ещё отменить задачи бота, стоящие на дату старше N дней назад")
    ap.add_argument("--backup-dir", default="/tmp")
    ap.add_argument("--restore", default=None, help="вернуть задачи из файла бэкапа")
    args = ap.parse_args(argv)
    if args.stale_days is not None and args.stale_days < 1:
        ap.error("--stale-days должно быть ≥ 1")

    from app.domain.calendar_tasks import bishkek_today
    from app.integrations.crm.db import get_sessionmaker
    sm = get_sessionmaker()
    if args.restore:
        await restore(sm, pathlib.Path(args.restore))
        return 0
    p = await plan(sm, stale_days=args.stale_days, today=bishkek_today())
    print(report(p))
    if not args.apply:
        print("\nПОКАЗ: ничего не записано. Для записи — --apply.")
        return 0
    await apply(sm, stale_days=args.stale_days, today=bishkek_today(),
                backup_dir=pathlib.Path(args.backup_dir))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
