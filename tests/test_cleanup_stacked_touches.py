"""Разовая чистка завала автозадач (scripts/cleanup_stacked_touches.py), 11.12.2026.

Синтетика: клиенты getvisa:99670077xxxx.
"""
import importlib.util
import json
from datetime import date
from pathlib import Path

from sqlalchemy import select

from app.core import touches
from app.domain.models import CalendarTask
from tests.test_touches_sim_fixes import _run, _task

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "cleanup_stacked_touches", ROOT / "scripts/cleanup_stacked_touches.py")
cst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cst)

TODAY = date(2026, 12, 11)
A, B = "getvisa:996700770101", "getvisa:996700770102"


async def _seed(sm):
    ids = {}
    ids["a1"] = await _task(sm, uid=A, comment="Касание 1 — клиент молчит", when=date(2026, 11, 20),
                            manager="medina")
    ids["a2"] = await _task(sm, uid=A, comment="Касание 2 — клиент молчит", when=date(2026, 11, 25),
                            manager="medina")
    ids["a3"] = await _task(sm, uid=A, comment="Касание 3 — клиент молчит", when=date(2026, 12, 10),
                            manager="medina")
    ids["b1"] = await _task(sm, uid=B, comment="Касание 1 — клиент молчит", when=date(2026, 12, 10),
                            manager="eliza")
    ids["night"] = await _task(sm, uid=B, comment="Автозадача: перезвонить по ночной заявке",
                               when=date(2026, 11, 1), manager="eliza")
    ids["human"] = await _task(sm, uid=A, by="medina", comment="позвонить", when=date(2026, 11, 1),
                               manager="medina")
    ids["done"] = await _task(sm, uid=A, comment="Касание 1 — клиент молчит", when=date(2026, 11, 1),
                              manager="medina", status="completed")
    return ids


async def _statuses(sm):
    async with sm() as s:
        return dict((await s.execute(select(CalendarTask.id, CalendarTask.status))).all())


def test_show_changes_nothing_and_counts_stacked_only():
    async def scenario(sm):
        ids = await _seed(sm)
        before = await _statuses(sm)
        p = await cst.plan(sm, stale_days=None, today=TODAY)
        assert sorted(x["id"] for x in p["stacked"]) == [ids["a1"], ids["a2"]]
        assert p["stale"] == []
        assert await _statuses(sm) == before
        text = cst.report(p)
        assert "medina: 3 → 1" in text and "eliza: 2 → 2" in text
    _run(scenario)


def test_apply_keeps_newest_touch_and_people_tasks(tmp_path):
    async def scenario(sm):
        ids = await _seed(sm)
        backup = await cst.apply(sm, stale_days=None, today=TODAY, backup_dir=tmp_path)
        st = await _statuses(sm)
        assert st[ids["a1"]] == st[ids["a2"]] == "cancelled"
        assert st[ids["a3"]] == st[ids["b1"]] == st[ids["night"]] == "planned"
        assert st[ids["human"]] == "planned" and st[ids["done"]] == "completed"
        assert len(json.loads(backup.read_text(encoding="utf-8"))["tasks"]) == 2
        # снятые касания считаются сделанными: следующее не начнётся с первого
        done, _, _ = await touches._counts(sm, TODAY)
        assert done[A] == 4                         # 3 касания + сделанное ранее
    _run(scenario)


def test_stale_days_cancels_old_bot_tasks_but_never_people():
    async def scenario(sm):
        ids = await _seed(sm)
        p = await cst.plan(sm, stale_days=14, today=TODAY)
        assert sorted(x["id"] for x in p["stale"]) == [ids["night"]]   # 01.11 < 27.11
        assert ids["human"] not in [x["id"] for x in p["stale"]]
    _run(scenario)


def test_restore_reopens_only_what_the_script_cancelled(tmp_path):
    async def scenario(sm):
        ids = await _seed(sm)
        backup = await cst.apply(sm, stale_days=14, today=TODAY, backup_dir=tmp_path)
        assert await cst.restore(sm, backup) == 3
        st = await _statuses(sm)
        assert st[ids["a1"]] == st[ids["a2"]] == st[ids["night"]] == "planned"
    _run(scenario)


