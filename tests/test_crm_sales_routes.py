"""CRM продаж, шаг 1: HTTP-маршруты `/admin/sales/api`. Сценарий md 10.1 (шаги 1–4) через настоящие
маршруты + негативные проверки тумблера, входа, профиля, CSRF и чужих заявок."""
from __future__ import annotations

import asyncio
import itertools

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import NullPool
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.admin.router as admin_router
import app.config
import app.main as main
from app.config import ManagerConfig
from app.domain.models import DomainBase

API = "/admin/sales/api"
_ids = itertools.count(1)


@pytest.fixture
def env(monkeypatch, tmp_path):
    from app.core import flags
    flags.reset()
    monkeypatch.setattr(app.config.settings, "managers", [
        ManagerConfig(login="admin", name="Админ", password="frunze", admin=True),
        ManagerConfig(login="ademi", name="Адеми", password="frunze", bots=["frunze_tours"]),
        ManagerConfig(login="medina", name="Медина", password="frunze", bots=["frunze_tours"]),
        ManagerConfig(login="eliza", name="Элиза", password="frunze", bots=["frunze_tours"]),
    ], raising=False)
    monkeypatch.setattr(app.config.settings, "crm_sales_enabled", True, raising=False)
    url = f"sqlite+aiosqlite:///{(tmp_path / 'domain.db').as_posix()}"
    engine = create_async_engine(url, poolclass=NullPool)

    async def build():
        async with engine.begin() as conn:
            await conn.run_sync(DomainBase.metadata.create_all)
    asyncio.run(build())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(admin_router, "_domain_sessionmaker", lambda: sm)
    yield sm
    flags.reset()
    asyncio.run(engine.dispose())


def login(name):
    c = TestClient(main.app, base_url="https://testserver")
    assert c.post("/admin/login", data={"login": name, "password": "frunze"}).status_code == 200
    return c


def csrf(c):
    r = c.get(API + "/meta")
    assert r.status_code == 200, r.text
    return r.json()["csrf"]


def post(c, path, body, token=None):
    return c.post(API + path, json=body, headers={"X-CSRF-Token": token if token is not None else csrf(c)})


def cmd(c, command, ft=None, payload=None, token=None):
    return post(c, "/command", {"command": command, "command_id": f"t-{next(_ids)}", "ft": ft,
                                "payload": payload or {}}, token)


def staff(admin, login_, role="manager", office="Офис 1"):
    r = post(admin, "/staff", {"login": login_, "role": role, "office": office})
    assert r.status_code == 200, r.text


@pytest.fixture
def team(env):
    admin = login("admin")
    staff(admin, "ademi")
    staff(admin, "medina", office="Офис 2")
    return admin


def test_off_everything_404_even_without_login(env, monkeypatch):
    monkeypatch.setattr(app.config.settings, "crm_sales_enabled", False, raising=False)
    anon = TestClient(main.app, base_url="https://testserver")
    admin = login("admin")
    for c in (anon, admin):
        for path in ("/meta", "/board", "/today", "/staff", "/request/FT-0001", "/request/FT-0001/journal"):
            assert c.get(API + path).status_code == 404, path
        for path in ("/command", "/next-ft", "/staff"):
            assert c.post(API + path, json={}).status_code == 404, path
        assert c.get("/admin/sales", follow_redirects=False).status_code == 404


def test_off_does_not_touch_login_session(env, monkeypatch):
    """При OFF маршрут не читает сессию входа вообще (ревью Codex: зависимость оформления панели)."""
    admin = login("admin")
    monkeypatch.setattr(app.config.settings, "crm_sales_enabled", False, raising=False)

    def boom(request):
        raise AssertionError("current_manager called while OFF")
    monkeypatch.setattr(admin_router, "current_manager", boom)
    assert admin.get(API + "/board").status_code == 404
    assert admin.post(API + "/command", json={}).status_code == 404


def test_body_limit_and_strict_staff_types(team):
    admin = team
    token = csrf(admin)
    big = {"command": "create", "command_id": "big", "payload": {"fields": {"essence": "x" * 40000}}}
    assert post(admin, "/command", big, token).status_code == 413
    for bad in ({"login": "ademi", "role": "manager", "active": "false"},
                {"login": "ademi", "role": "manager", "active": 0},
                {"login": "ademi", "role": "manager", "office": 5}):
        assert post(admin, "/staff", bad, token).status_code == 422, bad
    ademi = login("ademi")
    assert ademi.get(API + "/board").status_code == 200      # доступ не изменился ложным «false»


