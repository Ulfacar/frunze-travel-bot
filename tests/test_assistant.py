# -*- coding: utf-8 -*-
"""Помощник CRM, этап 1 (только чтение) — docs/task-crm-assistant-stage1.md.

Приёмка: A1 (тумблеры OFF — панель как раньше), A2 (визовый менеджер не получает
туры ни одним инструментом), A3 (нет записывающих инструментов). Модель здесь
подменена: проверяем путь данных и права, а не качество ответа (это A4/A5, замер).
"""
import asyncio
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.integrations.panel.store import get_conversation_store
from tests.test_panel import _clear_memory

VISA_UID = "getvisa:996700555001"
TOUR_UID = "frunze_tours:996700555002"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    import app.config
    from app import assistant
    from app.config import ManagerConfig
    from app.core import flags
    flags.reset()
    assistant.reset_cache()
    monkeypatch.setattr(app.config.settings, "managers", [
        ManagerConfig(login="admin", name="Admin", password="frunze", admin=True),
        ManagerConfig(login="medina", name="Медина", password="m1", admin=False),
        ManagerConfig(login="ademi", name="Адеми", password="a1", admin=False)])
    _clear_memory()
    store = get_conversation_store()
    for uid, funnel, name in ((VISA_UID, "visa", "Асель"), (TOUR_UID, "tours", "Асель Тур")):
        asyncio.run(store.add_message(uid, "client", "здравствуйте, сколько стоит?", channel="whatsapp"))
        asyncio.run(store.update_meta(uid, funnel=funnel, stage="greeting", qualification={"name": name}))
    yield
    flags.reset()
    assistant.reset_cache()


def _on(*logins):
    from app.core import flags
    asyncio.run(flags.set_flag("assistant_enabled", True))
    for login in logins:
        asyncio.run(flags.set_flag(f"assistant_enabled:{login}", True))


def _client(login, password):
    import app.main as main
    c = TestClient(main.app, base_url="https://testserver")
    assert c.post("/admin/login", data={"login": login, "password": password}).status_code == 200
    return c


def _mgr(login):
    from app.admin import router as ar
    from app.config import settings
    m = next(x for x in settings.manager_list() if x.login == login)
    return ar._manager_session(m)


def _req():
    from starlette.requests import Request
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [],
                    "query_string": b"", "session": {}})


# --- A1: тумблеры -----------------------------------------------------------------

def test_off_by_default_no_button_and_404():
    c = _client("medina", "m1")
    assert "asst-fab" not in c.get("/admin", follow_redirects=True).text
    assert c.post("/admin/assistant/ask", json={"q": "кто ждёт?"}).status_code == 404


def test_global_flag_alone_does_not_open_it_for_a_manager():
    """Пилот по людям: общий тумблер без личного — менеджеру закрыто, админу открыто."""
    from app import assistant
    _on()
    assert asyncio.run(assistant.allowed(_mgr("medina"))) is False
    assert asyncio.run(assistant.allowed(_mgr("admin"))) is True


def test_pilot_login_sees_the_button():
    _on("medina")
    c = _client("medina", "m1")
    for _ in range(2):          # и холодный, и тёплый кеш вида (урок «Отчётов» 28.11)
        assert "asst-fab" in c.get("/admin", follow_redirects=True).text
    other = _client("ademi", "a1")
    assert "asst-fab" not in other.get("/admin", follow_redirects=True).text
    assert other.post("/admin/assistant/ask", json={"q": "x"}).status_code == 404


def test_anonymous_is_rejected():
    import app.main as main
    _on("medina")
    c = TestClient(main.app, base_url="https://testserver")
    assert c.post("/admin/assistant/ask", json={"q": "x"}).status_code in (401, 303, 307)


# --- A2: права ----------------------------------------------------------------------

@pytest.mark.parametrize("login,own,foreign", [("medina", VISA_UID, TOUR_UID),
                                               ("ademi", TOUR_UID, VISA_UID)])