def test_task_closed_between_show_and_apply_is_left_alone(tmp_path):
    async def scenario(sm):
        ids = await _seed(sm)
        p = await cst.plan(sm, stale_days=None, today=TODAY)
        async with sm() as s:
            t = await s.get(CalendarTask, ids["a1"])
            t.status = "completed"
            await s.commit()
        await cst.apply(sm, stale_days=None, today=TODAY, backup_dir=tmp_path)
        st = await _statuses(sm)
        assert st[ids["a1"]] == "completed" and st[ids["a2"]] == "cancelled"
    _run(scenario)


# --- ревью Codex 11.12: гонки, откат, бэкап -------------------------------------------

def test_task_rescheduled_after_show_is_not_cancelled_as_stale(tmp_path):
    """Показ устарел: менеджер перенёс задачу на будущее — запись пересчитывает отбор."""
    async def scenario(sm):
        ids = await _seed(sm)
        p = await cst.plan(sm, stale_days=14, today=TODAY)
        assert ids["night"] in [x["id"] for x in p["stale"]]
        async with sm() as s:
            t = await s.get(CalendarTask, ids["night"])
            t.scheduled_date, t.status = date(2026, 12, 20), "rescheduled"
            await s.commit()
        await cst.apply(sm, stale_days=14, today=TODAY, backup_dir=tmp_path)
        assert (await _statuses(sm))[ids["night"]] == "rescheduled"
    _run(scenario)


def test_restore_skips_tasks_cancelled_by_someone_else_or_touched_later(tmp_path):
    from app.domain.calendar_tasks import CalendarTaskService, _log_event

    async def scenario(sm):
        ids = await _seed(sm)
        backup = await cst.apply(sm, stale_days=14, today=TODAY, backup_dir=tmp_path)
        async with sm() as s:                        # после отмены с задачей что-то делали
            t = await s.get(CalendarTask, ids["a1"])
            await _log_event(s, t, "reassigned", actor="admin")
            await s.commit()
        other = await _task(sm, uid=A, comment="Касание 1 — клиент молчит", manager="medina")
        async with sm() as s:                        # чужая отмена, тем же actor
            t = await s.get(CalendarTask, other)
            await CalendarTaskService.cancel(s, t, actor=cst.STACKED_ACTOR)
            await s.commit()
        data = json.loads(backup.read_text(encoding="utf-8"))
        data["tasks"].append({"id": other, "manager": "medina", "status": "planned", "date": None})
        backup.write_text(json.dumps(data), encoding="utf-8")
        assert await cst.restore(sm, backup) == 2        # a2 и night; a1 и чужая — нет
        st = await _statuses(sm)
        assert st[ids["a1"]] == "cancelled" and st[other] == "cancelled"
        assert st[ids["a2"]] == st[ids["night"]] == "planned"
    _run(scenario)


def test_restore_returns_the_actual_previous_status(tmp_path):
    async def scenario(sm):
        ids = await _seed(sm)
        async with sm() as s:
            t = await s.get(CalendarTask, ids["a1"])
            t.status = "rescheduled"
            await s.commit()
        backup = await cst.apply(sm, stale_days=None, today=TODAY, backup_dir=tmp_path)
        await cst.restore(sm, backup)
        assert (await _statuses(sm))[ids["a1"]] == "rescheduled"
    _run(scenario)


def test_two_runs_never_share_a_backup_file(tmp_path):
    async def scenario(sm):
        await _seed(sm)
        b1 = await cst.apply(sm, stale_days=None, today=TODAY, backup_dir=tmp_path)
        b2 = await cst.apply(sm, stale_days=None, today=TODAY, backup_dir=tmp_path)
        assert b1 != b2 and len(json.loads(b1.read_text(encoding="utf-8"))["tasks"]) == 2
    _run(scenario)
