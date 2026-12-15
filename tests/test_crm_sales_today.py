"""CRM продаж: вкладка «Сегодня» (screens.md §2, §11 «пул красный после 15 минут»).

Сценарии идут и на SQLite (здесь), и на PG (`test_crm_sales_today_postgres.py`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.crm_sales import today as T
from app.domain.models import SalesRequest
from tests.test_crm_sales_service import ADEMI, FOUNDER, MEDINA, ex, new, run, sm, staff  # noqa: F401

UTC = timezone.utc
# 15.12.2026 12:00 по Бишкеку
NOON = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)


async def _set(sm, ft, **values):
    async with sm() as s:
        sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == ft))
        for k, v in values.items():
            setattr(sr, k, v)
        await s.commit()


async def _claimed(sm, actor, phone, **fields):
    a = await new(sm, phone=phone)
    if fields:
        a = await ex(sm, actor, "update_fields", a["ft"], {"revision": a["revision"], "fields": fields})
    return await ex(sm, actor, "claim", a["ft"], {"revision": a["revision"]})


async def _today(sm, actor, **kw):
    async with sm() as s:
        return await T.today(s, actor, now=kw.pop("now", NOON), **kw)


async def scenario_pool_oldest_first_and_late(sm):
    """§2.3 пул: старые сверху, «ждёт N мин»; §11: красный после 15 минут."""
    a = await new(sm, phone="+996555100001")
    b = await new(sm, phone="+996555100002")
    await _set(sm, a["ft"], pool_entered_at=NOON - timedelta(minutes=5))
    await _set(sm, b["ft"], pool_entered_at=NOON - timedelta(minutes=16))
    t = await _today(sm, ADEMI)
    assert [x["ft"] for x in t["pool"]] == [b["ft"], a["ft"]]
    assert [(x["waiting_minutes"], x["late"]) for x in t["pool"]] == [(16, True), (5, False)]
    assert t["tiles"]["pool"] == 2 and t["tiles"]["pool_late"] is True
    await _set(sm, b["ft"], pool_entered_at=NOON - timedelta(minutes=15))
    t = await _today(sm, ADEMI)
    assert t["tiles"]["pool_late"] is False          # ровно 15 минут — ещё не горит


async def scenario_contacts_today_overdue_and_bishkek_day(sm):
    """§2.3 «Связаться сегодня»: до конца дня по Бишкеку, по времени; просроченные помечены."""
    await staff(sm, "ademi", office="Офис 1")
    later = await _claimed(sm, ADEMI, "+996555100011")
    past = await _claimed(sm, ADEMI, "+996555100012")
    tomorrow = await _claimed(sm, ADEMI, "+996555100013")
    late_night = await _claimed(sm, ADEMI, "+996555100014")
    await _set(sm, later["ft"], next_contact_at=NOON + timedelta(hours=5))           # 17:00
    await _set(sm, past["ft"], next_contact_at=NOON - timedelta(days=2))             # просрочен
    await _set(sm, tomorrow["ft"], next_contact_at=NOON + timedelta(hours=12, minutes=1))   # 00:01 завтра
    await _set(sm, late_night["ft"], next_contact_at=NOON + timedelta(hours=11, minutes=59))  # 23:59
    t = await _today(sm, ADEMI)
    assert [(x["ft"], x["overdue"]) for x in t["contacts"]] == [
        (past["ft"], True), (later["ft"], False), (late_night["ft"], False)]
    assert (t["tiles"]["contacts_today"], t["tiles"]["contacts_overdue"]) == (2, 1)
    assert t["date"] == "2026-12-15"
    # 23:30 по Бишкеку (17:30 UTC) — ещё 15-е; в 00:30 (18:30 UTC) — уже 16-е, «завтрашний» попадает
    t = await _today(sm, ADEMI, now=datetime(2026, 12, 15, 18, 30, tzinfo=UTC))
    assert t["date"] == "2026-12-16" and tomorrow["ft"] in [x["ft"] for x in t["contacts"]]


async def scenario_upcoming_crosses_midnight_and_pool_creator(sm):
    """Для уведомлений: «скоро» — контакты в ближайшие 15 минут, через полночь тоже; у пула — кто создал."""
    soon = await _claimed(sm, ADEMI, "+996555100031")
    far = await _claimed(sm, ADEMI, "+996555100032")
    await _set(sm, soon["ft"], next_contact_at=NOON + timedelta(hours=12, minutes=5))    # 00:05 завтра
    await _set(sm, far["ft"], next_contact_at=NOON + timedelta(hours=12, minutes=20))    # 00:20
    pool = await new(sm, MEDINA, phone="+996555100033")
    t = await _today(sm, ADEMI, now=NOON + timedelta(hours=11, minutes=55))              # 23:55
    assert [x["ft"] for x in t["upcoming"]] == [soon["ft"]]
    assert soon["ft"] not in [x["ft"] for x in t["contacts"]]                          # «сегодня» — до полуночи
    assert t["now"].startswith("2026-12-15T17:55")
    assert [(x["ft"], x["created_by"]) for x in t["pool"]] == [(pool["ft"], "medina")]
    passed = await _today(sm, ADEMI, now=NOON + timedelta(hours=12, minutes=6))         # контакт прошёл
    assert soon["ft"] not in [x["ft"] for x in passed["upcoming"]]


async def scenario_no_next_contact(sm):
    """§2.5: заявки в работе без времени следующего контакта; пул сюда не попадает."""
    a = await _claimed(sm, ADEMI, "+996555100021")
    b = await _claimed(sm, ADEMI, "+996555100022")
    await new(sm, phone="+996555100023")
    await _set(sm, b["ft"], next_contact_at=NOON + timedelta(hours=1))
    t = await _today(sm, ADEMI)
    assert [x["ft"] for x in t["no_next_contact"]] == [a["ft"]]


async def scenario_visibility_and_office(sm):
    """§2: менеджер — свои и пул; учредитель — все; фильтр офиса — по заявкам в работе."""
    await staff(sm, "ademi", office="Офис 1")
    await staff(sm, "medina", office="Офис 2")
    mine = await _claimed(sm, ADEMI, "+996555100031", birthday="15.12.1990")
    theirs = await _claimed(sm, MEDINA, "+996555100032", birthday="15.12")
    pool = await new(sm, phone="+996555100033")
    for x in (mine, theirs):
        await _set(sm, x["ft"], next_contact_at=NOON - timedelta(hours=1))
    t = await _today(sm, ADEMI)
    seen = {x["ft"] for k in ("pool", "contacts", "no_next_contact", "birthdays") for x in t[k]}
    assert seen == {mine["ft"], pool["ft"]}
    assert theirs["ft"] not in str(t)
    t = await _today(sm, FOUNDER)
    assert {x["ft"] for x in t["contacts"]} == {mine["ft"], theirs["ft"]}
    t = await _today(sm, FOUNDER, office="Офис 2")
    assert [x["ft"] for x in t["contacts"]] == [theirs["ft"]]
    assert [x["ft"] for x in t["pool"]] == [pool["ft"]]      # пул без офиса виден при любом фильтре
    assert [x["ft"] for x in t["birthdays"]] == [theirs["ft"]]


async def scenario_birthdays_and_refused_hidden(sm):
    """§2.7: дни рождения сегодня; отказ в «Сегодня» не попадает."""
    yes = await _claimed(sm, ADEMI, "+996555100041", birthday="1990-12-15")
    no = await _claimed(sm, ADEMI, "+996555100042", birthday="16.12.1990")
    junk = await _claimed(sm, ADEMI, "+996555100043", birthday="скоро")
    gone = await _claimed(sm, ADEMI, "+996555100044", birthday="15/12")
    await ex(sm, ADEMI, "refuse", gone["ft"], {"revision": gone["revision"], "reason": "Дорого"})
    t = await _today(sm, ADEMI)
    assert [x["ft"] for x in t["birthdays"]] == [yes["ft"]]
    assert gone["ft"] not in str(t)
    assert {no["ft"], junk["ft"]} <= {x["ft"] for x in t["no_next_contact"]}


async def scenario_client_silent_touches(sm):
    """api.md §5.6: «Клиент замолчал» → касания через 1, 3, 6 дней; «Готово»/«Вернуть»; «Клиент вернулся»."""
    from app.crm_sales import service as S
    a = await _claimed(sm, ADEMI, "+996555100051")
    pool = await new(sm, phone="+996555100052")
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "client_silent", pool["ft"], {"revision": pool["revision"]})
    assert e.value.code == "claim_first"
    with pytest.raises(S.NotFound):
        await ex(sm, MEDINA, "client_silent", a["ft"], {"revision": a["revision"]})
    pressed = datetime.now(UTC)
    s1 = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]})
    assert [(t["n"], t["title"], t["done"]) for t in s1["touches"]] == [
        (1, "новая информация", None), (2, "новый вариант", None), (3, "закрывающее сообщение", None)]
    days = [round((datetime.fromisoformat(t["due"]) - pressed).total_seconds() / 86400) for t in s1["touches"]]
    assert days == [1, 3, 6]
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": s1["revision"]})
    assert e.value.code == "already_silent"
    # через сутки и час: касание 1 просрочено, остальные ещё не сегодня
    later = pressed + timedelta(days=1, hours=1)
    t = await _today(sm, ADEMI, now=later)
    assert [(x["ft"], x["n"], x["overdue"]) for x in t["touches"]] == [(a["ft"], 1, True)]
    assert t["tiles"]["touches"] == 1
    assert (await _today(sm, MEDINA, now=later))["touches"] == []
    d = await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": s1["revision"], "n": 1})
    assert d["touches"][0]["done"] and (await _today(sm, ADEMI, now=later))["touches"] == []
    with pytest.raises(S.Conflict):
        await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": d["revision"], "n": 1})
    with pytest.raises(S.NotFound):
        await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": d["revision"], "n": 9})
    for bad in ("1", True, None):
        with pytest.raises(S.Invalid):
            await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": d["revision"], "n": bad})
    u = await ex(sm, ADEMI, "touch_undo", a["ft"], {"revision": d["revision"], "n": 1})
    assert u["touches"][0]["done"] is None
    assert [x["n"] for x in (await _today(sm, ADEMI, now=later))["touches"]] == [1]
    b = await ex(sm, ADEMI, "client_back", a["ft"], {"revision": u["revision"]})
    assert b["touches"] == [] and (await _today(sm, ADEMI, now=later))["touches"] == []
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "client_back", a["ft"], {"revision": b["revision"]})
    assert e.value.code == "not_silent"
    # снова замолчал — новый круг касаний от нового нажатия
    again = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": b["revision"]})
    assert len(again["touches"]) == 3
    async with sm() as s:
        cmds = [j["command"] for j in await S.journal(s, ADEMI, a["ft"])]
    assert cmds[-5:] == ["client_silent", "touch_done", "touch_undo", "client_back", "client_silent"]


async def scenario_refused_touches_hidden(sm):
    from app.crm_sales import service as S  # noqa: F401
    a = await _claimed(sm, ADEMI, "+996555100061")
    s1 = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]})
    await ex(sm, ADEMI, "refuse", a["ft"], {"revision": s1["revision"], "reason": "Не отвечает"})
    t = await _today(sm, ADEMI, now=datetime.now(UTC) + timedelta(days=7))
    assert t["touches"] == []


async def scenario_return_to_pool_drops_touches(sm):
    """Касания запускал прежний владелец: после возврата в пул новый их не наследует (ревью 15.12)."""
    from tests.test_crm_sales_service import FOUNDER as F_
    a = await _claimed(sm, ADEMI, "+996555100071")
    s1 = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]})
    r = await ex(sm, F_, "return_to_pool", a["ft"], {"revision": s1["revision"]})
    assert r["touches"] == []
    c = await ex(sm, MEDINA, "claim", a["ft"], {"revision": r["revision"]})
    later = datetime.now(UTC) + timedelta(days=7)
    assert (await _today(sm, MEDINA, now=later))["touches"] == []
    again = await ex(sm, MEDINA, "client_silent", a["ft"], {"revision": c["revision"]})
    assert len(again["touches"]) == 3


async def scenario_silent_retry_same_command_id(sm):
    a = await _claimed(sm, ADEMI, "+996555100081")
    one = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]}, command_id="silent-1")
    two = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]}, command_id="silent-1")
    assert one == two


async def scenario_malformed_touch_skipped(sm):
    a = await _claimed(sm, ADEMI, "+996555100091")
    b = await _claimed(sm, ADEMI, "+996555100092")
    await _set(sm, a["ft"], touches=[{"n": 1}, "мусор", {"n": 2, "title": "x", "due": "вчера", "done": None}])
    await _set(sm, b["ft"], touches=[{"n": 1, "title": "новая информация",
                                      "due": (NOON - timedelta(hours=1)).isoformat(), "done": None}])
    t = await _today(sm, FOUNDER)
    assert [(x["ft"], x["overdue"]) for x in t["touches"]] == [(b["ft"], True)]
    await _set(sm, a["ft"], touches=5)
    assert [x["ft"] for x in (await _today(sm, FOUNDER))["touches"]] == [b["ft"]]
    c = await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]})   # битое не мешает начать заново
    assert len(c["touches"]) == 3


async def scenario_contact_with_bishkek_offset(sm):
    """Время контакта с +06:00 сохраняется как момент, а не как «UTC без зоны» (ревью: сдвиг на SQLite)."""
    a = await _claimed(sm, ADEMI, "+996555100101")
    b = await _claimed(sm, ADEMI, "+996555100102")
    await ex(sm, ADEMI, "set_next_contact", a["ft"], {"revision": a["revision"], "at": "2026-12-15T23:30:00+06:00"})
    await ex(sm, ADEMI, "set_next_contact", b["ft"], {"revision": b["revision"], "at": "2026-12-16T00:30:00+06:00"})
    t = await _today(sm, ADEMI)
    assert [x["ft"] for x in t["contacts"]] == [a["ft"]]
    assert t["contacts"][0]["next_contact_at"].startswith("2026-12-15T17:30:00")


async def scenario_birthday_once_per_client(sm):
    a = await _claimed(sm, ADEMI, "+996555100111", birthday="15.12")
    t1 = await new(sm, phone="+996555100111", product="tickets")
    t1 = await ex(sm, ADEMI, "update_fields", t1["ft"], {"revision": t1["revision"], "fields": {"birthday": "15.12"}})
    await ex(sm, ADEMI, "claim", t1["ft"], {"revision": t1["revision"]})
    t = await _today(sm, ADEMI)
    assert [x["ft"] for x in t["birthdays"]] == [a["ft"]]


async def scenario_all_touches_done_still_silent(sm):
    """Все три касания выполнены — клиент всё ещё молчит: «Клиент вернулся» доступна, новый цикл нет;
    возврат в пул сбрасывает и выполненные касания (ревью Codex 15.12, P2)."""
    from app.crm_sales import service as S
    from tests.test_crm_sales_service import FOUNDER as F_
    a = await _claimed(sm, ADEMI, "+996555100121")
    r = (await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": a["revision"]}))["revision"]
    for n in (1, 2, 3):
        r = (await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": r, "n": n}))["revision"]
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "client_silent", a["ft"], {"revision": r})
    assert e.value.code == "already_silent"
    back = await ex(sm, ADEMI, "client_back", a["ft"], {"revision": r})
    assert back["touches"] == []
    b = await _claimed(sm, ADEMI, "+996555100122")
    r = (await ex(sm, ADEMI, "client_silent", b["ft"], {"revision": b["revision"]}))["revision"]
    for n in (1, 2, 3):
        r = (await ex(sm, ADEMI, "touch_done", b["ft"], {"revision": r, "n": n}))["revision"]
    p = await ex(sm, F_, "return_to_pool", b["ft"], {"revision": r})
    assert p["touches"] == []


async def scenario_morning_contact_counts_today(sm):
    """Контакт в 10:00 сегодня, сейчас 12:00: он и «на сегодня», и «просрочено» (ревью Codex 15.12, P2)."""
    a = await _claimed(sm, ADEMI, "+996555100131")
    await _set(sm, a["ft"], next_contact_at=NOON - timedelta(hours=2))
    t = await _today(sm, ADEMI)
    assert (t["tiles"]["contacts_today"], t["tiles"]["contacts_overdue"]) == (1, 1)


async def scenario_touch_without_done_key_commands_work(sm):
    """Касание без ключа done: «Готово» и «Вернуть» отрабатывают, а не 500 (ревью Codex 15.12, P3)."""
    a = await _claimed(sm, ADEMI, "+996555100141")
    await _set(sm, a["ft"], touches=[{"n": 1, "title": "новая информация", "due": NOON.isoformat()}])
    d = await ex(sm, ADEMI, "touch_done", a["ft"], {"revision": a["revision"], "n": 1})
    assert d["touches"][0]["done"]
    u = await ex(sm, ADEMI, "touch_undo", a["ft"], {"revision": d["revision"], "n": 1})
    assert u["touches"][0]["done"] is None


async def scenario_deleted_hidden(sm):
    """Удалённая заявка не попадает ни в пул, ни в контакты, ни в касания «Сегодня»."""
    p = await new(sm, phone="+996555000991")
    await ex(sm, FOUNDER, "delete", p["ft"], {"revision": 0})
    c = await _claimed(sm, ADEMI, "+996555000992")
    c = await ex(sm, ADEMI, "set_next_contact", c["ft"], {"revision": c["revision"], "at": (NOON + timedelta(hours=1)).isoformat()})
    await ex(sm, FOUNDER, "delete", c["ft"], {"revision": c["revision"]})
    for who in (ADEMI, FOUNDER):
        t = await _today(sm, who)
        fts = {r["ft"] for key in ("pool", "contacts", "no_next_contact", "touches", "upcoming", "birthdays") for r in t.get(key, [])}
        assert not fts & {p["ft"], c["ft"]}, (who.login, fts)


SCENARIOS = [scenario_deleted_hidden, scenario_upcoming_crosses_midnight_and_pool_creator,
             scenario_all_touches_done_still_silent, scenario_morning_contact_counts_today,
             scenario_touch_without_done_key_commands_work,
             scenario_return_to_pool_drops_touches, scenario_silent_retry_same_command_id,
             scenario_malformed_touch_skipped, scenario_contact_with_bishkek_offset,
             scenario_birthday_once_per_client,
             scenario_pool_oldest_first_and_late, scenario_contacts_today_overdue_and_bishkek_day,
             scenario_no_next_contact, scenario_visibility_and_office, scenario_birthdays_and_refused_hidden,
             scenario_client_silent_touches, scenario_refused_touches_hidden]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__)
def test_today_sqlite(sm, scenario):  # noqa: F811
    run(scenario(sm))


@pytest.mark.parametrize("raw, md", [
    ("15.12.1990", (15, 12)), ("5.1", (5, 1)), ("05/01/90", (5, 1)), ("1990-12-15", (15, 12)),
    ("29.02.1992", (29, 2)), ("31.02", None), ("скоро", None), ("", None), (None, None), ("12.31", None),
])
def test_birthday_parse(raw, md):
    assert T.birthday_md(raw) == md


def test_feb_29_greeted_on_28_in_common_year():
    from datetime import date
    assert T._is_birthday((29, 2), date(2027, 2, 28))
    assert not T._is_birthday((29, 2), date(2028, 2, 28))
    assert T._is_birthday((29, 2), date(2028, 2, 29))