def test_login_and_profile_required(team):
    anon = TestClient(main.app, base_url="https://testserver")
    assert anon.get(API + "/board").status_code == 401
    eliza = login("eliza")                    # есть логин в MANAGERS, нет профиля раздела
    assert eliza.get(API + "/board").status_code == 403
    assert eliza.get(API + "/meta").status_code == 403


def test_csrf_and_content_type(team):
    ademi = login("ademi")
    csrf(ademi)
    r = cmd(ademi, "create", payload={"product": "tour", "phone": "+996555000101"}, token="wrong")
    assert r.status_code == 403
    r = ademi.post(API + "/command", content=b"command=create",
                   headers={"X-CSRF-Token": csrf(ademi), "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 415
    r = post(ademi, "/command", {"command": "create", "command_id": "x", "payload": {}, "evil": 1})
    assert r.status_code == 422


def test_scenario_10_1_over_http(team):
    """10.1/1–4: заявка в пуле → «Забрать себе» → «Первый ответ», 15 минут → цель с контактом → «Дальше»."""
    ademi = login("ademi")
    r = cmd(ademi, "create", payload={"product": "tour", "phone": "+996555000101",
                                      "fields": {"name": "Айгуль", "destination": "Турция"}})
    assert r.status_code == 200, r.text
    ft = r.json()["ft"]
    pool = ademi.get(API + "/board", params={"who": "pool"}).json()["items"]
    assert [x["ft"] for x in pool] == [ft]
    c = cmd(ademi, "claim", ft, {"revision": 0}).json()
    assert c["stage"] == "first_reply" and 0 in c["checks"]["first_reply"]["items"]
    r = cmd(ademi, "toggle_check", ft, {"revision": c["revision"], "stage": "first_reply", "item": "goal",
                                        "value": True})
    assert r.status_code == 422 and r.json()["error"] == "next_contact_required"
    n = cmd(ademi, "set_next_contact", ft, {"revision": c["revision"], "at": "2026-12-15T17:00:00+06:00"}).json()
    g = cmd(ademi, "toggle_check", ft, {"revision": n["revision"], "stage": "first_reply", "item": "goal",
                                        "value": True}).json()
    m = cmd(ademi, "move_stage", ft, {"revision": g["revision"], "to": "needs"})
    assert m.status_code == 200 and m.json()["stage"] == "needs"
    r = cmd(ademi, "move_stage", ft, {"revision": m.json()["revision"], "to": "contract", "skip_confirmed": True})
    assert r.status_code == 409 and r.json()["error"] == "stage_closed_until_next_step"
    journal = ademi.get(f"{API}/request/{ft}/journal").json()["items"]
    assert [j["command"] for j in journal] == ["create", "claim", "set_next_contact", "toggle_check", "move_stage"]


def test_foreign_request_404_on_every_route(team):
    ademi, medina = login("ademi"), login("medina")
    ft = cmd(ademi, "create", payload={"product": "tour", "phone": "+996555000202", "take_self": True,
                                       "fields": {"name": "Секретная"}}).json()["ft"]
    assert medina.get(f"{API}/request/{ft}").status_code == 404
    assert medina.get(f"{API}/request/{ft}/journal").status_code == 404
    items = medina.get(API + "/board").json()["items"]
    assert [x for x in items if x["ft"] == ft] == [{"ft": ft, "product": "tour", "stage": "first_reply",
                                                    "owner": "ademi"}]
    assert "Секретная" not in medina.get(API + "/board").text
    for q in ("Секретная", "000202", ft):
        assert ft not in medina.get(API + "/board", params={"q": q}).text, q
    for command, payload in (("update_fields", {"fields": {"name": "x"}}), ("refuse", {"reason": "Дорого"}),
                             ("set_next_contact", {"at": None})):
        r = cmd(medina, command, ft, {"revision": 0, **payload})
        assert r.status_code == 404, (command, r.text)
    assert cmd(medina, "return_to_pool", ft, {"revision": 0}).status_code in (403, 404)
    assert post(medina, "/next-ft", {"value": 500, "command_id": "n1"}).status_code == 403
    assert post(medina, "/staff", {"login": "medina", "role": "founder"}).status_code == 403
    # админ видит полностью
    assert team.get(f"{API}/request/{ft}").json()["fields"]["name"] == "Секретная"


def test_role_change_applies_on_next_request(team):
    ademi = login("ademi")
    assert ademi.get(API + "/board").status_code == 200
    r = post(team, "/staff", {"login": "ademi", "role": "manager", "active": False})
    assert r.status_code == 200
    assert ademi.get(API + "/board").status_code == 403


def test_on_off_after_writes_keeps_data(team, monkeypatch):
    ademi = login("ademi")
    ft = cmd(ademi, "create", payload={"product": "insurance", "phone": "+996555000303"}).json()["ft"]
    monkeypatch.setattr(app.config.settings, "crm_sales_enabled", False, raising=False)
    assert ademi.get(f"{API}/request/{ft}").status_code == 404
    monkeypatch.setattr(app.config.settings, "crm_sales_enabled", True, raising=False)
    assert ademi.get(f"{API}/request/{ft}").json()["product"] == "insurance"


def test_flag_in_admin_registry():
    src = open(admin_router.__file__, encoding="utf-8").read()
    assert '"crm_sales_enabled"' in src
    assert app.config.Settings().crm_sales_enabled is False


def test_today_route_scoped_to_actor(team):
    """«Сегодня» через маршрут: менеджер видит пул и своё, чужое — нет; вход и профиль обязательны."""
    ademi, medina = login("ademi"), login("medina")
    mine = cmd(ademi, "create", payload={"product": "tour", "phone": "+996555000401", "take_self": True,
                                         "fields": {"name": "Своя"}}).json()["ft"]
    pool = cmd(medina, "create", payload={"product": "tour", "phone": "+996555000402"}).json()["ft"]
    t = ademi.get(API + "/today")
    assert t.status_code == 200 and t.headers["cache-control"] == "no-store"
    body = t.json()
    assert [x["ft"] for x in body["pool"]] == [pool] and [x["ft"] for x in body["no_next_contact"]] == [mine]
    assert mine not in medina.get(API + "/today").text
    assert team.get(API + "/today", params={"office": "x" * 65}).status_code == 422
    assert TestClient(main.app, base_url="https://testserver").get(API + "/today").status_code == 401
    assert login("eliza").get(API + "/today").status_code == 403


def test_sales_page_gate_and_headers(team):
    """Экран раздела: вход → страница входа, без профиля → 403, с профилем → страница с CSP."""
    anon = TestClient(main.app, base_url="https://testserver")
    r = anon.get("/admin/sales", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin/login"
    assert login("eliza").get("/admin/sales").status_code == 403
    r = login("ademi").get("/admin/sales")
    assert r.status_code == 200 and "Frunze CRM" in r.text and API in r.text
    csp = r.headers["content-security-policy"]
    script_src = next(d.strip() for d in csp.split(";") if d.strip().startswith("script-src"))
    assert "frame-ancestors 'none'" in csp and "unsafe-inline" not in script_src
    assert r.headers["cache-control"] == "no-store"
    # скрипт — по одноразовому nonce, тот же в заголовке и в теге; у второго запроса другой
    import re
    nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
    assert f'<script nonce="{nonce}">' in r.text and "__CSP_NONCE__" not in r.text
    again = login("ademi").get("/admin/sales").headers["content-security-policy"]
    assert nonce not in again


def test_staff_list_read_for_all_edit_for_admin(team):
    body = login("ademi").get(API + "/staff").json()
    assert body["can_edit"] is False
    assert [(x["login"], x["role"], x["office"]) for x in body["items"]] == [("ademi", "manager", "Офис 1"),
                                                                           ("medina", "manager", "Офис 2")]
    assert set(body["items"][0]) == {"login", "role", "office", "active"}
    assert team.get(API + "/staff").json()["can_edit"] is True
    assert login("eliza").get(API + "/staff").status_code == 403


def test_meta_marks_needs_group_for_tours_only(team):
    """Экран рисует «Выявление потребностей» по group: 10 вопросов + резюме только у туров."""
    products = {p["key"]: p for p in login("ademi").get(API + "/meta").json()["products"]}
    needs = [f for f in products["tour"]["fields"] if f["group"] == "needs"]
    assert len(needs) == 11 and needs[-1]["key"] == "need_summary"
    assert all(f["group"] == "" for k in ("tickets", "insurance") for f in products[k]["fields"])
    meal = next(f for f in products["tour"]["fields"] if f["key"] == "meal")
    assert meal["kind"] == "select" and meal["options"] == ["RO", "BB", "HB", "FB", "AI", "UAI"]