def test_every_tool_respects_the_direction(login, own, foreign):
    from app.assistant import tools
    m = _mgr(login)
    outputs = {}
    for name in ("waiting_clients", "find_client", "my_tasks", "where_is", "knowledge", "report_numbers"):
        outputs[name] = asyncio.run(tools.call(name, _req(), m, {"query": "Асель"}))
    outputs["client_summary_own"] = asyncio.run(tools.call("client_summary", _req(), m, {"id": own}))
    outputs["client_summary_foreign"] = asyncio.run(
        tools.call("client_summary", _req(), m, {"id": foreign}))
    assert own in outputs["find_client"]
    for name, text in outputs.items():
        assert foreign not in text, name
    assert "не найден" in outputs["client_summary_foreign"]
    assert "здравствуйте" in outputs["client_summary_own"]


def test_report_numbers_are_limited_to_own_direction():
    from app.assistant import tools
    from app.core import flags
    asyncio.run(flags.set_flag("panel_reports_enabled", True))
    out = json.loads(asyncio.run(tools.call("report_numbers", _req(), _mgr("medina"),
                                            {"direction": "tours"})))
    assert out["направление"] == "visa"          # просил туры — получил своё
    assert out["всего_карточек"] == 1


def test_phone_goes_out_masked():
    from app.assistant import tools
    text = asyncio.run(tools.call("find_client", _req(), _mgr("medina"), {"query": "5550"}))
    assert "996700555001" not in json.dumps(json.loads(text)["клиенты"][0]["номер"])
    assert "…5001" in text


# --- A3: только чтение ----------------------------------------------------------------

def test_the_tool_set_is_fixed_and_read_only():
    from app.assistant import tools
    assert set(tools.TOOLS) == {"waiting_clients", "find_client", "client_summary", "my_tasks",
                                "report_numbers", "where_is", "knowledge"}
    src = Path(tools.__file__).read_text(encoding="utf-8")
    for banned in (".commit(", ".add(", "set_flag", "add_message", "update_meta", "send_",
                   "takeover", ".complete(", ".cancel(", ".create("):
        assert banned not in src, banned


def test_where_links_point_to_real_routes():
    import app.main as main
    from app.assistant.where import WHERE
    paths = {getattr(r, "path", "") for r in main.app.routes}
    for row in WHERE:
        assert row["url"].split("?")[0] in paths, row["url"]


# --- цикл ---------------------------------------------------------------------------

def test_the_loop_calls_a_tool_and_returns_the_answer(monkeypatch):
    from app.agent import llm
    from app.assistant import agent
    calls = []

    async def fake_chat(system, messages, model=None, **kw):
        calls.append(messages)
        if len(calls) == 1:
            return {"content": [{"type": "tool_use", "id": "t1", "name": "waiting_clients",
                                 "input": {}}]}
        assert messages[-1]["content"][0]["type"] == "tool_result"
        assert VISA_UID in messages[-1]["content"][0]["content"]
        return {"content": [{"type": "text", "text": "Ждёт [Асель](/admin/conversation/x)"}]}

    async def available():
        return True
    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(llm, "llm_available", available)
    agent._used.clear()
    out = asyncio.run(agent.ask(_req(), _mgr("medina"), "кто ждёт?"))
    assert out == {"answer": "Ждёт [Асель](/admin/conversation/x)", "tools": ["waiting_clients"]}


def test_daily_limit(monkeypatch):
    from app.agent import llm
    from app.assistant import agent

    async def fake_chat(*a, **kw):
        return {"content": [{"type": "text", "text": "ок"}]}

    async def available():
        return True
    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(llm, "llm_available", available)
    monkeypatch.setattr(agent.settings, "assistant_daily_limit", 2)
    agent._used.clear()
    answers = [asyncio.run(agent.ask(_req(), _mgr("medina"), "q"))["answer"] for _ in range(3)]
    assert answers[:2] == ["ок", "ок"] and "Лимит" in answers[2]


