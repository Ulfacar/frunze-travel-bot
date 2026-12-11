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

ACTIVE = ("planned", "rescheduled")
STACKED_ACTOR = "system:touch_superseded"          # = touches.SUPERSEDE_ACTOR
STALE_ACTOR = "system:cleanup_stale_2026-12"
OUR_ACTORS = (STACKED_ACTOR, STALE_ACTOR)


async def plan(sessionmaker, *, stale_days: int | None, today) -> dict:
    """Что будет отменено. Только чтение."""
    from sqlalchemy import select
    from app.domain.models import CalendarTask

    async with sessionmaker() as session:
        rows = (await session.execute(
            select(CalendarTask.id, CalendarTask.user_id, CalendarTask.manager_id,
                   CalendarTask.comment, CalendarTask.scheduled_date, CalendarTask.status)
            .where(CalendarTask.created_by == "bot", CalendarTask.status.in_(ACTIVE))
            .order_by(CalendarTask.id))).all()

    newest: dict[str, int] = {}
    for r in rows:
        if r.user_id and (r.comment or "").startswith("Касание "):
            newest[r.user_id] = max(newest.get(r.user_id, 0), r.id)

    stacked, stale = [], []
    cutoff = today - timedelta(days=stale_days) if stale_days else None
    for r in rows:
        item = {"id": r.id, "manager": r.manager_id, "status": r.status,
                "date": r.scheduled_date.isoformat() if r.scheduled_date else None}
        is_touch = (r.comment or "").startswith("Касание ")
        if is_touch and r.user_id and r.id != newest[r.user_id]:
            stacked.append(item)
        elif cutoff is not None and r.scheduled_date and r.scheduled_date < cutoff:
            stale.append(item)
    open_by_manager = Counter(r.manager_id for r in rows)
    return {"open_bot_tasks": len(rows), "open_by_manager": dict(open_by_manager),
            "stacked": stacked, "stale": stale}


def report(p: dict) -> str:
    gone = Counter(x["manager"] for x in p["stacked"] + p["stale"])
    lines = [f"Открытых задач бота: {p['open_bot_tasks']}",
             f"Отменить: {len(p['stacked'])} лишних касаний (у клиента остаётся самое новое)"
             + (f" + {len(p['stale'])} старых задач бота" if p["stale"] else ""),
             "По менеджерам (было → станет):"]
    for m, n in sorted(p["open_by_manager"].items(), key=lambda kv: -kv[1]):
        lines.append(f"  {m}: {n} → {n - gone.get(m, 0)}")
    return "\n".join(lines)


async def apply(sessionmaker, p: dict, backup_dir: pathlib.Path) -> pathlib.Path:
    """Бэкап, затем отмена. Бэкап пишется ДО первой записи в базу."""
    from sqlalchemy import select
    from app.domain.calendar_tasks import CalendarTaskService
    from app.domain.models import CalendarTask

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    path = backup_dir / f"cleanup-touches-{stamp}.json"
    todo = [(x, STACKED_ACTOR) for x in p["stacked"]] + [(x, STALE_ACTOR) for x in p["stale"]]
    path.write_text(json.dumps({"made_at": stamp, "tasks": [
        dict(x, actor=a) for x, a in todo]}, ensure_ascii=False, indent=1), encoding="utf-8")
    done = 0
    async with sessionmaker() as session:
        for item, actor in todo:
            task = await session.scalar(select(CalendarTask).where(CalendarTask.id == item["id"]))
            # Задачу могли закрыть между показом и записью — не трогаем.
            if task is None or task.status not in ACTIVE or task.created_by != "bot":
                continue
            await CalendarTaskService.cancel(session, task, actor=actor)
            done += 1
        await session.commit()
    print(f"Отменено: {done} из {len(todo)}. Бэкап: {path}")
    return path


async def restore(sessionmaker, path: pathlib.Path) -> int:
    """Вернуть задачи из бэкапа, отменённые этим скриптом (по последнему событию)."""
    from sqlalchemy import select
    from app.domain.calendar_tasks import _log_event
    from app.domain.models import CalendarTask, CalendarTaskEvent

    data = json.loads(path.read_text(encoding="utf-8"))
    back = 0
    async with sessionmaker() as session:
        for item in data["tasks"]:
            task = await session.scalar(select(CalendarTask).where(CalendarTask.id == item["id"]))
            if task is None or task.status != "cancelled":
                continue
            last = await session.scalar(
                select(CalendarTaskEvent.actor).where(CalendarTaskEvent.task_id == task.id,
                                                      CalendarTaskEvent.event == "cancelled")
                .order_by(CalendarTaskEvent.id.desc()).limit(1))
            if last not in OUR_ACTORS:
                continue
            task.status, task.cancelled_at = item["status"], None
            await session.flush()
            await _log_event(session, task, "restored", actor="system:cleanup_restore",
                             from_status="cancelled", to_status=item["status"])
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
    await apply(sm, p, pathlib.Path(args.backup_dir))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
