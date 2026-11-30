# -*- coding: utf-8 -*-
"""Общий вход руководителей `rukovodstvo` (просьба Гриши, Даулета и Марселя 30.11.2026).

Решение Алана: видит визы и туры и отвечает клиентам, но НЕ полный админ — тумблеров,
передачи клиентов и учёток нет. Проверяем ровно эти границы.
"""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app.integrations.panel.store import get_conversation_store
from tests.test_panel import _clear_memory

VISA_UID = "getvisa:996700555101"
TOUR_UID = "frunze_tours:996700555102"
TOUR2_UID = "frunze_tours_sezim:996700555103"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    import app.config
    from app.config import ManagerConfig
    from app.core import flags
    flags.reset()
    monkeypatch.setattr(app.config.settings, "managers", [
        ManagerConfig(login="admin", name="Admin", password="frunze", admin=True),
        ManagerConfig(login="rukovodstvo", name="Руководство", password="r1", admin=False),
        ManagerConfig(login="medina", name="Медина", password="m1", admin=False)])
    _clear_memory()
    store = get_conversation_store()
    for uid, funnel in ((VISA_UID, "visa"), (TOUR_UID, "tours"), (TOUR2_UID, "tours")):
        asyncio.run(store.add_message(uid, "client", "здравствуйте", channel="whatsapp"))
        asyncio.run(store.update_meta(uid, funnel=funnel, stage="greeting"))
    yield
    flags.reset()


def _client(login, password):
    import app.main as main
    c = TestClient(main.app, base_url="https://testserver")
    assert c.post("/admin/login", data={"login": login, "password": password}).status_code == 200
    return c


def _mgr(login):
    from app.admin import router as ar
    from app.config import settings
    return ar._manager_session(next(x for x in settings.manager_list() if x.login == login))


def test_shared_login_sees_visas_and_both_tour_numbers():
    from app.admin import router as ar
    from app.core.manager_scope import conversation_in_scope
    scope = ar._manager_bot_scope(_mgr("rukovodstvo"))
    assert scope is not None                                   # не полный админ
    for uid in (VISA_UID, TOUR_UID, TOUR2_UID):
        assert conversation_in_scope(uid.split(":")[0], uid, scope)


def test_shared_login_actor_covers_both_directions_but_is_not_admin():
    from app.core.live_authz import actor_for
    actor = actor_for(_mgr("rukovodstvo"))
    assert not actor.is_full_admin
    assert {"visa", "tours"} <= set(actor.allowed_directions)


def test_shared_login_cannot_reach_admin_only_pages():
    c = _client("rukovodstvo", "r1")
    assert c.post("/admin/direction", data={"direction": "tours"},
                  follow_redirects=False).status_code == 403


def test_shared_login_reports_switch_between_its_own_directions(monkeypatch):
    import app.integrations.panel.reports as rep
    from app.core import flags
    asyncio.run(flags.set_flag("panel_reports_enabled", True))
    seen = []
    orig = rep.compute_reports

    def spy(convs, tasks=(), **kw):
        seen.append(kw.get("direction"))
        return orig(convs, tasks, **kw)
    monkeypatch.setattr(rep, "compute_reports", spy)
    c = _client("rukovodstvo", "r1")
    page = c.get("/admin/reports")
    assert page.status_code == 200 and seen[-1] == "visa"
    assert 'value="tours"' in page.text or "direction=tours" in page.text   # переключатель есть
    assert "direction=tickets" not in page.text and 'value="tickets"' not in page.text
    c.get("/admin/reports?direction=tours")
    assert seen[-1] == "tours"
    c.get("/admin/reports?direction=tickets")                  # чужого направления нет
    assert seen[-1] == "visa"


def test_single_direction_manager_is_unchanged(monkeypatch):
    import app.integrations.panel.reports as rep
    from app.core import flags
    asyncio.run(flags.set_flag("panel_reports_enabled", True))
    seen = []
    orig = rep.compute_reports

    def spy(convs, tasks=(), **kw):
        seen.append(kw.get("direction"))
        return orig(convs, tasks, **kw)
    monkeypatch.setattr(rep, "compute_reports", spy)
    page = _client("medina", "m1").get("/admin/reports?direction=tours")
    assert seen[-1] == "visa" and "direction=tours" not in page.text


def test_reports_header_has_no_admin_only_switch():
    """Ревью 30.11: переключатель в шапке шлёт POST /admin/direction и получает 403."""
    from app.core import flags
    asyncio.run(flags.set_flag("panel_reports_enabled", True))
    page = _client("rukovodstvo", "r1").get("/admin/reports").text
    assert 'action="/admin/direction"' not in page
    assert 'name="direction" value="tours"' in page            # рабочий GET-переключатель


def test_simple_mode_board_shows_visa_and_tour_tabs(monkeypatch):
    """Ревью 30.11: в простом режиме вкладка доски была одна — «Визы»."""
    import re
    import app.config
    monkeypatch.setattr(app.config.settings, "panel_simple_mode_enabled", True)
    from app.admin import router as ar

    def tabs(login, pw):
        c = _client(login, pw)
        ar._look_cache["new_look"] = None          # холодный кеш: флаг читается заново
        nav = re.search(r'<nav class="tabs">.*?</nav>', c.get("/admin").text, flags=re.S).group(0)
        return set(re.findall(r'data-funnel="(\w+)"', nav))
    assert {"visa", "tours", "tickets"} <= tabs("rukovodstvo", "r1")
    assert tabs("medina", "m1") == {"visa"}


def test_full_admin_only_pages_stay_closed():
    c = _client("rukovodstvo", "r1")
    for url in ("/admin/audit", "/admin/analytics"):
        assert c.get(url, follow_redirects=False).status_code in (403, 404)
    assert c.post(f"/admin/conversation/{VISA_UID}/reassign", data={"manager": "medina"},
                  follow_redirects=False).status_code in (403, 404, 422)


def test_assistant_reports_follow_the_same_rule():
    from app.admin.router import report_direction
    assert report_direction(_mgr("rukovodstvo"), "tours")[0] == "tours"
    assert report_direction(_mgr("rukovodstvo"), "tickets")[0] == "visa"
    assert report_direction(_mgr("medina"), "tours") == ("visa", [])
    assert report_direction(_mgr("admin"), "tickets")[0] == "tickets"