def test_model_failure_is_a_polite_answer(monkeypatch):
    from app.agent import llm
    from app.assistant import agent

    async def boom(*a, **kw):
        raise RuntimeError("402")

    async def available():
        return True
    monkeypatch.setattr(llm, "chat", boom)
    monkeypatch.setattr(llm, "llm_available", available)
    agent._used.clear()
    assert "не ответил" in asyncio.run(agent.ask(_req(), _mgr("medina"), "q"))["answer"]


def test_the_panel_renders_only_admin_links():
    """Ответ модели печатается как ссылка только если адрес — наша панель."""
    tpl = Path("app/admin/templates/base.html").read_text(encoding="utf-8")
    js = re.search(r"function render\(t\)\{(.*?)\}", tpl).group(1)
    assert "\\/admin\\/" in js and "esc(t)" in js


# --- ревью 28.11 (Claude, без кросс-вендора) ------------------------------------------

def test_my_tasks_are_only_mine_even_for_full_admin(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from app.admin import router as ar
    from app.assistant import tools
    today = ar._bishkek_today()

    async def fake_fetch(manager, a, b, **kw):
        return [SimpleNamespace(manager_id="admin", user_id="", scheduled_date=today, kind="call",
                                comment="моя"),
                SimpleNamespace(manager_id="medina", user_id=VISA_UID, scheduled_date=today,
                                kind="call", comment="чужая")]
    monkeypatch.setattr(ar, "_fetch_calendar_tasks", fake_fetch)
    out = json.loads(asyncio.run(tools.call("my_tasks", _req(), _mgr("admin"), {})))
    assert out["сегодня"] == 1 and out["на_сегодня"][0]["комментарий"] == "моя"


def test_waiting_order_follows_the_fresh_first_flag(monkeypatch):
    from app.admin import router as ar
    from app.assistant import tools
    from app.core import flags
    seen = {}

    def spy(models, fresh_first=False):
        seen["fresh_first"] = fresh_first
        return models
    monkeypatch.setattr(ar, "_focus_sorted", spy)
    asyncio.run(flags.set_flag("panel_fresh_first_enabled", True))
    asyncio.run(tools.call("waiting_clients", _req(), _mgr("medina"), {}))
    assert seen["fresh_first"] is True


def test_only_json_is_accepted():
    _on("medina")
    c = _client("medina", "m1")
    assert c.post("/admin/assistant/ask", content="q=x",
                  headers={"Content-Type": "text/plain"}).status_code == 415


def test_a_phone_in_the_name_field_is_not_sent():
    from app.assistant import tools
    assert tools._name("+996 700 555 001", "996700555001") == ""
    assert tools._name("Асель", "996700555001") == "Асель"


def test_a_long_result_is_marked_truncated(monkeypatch):
    from app.assistant import tools

    async def big(request, manager, args):
        return {"x": "я" * 10000}
    monkeypatch.setitem(tools.TOOLS, "where_is", (big, tools.TOOLS["where_is"][1]))
    assert "ОБРЕЗАНО" in asyncio.run(tools.call("where_is", _req(), _mgr("medina"), {}))


def test_model_links_are_normalised_to_the_panel():
    """Замер 29.11 на проде: https://admin/…, домен и голый id вместо ссылки."""
    from app.assistant.agent import _fix_links
    assert _fix_links("[a](https://admin/conversation/getvisa:1)") == "[a](/admin/conversation/getvisa:1)"
    assert _fix_links("[b](https://crm.frunzetravel.com/admin)") == "[b](/admin)"
    assert _fix_links("[c](getvisa:996707666648)") == "[c](/admin/conversation/getvisa:996707666648)"
    assert _fix_links("[d](/admin/calendar)") == "[d](/admin/calendar)"
    assert _fix_links("[e](https://evil.example/x)") == "[e](https://evil.example/x)"   # не наша — останется текстом
