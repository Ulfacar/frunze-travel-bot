"""Закрыть устаревшие автозадачи календаря — разовая уборка перед запуском панели.

28.11.2026: 4723 запланированные задачи «позвонить», выполнена за всё время одна.
Их создаёт бот (автозадача по ночной заявке, касания 1/3/6), менеджеры в панели не
работали — завал копился с июля. Решение Алана 28.11: закрыть всё, что старше 7 дней.

По умолчанию — ПОКАЗ без записи. Запись — только с --apply:
  1) бэкап всех затронутых строк в JSON (путь печатается);
  2) отмена через CalendarTaskService.cancel — у каждой задачи событие в истории
     с actor=system:cleanup_2026-11-28; одна транзакция.

Запуск в контейнере: PYTHONPATH=/app python /tmp/cst.py [--days 7] [--apply]
"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

ACTOR = "system:cleanup_2026-11-28"


async def main(days: int, apply: bool, backup_dir: str) -> None:
    from app.admin import router as ar
    from app.domain.calendar_tasks import CalendarTaskService
    from app.domain.models import CalendarTask

    cutoff = date.today() - timedelta(days=days)
    async with ar._domain_sessionmaker()() as s:
        rows = (await s.scalars(select(CalendarTask).where(
            CalendarTask.status == "planned",
            CalendarTask.scheduled_date < cutoff).order_by(CalendarTask.id))).all()
        by_dir: dict = {}
        for t in rows:
            by_dir[t.direction] = by_dir.get(t.direction, 0) + 1
        print(f"граница: scheduled_date < {cutoff}; к закрытию: {len(rows)} {by_dir}")
        if not apply:
            print("ПОКАЗ: ничего не записано. Для записи — --apply")
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = f"{backup_dir}/calendar_tasks_cleanup_{stamp}.json"
        cols = [c.name for c in CalendarTask.__table__.columns]
        with open(path, "w", encoding="utf-8") as f:
            json.dump([{c: getattr(t, c) for c in cols} for t in rows], f,
                      ensure_ascii=False, default=str)
        print(f"бэкап: {path} ({len(rows)} строк)")
        for t in rows:
            await CalendarTaskService.cancel(s, t, actor=ACTOR)
        await s.commit()
        print(f"закрыто: {len(rows)}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--backup-dir", default="/tmp")
    a = p.parse_args()
    asyncio.run(main(a.days, a.apply, a.backup_dir))
