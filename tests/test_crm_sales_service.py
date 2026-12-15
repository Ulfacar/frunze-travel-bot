"""CRM продаж, шаг 1: сервис заявок. Сценарии md §10.1 (шаги 1–4) и правила §11 — как приёмка.

Сценарии — функции от sessionmaker: тот же набор гоняется на SQLite (здесь) и PostgreSQL
(tests/test_crm_sales_service_postgres.py).
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.crm_sales import service as S
from app.domain.models import DomainBase, Request, SalesRequest, SalesRequestEvent

ADMIN = S.SalesActor("alan", "admin")
FOUNDER = S.SalesActor("daulet", "founder")
ADEMI = S.SalesActor("ademi", "manager", "Офис 1")
MEDINA = S.SalesActor("medina", "manager", "Офис 2")
_n = [0]


def cid():
    _n[0] += 1
    return f"cmd-{_n[0]}"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def sm(tmp_path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'sales.db').as_posix()}"

    async def init():
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(DomainBase.metadata.create_all)
        await engine.dispose()
    run(init())
    engine = create_async_engine(url, poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    run(engine.dispose())


async def ex(sm, actor, command, ft=None, payload=None, command_id=None):
    async with sm() as s:
        return await S.execute(s, actor, command, command_id=command_id or cid(), ft=ft, payload=payload)


async def new(sm, actor=ADEMI, product="tour", phone="+996555000101", **kw):
    payload = {"product": product, "phone": phone, "fields": {"name": "Айгуль"}, **kw}
    return await ex(sm, actor, "create", payload=payload)


async def staff(sm, login, role="manager", office="", active=True):
    async with sm() as s:
        await S.upsert_staff(s, ADMIN, login, role=role, office=office, active=active)


def expect(exc, code=None):
    def check(fn):
        async def inner():
            with pytest.raises(exc) as info:
                await fn()
            if code:
                assert info.value.code == code, info.value.code
        return inner
    return check


# ------------------------------------------------------------------ сценарии

async def scenario_ft_numbers_and_pool(sm):
    """10.1/1: заявка появляется в пуле; номер FT сквозной."""
    a = await new(sm, phone="+996555000101")
    b = await new(sm, phone="+996555000102", product="tickets")
    assert (a["ft"], b["ft"]) == ("FT-0001", "FT-0002")
    assert a["owner"] is None and a["stage"] == S.POOL and a["pool_entered_at"]


async def scenario_claim_marks_fifteen_minutes(sm):
    """10.1/2: «Забрать себе» → «Первый ответ», «Ответили в течение 15 минут» отмечено само."""
    a = await new(sm)
    after = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    assert after["owner"] == "ademi" and after["stage"] == "first_reply" and after["office"] == "Офис 1"
    assert 0 in after["checks"]["first_reply"]["items"]


async def scenario_claim_after_fifteen_minutes_not_marked(sm):
    """§11: пункт 15 минут отмечается, только если забрали вовремя — отсчёт от pool_entered_at."""
    a = await new(sm)
    async with sm() as s:
        sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
        sr.pool_entered_at = datetime.now(timezone.utc) - timedelta(minutes=16)
        await s.commit()
    after = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    assert 0 not in after["checks"]["first_reply"]["items"]


async def scenario_return_to_pool_restarts_fifteen_minutes(sm):
    a = await new(sm)
    async with sm() as s:
        sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
        sr.pool_entered_at = datetime.now(timezone.utc) - timedelta(hours=2)
        await s.commit()
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    assert 0 not in c["checks"]["first_reply"]["items"]
    r = await ex(sm, FOUNDER, "return_to_pool", a["ft"], {"revision": c["revision"]})
    assert r["owner"] is None and r["stage"] == S.POOL
    c2 = await ex(sm, MEDINA, "claim", a["ft"], {"revision": r["revision"]})
    assert 0 in c2["checks"]["first_reply"]["items"]
    # обратно в пул и забрали поздно — прошлая отметка 15 минут снимается (ревью Codex P2)
    r2 = await ex(sm, FOUNDER, "return_to_pool", a["ft"], {"revision": c2["revision"]})
    async with sm() as s:
        sr = await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))
        sr.pool_entered_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        await s.commit()
    c3 = await ex(sm, ADEMI, "claim", a["ft"], {"revision": r2["revision"]})
    assert 0 not in c3["checks"]["first_reply"]["items"]


async def scenario_goal_needs_next_contact_then_next_stage(sm):
    """10.1/4 + §11: цель этапов 1–3 тура без времени контакта не отмечается; «Дальше» после цели."""
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    with pytest.raises(S.Invalid) as e:
        await ex(sm, ADEMI, "toggle_check", a["ft"], {"revision": c["revision"], "stage": "first_reply",
                                                      "item": "goal", "value": True})
    assert e.value.code == "next_contact_required"
    with pytest.raises(S.Invalid) as e:
        await ex(sm, ADEMI, "move_stage", a["ft"], {"revision": c["revision"], "to": "needs"})
    assert e.value.code == "goals_not_met"
    n = await ex(sm, ADEMI, "set_next_contact", a["ft"], {"revision": c["revision"],
                                                          "at": "2026-12-14T17:00:00+06:00"})
    g = await ex(sm, ADEMI, "toggle_check", a["ft"], {"revision": n["revision"], "stage": "first_reply",
                                                      "item": "goal", "value": True})
    m = await ex(sm, ADEMI, "move_stage", a["ft"], {"revision": g["revision"], "to": "needs"})
    assert m["stage"] == "needs"


async def scenario_skip_is_explicit(sm):
    """§11: переход через этапы без целей — только с подтверждением, записывается в журнал."""
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    m = await ex(sm, ADEMI, "move_stage", a["ft"], {"revision": c["revision"], "to": "selection",
                                                    "skip_confirmed": True})
    assert m["stage"] == "selection"
    async with sm() as s:
        ev = (await s.scalars(select(SalesRequestEvent).where(SalesRequestEvent.command == "move_stage"))).one()
        assert ev.before["stage"] == "first_reply" and ev.after["stage"] == "selection"


async def scenario_closed_stages_409(sm):
    """Договор/Продано/выкуп/оформление — в шаге 1 закрыты."""
    for product, closed in (("tour", "contract"), ("tour", "sold"), ("tickets", "payment_buyout"),
                            ("insurance", "issue")):
        a = await new(sm, product=product, phone=f"+9965551{_n[0]:05d}")
        c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
        with pytest.raises(S.Conflict) as e:
            await ex(sm, ADEMI, "move_stage", a["ft"], {"revision": c["revision"], "to": closed,
                                                        "skip_confirmed": True})
        assert e.value.code == "stage_closed_until_next_step"


async def scenario_one_active_per_product_and_refusal(sm):
    """Один телефон → один контакт; вторая активная того же продукта → 409; после отказа — новая."""
    a = await new(sm, phone="+996 555 000 777")
    with pytest.raises(S.Conflict) as e:
        await new(sm, phone="996555000777")
    assert e.value.code == "active_request_exists"
    other = await new(sm, phone="+996555000777", product="insurance")      # другой продукт — можно
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    with pytest.raises(S.Invalid):
        await ex(sm, ADEMI, "refuse", a["ft"], {"revision": c["revision"], "reason": "просто так"})
    r = await ex(sm, ADEMI, "refuse", a["ft"], {"revision": c["revision"], "reason": "Дорого"})
    assert r["status"] == S.REFUSED and r["stage"] == "first_reply" and r["refusal_reason"] == "Дорого"
    again = await new(sm, phone="+996555000777")
    assert again["ft"] not in (a["ft"], other["ft"])
    async with sm() as s:
        contacts = {x for x in (await s.scalars(select(Request.contact_id))).all()}
        assert len(contacts) == 1
    with pytest.raises(S.Conflict):
        await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": r["revision"], "fields": {"name": "x"}})


async def scenario_idempotent_retry(sm):
    """Повтор command_id: тот же хеш → тот же результат без второй записи; другой хеш → 409."""
    a = await new(sm)
    first = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0}, command_id="same")
    again = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0}, command_id="same")
    assert again == first
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "set_next_contact", a["ft"], {"revision": 1, "at": None}, command_id="same")
    assert e.value.code == "command_id_reused"
    async with sm() as s:
        assert await s.scalar(select(func.count()).select_from(SalesRequestEvent)
                              .where(SalesRequestEvent.command_id == "same")) == 1
    created = await new(sm, phone="+996555000555")
    async with sm() as s:
        again = await S.execute(s, ADEMI, "create", command_id="create-1",
                                payload={"product": "tour", "phone": "+996555000556"})
        twice = await S.execute(s, ADEMI, "create", command_id="create-1",
                                payload={"product": "tour", "phone": "+996555000556"})
    assert again == twice and again["ft"] != created["ft"]


async def scenario_stale_revision(sm):
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": 0, "fields": {"name": "Новое"}})
    assert e.value.code == "stale_revision"
    ok = await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": c["revision"], "fields": {"name": "Новое"}})
    assert ok["fields"]["name"] == "Новое"


async def scenario_fields_whitelist(sm):
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    for bad in ({"owner": "medina"}, {"stage": "sold"}, {"passport": "AN123"}, {"name": "x" * 500},
                {"selection_url": 5}):
        with pytest.raises(S.Invalid):
            await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": c["revision"], "fields": bad})
    with pytest.raises(S.Invalid):     # поле туров у билетов не принимается
        t = await new(sm, product="tickets", phone="+996555000900")
        await ex(sm, ADEMI, "update_fields", t["ft"], {"revision": 0, "fields": {"hotel": "Rixos"}})


async def scenario_needs_answers_tours_only(sm):
    """10 вопросов выявления потребностей и резюме хранятся в карточке тура; у билетов их нет."""
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    ok = await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": c["revision"], "fields": {
        "need_where": "  Турция, море  ", "need_budget": "2000$ на двоих", "need_summary": "Итак: Турция…"}})
    assert ok["fields"]["need_where"] == "Турция, море" and ok["fields"]["need_summary"] == "Итак: Турция…"
    with pytest.raises(S.Invalid):     # длина ответа ограничена
        await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": ok["revision"], "fields": {"need_else": "x" * 501}})
    t = await new(sm, product="tickets", phone="+996555000901")
    with pytest.raises(S.Invalid):     # у билетов вопросов туров нет
        await ex(sm, ADEMI, "update_fields", t["ft"], {"revision": 0, "fields": {"need_where": "Дубай"}})


async def scenario_tour_details_select_and_multi(sm):
    """Детали тура: питание — одно из справочника, «что входит» — список из справочника без повторов."""
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    ok = await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": c["revision"], "fields": {
        "meal": "AI", "includes": ["Трансфер", "Перелёт", "Трансфер"], "nonrefundable": True,
        "nonrefundable_reason": "Высокий сезон", "room_type": "Standard"}})
    assert ok["fields"]["includes"] == ["Перелёт", "Трансфер"] and ok["fields"]["meal"] == "AI"
    for bad in ({"meal": "ALL"}, {"meal": 1}, {"includes": "Перелёт"}, {"includes": ["Шопинг"]},
                {"includes": [1]}, {"nonrefundable_reason": "Просто так"}):
        with pytest.raises(S.Invalid):
            await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": ok["revision"], "fields": bad})
    cleared = await ex(sm, ADEMI, "update_fields", a["ft"], {"revision": ok["revision"],
                                                             "fields": {"meal": "", "includes": []}})
    assert cleared["fields"]["meal"] == "" and cleared["fields"]["includes"] == []
    t = await new(sm, product="tickets", phone="+996555000902")
    with pytest.raises(S.Invalid):     # у билетов деталей тура нет
        await ex(sm, ADEMI, "update_fields", t["ft"], {"revision": 0, "fields": {"meal": "AI"}})


async def scenario_board_hides_refused_older_than_30_days(sm):
    """Доска: «Отказ» за 30 дней; старше — только поиском."""
    a = await new(sm, fields={"name": "Старый отказ"})
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    await ex(sm, ADEMI, "refuse", a["ft"], {"revision": c["revision"], "reason": S.REFUSAL_REASONS[0]})
    async with sm() as s:
        req = (await s.execute(select(Request).join(SalesRequest, SalesRequest.request_id == Request.id)
                               .where(SalesRequest.ft_number == a["ft"]))).scalar_one()
        closed = req.closed_at
    later = lambda days: (closed if closed.tzinfo else closed.replace(tzinfo=timezone.utc)) + timedelta(days=days)  # noqa: E731
    async with sm() as s:
        fts = lambda rows: [r["ft"] for r in rows]  # noqa: E731
        assert a["ft"] in fts(await S.board(s, ADEMI, now=later(29)))
        assert a["ft"] not in fts(await S.board(s, ADEMI, now=later(31)))
        assert a["ft"] in fts(await S.board(s, ADEMI, q="Старый", now=later(31)))
        naive = later(31).replace(tzinfo=None)              # время без пояса считается UTC, без TypeError
        assert a["ft"] not in fts(await S.board(s, ADEMI, now=naive))


async def scenario_note_in_journal(sm):
    """Заметка: текст в истории, поля не меняются; чужой менеджер не пишет; пустая и длинная — 422."""
    a = await new(sm)
    p = await ex(sm, MEDINA, "add_note", a["ft"], {"revision": 0, "text": "  звонила, просит Анталью  "})
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": p["revision"]})
    with pytest.raises(S.NotFound):                     # взятую чужим — не видно и не дописать
        await ex(sm, MEDINA, "add_note", a["ft"], {"revision": c["revision"], "text": "чужая"})
    for bad in ("", "   ", 5, "x" * (S.NOTE_MAX + 1)):
        with pytest.raises(S.Invalid):
            await ex(sm, ADEMI, "add_note", a["ft"], {"revision": c["revision"], "text": bad})
    n = await ex(sm, FOUNDER, "add_note", a["ft"], {"revision": c["revision"], "text": "<b>перезвонить</b>"})
    assert n["fields"] == c["fields"] and n["stage"] == c["stage"]
    async with sm() as s:
        notes = [(j["actor"], j.get("note")) for j in await S.journal(s, ADEMI, a["ft"]) if j["command"] == "add_note"]
    assert notes == [("medina", "звонила, просит Анталью"), ("daulet", "<b>перезвонить</b>")]
    async with sm() as s:                               # у прочих событий ключа note нет
        assert all("note" not in j for j in await S.journal(s, ADEMI, a["ft"]) if j["command"] != "add_note")


async def scenario_delete_and_restore(sm):
    """«Удалить заявку» (учредитель) с «Вернуть»: заявка пропадает отовсюду, журнал остаётся;
    спрятанная не мешает завести клиенту новую; «Вернуть» — только если новой активной нет."""
    a = await new(sm, phone="+996555000880", fields={"name": "Удаляемая"})
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    with pytest.raises(S.Forbidden):
        await ex(sm, ADEMI, "delete", a["ft"], {"revision": c["revision"]})
    d = await ex(sm, FOUNDER, "delete", a["ft"], {"revision": c["revision"]})
    assert d["deleted"] is True and d["owner"] == "ademi"
    async with sm() as s:
        for who in (ADEMI, FOUNDER):
            assert not [r for r in await S.board(s, who) if r["ft"] == a["ft"]]
            assert not [r for r in await S.board(s, who, q="Удаляемая") if r["ft"] == a["ft"]]
        for fn in (S.card, S.journal):
            with pytest.raises(S.NotFound):
                await fn(s, ADEMI, a["ft"])
        card = await S.card(s, FOUNDER, a["ft"])
        assert card["deleted"] is True and card["next_action"] is None
    for command in ("claim", "update_fields", "add_note", "restore"):      # менеджеру — 404, даже «Забрать»
        with pytest.raises(S.NotFound):
            await ex(sm, ADEMI, command, a["ft"], {"revision": d["revision"], "fields": {}, "text": "x"})
    for command in ("update_fields", "delete"):
        with pytest.raises(S.Conflict) as e:
            await ex(sm, FOUNDER, command, a["ft"], {"revision": d["revision"], "fields": {"name": "x"}})
        assert e.value.code == "deleted"
    b = await new(sm, phone="+996555000880")              # спрятанная не держит «одну активную»
    with pytest.raises(S.Conflict) as e:
        await ex(sm, FOUNDER, "restore", a["ft"], {"revision": d["revision"]})
    assert e.value.code == "active_request_exists"
    bc = await ex(sm, ADEMI, "claim", b["ft"], {"revision": 0})
    await ex(sm, ADEMI, "refuse", b["ft"], {"revision": bc["revision"], "reason": "Дорого"})
    r = await ex(sm, FOUNDER, "restore", a["ft"], {"revision": d["revision"]})
    assert r["deleted"] is False and r["status"] == S.OPEN and r["owner"] == "ademi"
    with pytest.raises(S.Conflict) as e:
        await ex(sm, FOUNDER, "restore", a["ft"], {"revision": r["revision"]})
    assert e.value.code == "not_deleted"
    async with sm() as s:
        assert [x for x in await S.board(s, ADEMI) if x["ft"] == a["ft"]]
        assert (await S.card(s, ADEMI, a["ft"]))["fields"]["name"] == "Удаляемая"
        cmds = [j["command"] for j in await S.journal(s, ADEMI, a["ft"])]
        assert cmds[-2:] == ["delete", "restore"]
        req = await s.get(Request, (await s.scalar(select(SalesRequest).where(SalesRequest.ft_number == a["ft"]))).request_id)
        assert req.closed_at is None
    # отказ, удалённый и возвращённый, остаётся отказом с прежней датой закрытия
    async with sm() as s:
        closed_before = (await s.get(Request, (await s.scalar(select(SalesRequest).where(
            SalesRequest.ft_number == b["ft"]))).request_id)).closed_at
    rb = (await ex(sm, FOUNDER, "delete", b["ft"], {"revision": bc["revision"] + 1}))
    rb = await ex(sm, ADMIN, "restore", b["ft"], {"revision": rb["revision"]})
    assert rb["status"] == S.REFUSED and rb["deleted"] is False
    async with sm() as s:
        assert (await s.get(Request, (await s.scalar(select(SalesRequest).where(
            SalesRequest.ft_number == b["ft"]))).request_id)).closed_at == closed_before


async def scenario_foreign_request_hidden(sm):
    """Менеджер Б → 404 на карточке, журнале, командах и поиске заявки А; доска — 4 поля."""
    a = await new(sm, phone="+996555000301", fields={"name": "Секретная Айгуль"})
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    async with sm() as s:
        with pytest.raises(S.NotFound):
            await S.card(s, MEDINA, a["ft"])
        with pytest.raises(S.NotFound):
            await S.journal(s, MEDINA, a["ft"])
        rows = await S.board(s, MEDINA)
        mine = [r for r in rows if r["ft"] == a["ft"]]
        assert mine == [{"ft": a["ft"], "product": "tour", "stage": "first_reply", "owner": "ademi"}]
        for q in ("Секретная", "555000301", a["ft"]):
            assert not [r for r in await S.board(s, MEDINA, q=q) if r["ft"] == a["ft"]], q
        assert [r for r in await S.board(s, FOUNDER, q="Секретная") if r["ft"] == a["ft"]]
        assert (await S.card(s, FOUNDER, a["ft"]))["phone"]
    for command, payload in (("update_fields", {"fields": {"name": "x"}}), ("move_stage", {"to": "needs"}),
                             ("toggle_check", {"stage": "first_reply", "item": 1, "value": True}),
                             ("set_next_contact", {"at": None}), ("refuse", {"reason": "Дорого"})):
        with pytest.raises(S.NotFound):
            await ex(sm, MEDINA, command, a["ft"], {"revision": c["revision"], **payload})
    with pytest.raises(S.Conflict) as e:           # чужой «Забрать себе» — 409, как проигравший захват
        await ex(sm, MEDINA, "claim", a["ft"], {"revision": c["revision"]})
    assert e.value.code == "taken"
    for command, payload in (("return_to_pool", {}), ("assign", {"login": "medina"})):
        with pytest.raises((S.Forbidden, S.NotFound)):
            await ex(sm, MEDINA, command, a["ft"], {"revision": c["revision"], **payload})


async def scenario_retry_after_access_lost(sm):
    """Повтор command_id после потери доступа → 404, а не сохранённый результат."""
    await staff(sm, "medina", office="Офис 2")
    a = await new(sm)
    c = await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0}, command_id="claim-x")
    r = await ex(sm, FOUNDER, "assign", a["ft"], {"revision": c["revision"], "login": "medina"})
    assert r["owner"] == "medina"
    # повтор того же «Забрать себе» после потери заявки — 409 «уже забрали», без сохранённого снимка
    with pytest.raises(S.Conflict) as e:
        await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0}, command_id="claim-x")
    assert e.value.code == "taken"
    # повтор любой другой своей команды после потери доступа — 404, а не сохранённый результат
    a2 = await new(sm, phone="+996555000302")
    c2 = await ex(sm, ADEMI, "claim", a2["ft"], {"revision": 0})
    p = {"revision": c2["revision"], "fields": {"name": "До передачи"}}
    await ex(sm, ADEMI, "update_fields", a2["ft"], p, command_id="upd-x")
    async with sm() as s:
        cur = await S.card(s, FOUNDER, a2["ft"])
    await ex(sm, FOUNDER, "assign", a2["ft"], {"revision": cur["revision"], "login": "medina"})
    with pytest.raises(S.NotFound):
        await ex(sm, ADEMI, "update_fields", a2["ft"], p, command_id="upd-x")
    # повтор create после потери доступа к созданной заявке — 404, а не полный снимок (ревью Codex P1)
    async with sm() as s:
        made = await S.execute(s, ADEMI, "create", command_id="mk-1",
                               payload={"product": "tour", "phone": "+996555000303", "take_self": True})
    await ex(sm, FOUNDER, "assign", made["ft"], {"revision": made["revision"], "login": "medina"})
    async with sm() as s:
        with pytest.raises(S.NotFound):
            await S.execute(s, ADEMI, "create", command_id="mk-1",
                            payload={"product": "tour", "phone": "+996555000303", "take_self": True})


async def scenario_roles_from_db_each_request(sm):
    """Нет профиля / отключён → 403; понижение действует на следующем запросе."""
    async with sm() as s:
        with pytest.raises(S.Forbidden):
            await S.resolve_actor(s, "nobody", is_admin=False)
        assert (await S.resolve_actor(s, "alan", is_admin=True)).full
        with pytest.raises(S.Forbidden):
            await S.upsert_staff(s, FOUNDER, "x", role="manager")
    await staff(sm, "daulet", role="founder")
    async with sm() as s:
        assert (await S.resolve_actor(s, "Daulet", is_admin=False)).full
    await staff(sm, "daulet", role="manager")
    async with sm() as s:
        assert not (await S.resolve_actor(s, "daulet", is_admin=False)).full
    await staff(sm, "daulet", role="manager", active=False)
    async with sm() as s:
        with pytest.raises(S.Forbidden):
            await S.resolve_actor(s, "daulet", is_admin=False)


async def scenario_next_ft_manual(sm):
    await new(sm)
    async with sm() as s:
        with pytest.raises(S.Forbidden):
            await S.set_next_ft(s, ADEMI, 100, command_id="n0")
        with pytest.raises(S.Invalid):
            await S.set_next_ft(s, FOUNDER, 1, command_id="n1")     # ниже уже выданного
        assert await S.set_next_ft(s, FOUNDER, 100, command_id="n2") == 100
    assert (await new(sm, phone="+996555000999"))["ft"] == "FT-0100"
    async with sm() as s:   # повтор после выдачи номера — прежний результат, не ошибка
        assert await S.set_next_ft(s, FOUNDER, 100, command_id="n2") == 100
        ev = await s.scalar(select(SalesRequestEvent).where(SalesRequestEvent.command_id == "n2"))
        assert ev.request_id is None and ev.after == {"next": 100}


async def scenario_failure_between_change_and_event_rolls_back(sm, monkeypatch=None):
    """Сбой при записи события → изменение заявки откатывается (одна транзакция)."""
    a = await new(sm)

    class Boom(Exception):
        pass
    original = S.snapshot
    calls = {"n": 0}

    def failing(sr, req):
        calls["n"] += 1
        if calls["n"] == 2:            # before — ок, after — сбой
            raise Boom()
        return original(sr, req)
    S.snapshot = failing
    try:
        with pytest.raises(Boom):
            await ex(sm, ADEMI, "claim", a["ft"], {"revision": 0})
    finally:
        S.snapshot = original
    async with sm() as s:
        assert (await S.card(s, ADEMI, a["ft"]))["owner"] is None
        assert await s.scalar(select(func.count()).select_from(SalesRequestEvent)) == 1   # только create


async def scenario_old_request_does_not_block_sales(sm):
    """Старая активная заявка `tours` того же контакта не мешает CRM-заявке `sales_tour`."""
    from app.domain.services import ContactService
    async with sm() as s:
        contact = await ContactService.find_or_create_by_identity(s, "phone", "+996555000444")
        s.add(Request(contact_id=contact.id, direction="tours", status="new"))
        await s.commit()
    a = await new(sm, phone="+996555000444")
    assert a["ft"]
    async with sm() as s:
        from app.domain.services import RequestService
        found = await RequestService.active_for(s, contact.id, "tours")
        assert found is not None and found.direction == "tours"


SCENARIOS = [
    scenario_ft_numbers_and_pool, scenario_claim_marks_fifteen_minutes,
    scenario_claim_after_fifteen_minutes_not_marked, scenario_return_to_pool_restarts_fifteen_minutes,
    scenario_goal_needs_next_contact_then_next_stage, scenario_skip_is_explicit, scenario_closed_stages_409,
    scenario_one_active_per_product_and_refusal, scenario_idempotent_retry, scenario_stale_revision,
    scenario_fields_whitelist, scenario_needs_answers_tours_only, scenario_note_in_journal,
    scenario_tour_details_select_and_multi, scenario_board_hides_refused_older_than_30_days,
    scenario_foreign_request_hidden, scenario_delete_and_restore,
    scenario_retry_after_access_lost,
    scenario_roles_from_db_each_request, scenario_next_ft_manual,
    scenario_failure_between_change_and_event_rolls_back, scenario_old_request_does_not_block_sales,
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__)
def test_scenarios_sqlite(sm, scenario):
    run(scenario(sm))


def test_open_request_rejects_sales_directions(sm):
    """Общий open_request по-прежнему не принимает insurance и sales_*."""
    from app.domain import models as M
    assert "insurance" not in M.DIRECTIONS
    assert not [d for d in M.DIRECTIONS if d.startswith("sales_")]
