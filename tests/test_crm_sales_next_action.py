"""CRM продаж: «Что сделать сейчас» (screens.md §4.2, api.md §5.7) — приоритет действий."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.crm_sales import service as S
from app.crm_sales.next_action import next_action
from app.domain.models import SalesRequest
from tests.test_crm_sales_service import ADEMI, MEDINA, ex, new, run, sm  # noqa: F401

UTC = timezone.utc


async def _sr(sm, ft):
    async with sm() as s:
        return await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == ft))


def test_priority_chain(sm):  # noqa: F811
    async def go():
        a = await new(sm)
        now = datetime.fromisoformat(a["pool_entered_at"])      # отсчёт ровно от входа в пул
        act = next_action(await _sr(sm, a["ft"]), now + timedelta(minutes=16))
        assert act["kind"] == "claim" and act["text"] == "Заберите заявку, ждёт 16 минут" and act["red"]
        assert next_action(await _sr(sm, a["ft"]), now + timedelta(minutes=15))["red"] is False
        # забрали вовремя: «15 минут» отмечено само → первый неотмеченный пункт этапа
        c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        act = next_action(await _sr(sm, a["ft"]))
        assert (act["kind"], act["text"], act["item"]) == ("checklist", "Представились, назвали заявку, по имени", 1)
        # все пункты отмечены, цель нет, контакта нет → «Назначьте время» (п. 8)
        r = c["revision"]
        for i in (1, 2, 3):
            r = (await ex(sm, ADEMI, "toggle_check", a["ft"], {"revision": r, "stage": "first_reply",
                                                                "item": i, "value": True}))["revision"]
        assert next_action(await _sr(sm, a["ft"]))["kind"] == "set_next_contact"
        # контакт назначен, цель отмечена → «Переведите на этап 2. Потребности» (п. 7)
        r = (await ex(sm, ADEMI, "set_next_contact", a["ft"], {"revision": r,
                                                              "at": (now + timedelta(hours=2)).isoformat()}))["revision"]
        r = (await ex(sm, ADEMI, "toggle_check", a["ft"], {"revision": r, "stage": "first_reply", "item": "goal",
                                                           "value": True}))["revision"]
        act = next_action(await _sr(sm, a["ft"]))
        assert (act["kind"], act["text"], act["to"]) == ("move_stage", "Переведите на этап 2. Потребности", "needs")
        # контакт просрочен важнее этапа (п. 6 выше п. 7)
        act = next_action(await _sr(sm, a["ft"]), now + timedelta(hours=3))
        assert act["kind"] == "contact_overdue" and act["red"]
        # клиент молчит — касание важнее просроченного контакта (п. 5 выше п. 6)
        r = (await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": r}))["revision"]
        act = next_action(await _sr(sm, a["ft"]), now + timedelta(days=1, hours=1))
        assert (act["kind"], act["text"], act["red"]) == ("touch", "Касание 1: новая информация", True)
        r = (await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": r, "n": 1}))["revision"]
        act = next_action(await _sr(sm, a["ft"]), now + timedelta(days=1, hours=1))
        assert (act["text"], act["red"]) == ("Касание 2: новый вариант", False)
    run(go())


def test_next_stage_closed_not_suggested(sm):  # noqa: F811
    """Цель «Бронь» достигнута, а следующий этап закрыт до договора: «Переведите» не предлагается."""
    async def go():
        a = await new(sm)
        c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        stages = S.stages("tour")
        idx = next(i for i, s in enumerate(stages) if i + 1 < len(stages) and stages[i + 1].closed)
        last_open = stages[idx]
        async with sm() as s:
            sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
            sr.sales_stage = last_open.key
            sr.checks = {last_open.key: {"items": list(range(len(last_open.checklist))), "goal": True}}
            sr.next_contact_at = datetime.now(UTC) + timedelta(days=1)
            await s.commit()
        assert c["owner"] == "ademi"
        assert next_action(await _sr(sm, a["ft"])) is None
    run(go())


def test_card_carries_next_action_and_refused_none(sm):  # noqa: F811
    async def go():
        a = await new(sm)
        async with sm() as s:
            assert (await S.card(s, ADEMI, a["ft"]))["next_action"]["kind"] == "claim"
        c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        await ex(sm, ADEMI, "refuse", a["ft"], {"revision": c["revision"], "reason": "Дорого"})
        async with sm() as s:
            assert (await S.card(s, ADEMI, a["ft"]))["next_action"] is None
    run(go())


def test_malformed_touches_ignored(sm):  # noqa: F811
    async def go():
        a = await new(sm)
        await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        async with sm() as s:
            sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
            sr.touches = [{"n": 1}, "x", 7]
            await s.commit()
        assert next_action(await _sr(sm, a["ft"]))["kind"] == "checklist"
    run(go())


def test_late_claim_skips_auto_item(sm):  # noqa: F811
    """Забрали после 15 минут: «15 минут» не отмечено и руками не отмечается — действием не предлагается."""
    async def go():
        a = await new(sm)
        async with sm() as s:
            sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
            sr.pool_entered_at = datetime.now(UTC) - timedelta(minutes=16)
            await s.commit()
        c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        assert 0 not in c["checks"]["first_reply"]["items"]
        act = next_action(await _sr(sm, a["ft"]))
        assert (act["kind"], act["item"]) == ("checklist", 1)
    run(go())


def test_malformed_checks_ignored(sm):  # noqa: F811
    async def go():
        a = await new(sm)
        await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        for bad in ([1, 2], {"first_reply": "x"}, {"first_reply": {"items": [[1]], "goal": "yes"}}):
            async with sm() as s:
                sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
                sr.checks = bad
                await s.commit()
            act = next_action(await _sr(sm, a["ft"]))
            assert act["kind"] == "checklist" and act["item"] == 1, bad
    run(go())


def test_template_named_when_stage_has_one(sm, monkeypatch):  # noqa: F811
    import dataclasses
    from app.crm_sales import funnels as FN

    async def go():
        a = await new(sm)
        await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        first = dataclasses.replace(FN.FUNNELS["tour"][0], templates=("первое сообщение",))
        monkeypatch.setitem(FN.FUNNELS, "tour", (first,) + tuple(FN.FUNNELS["tour"][1:]))
        assert next_action(await _sr(sm, a["ft"]))["template"] == "первое сообщение"
    run(go())


def test_closed_request_card_has_no_action(sm):  # noqa: F811
    async def go():
        a = await new(sm)
        async with sm() as s:
            from app.domain.models import Request
            sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
            req = await s.get(Request, sr.request_id)
            req.status, req.closed_at = "closed", datetime.now(UTC)
            await s.commit()
        async with sm() as s:
            assert (await S.card(s, ADEMI, a["ft"]))["next_action"] is None
    run(go())
