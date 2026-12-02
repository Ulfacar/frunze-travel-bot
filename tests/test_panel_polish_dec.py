"""Декабрьская шлифовка: синтетический рендер и ошибки, без сети и живой БД."""
import asyncio
import re
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

import app.admin.router as admin
from app.integrations.panel.store import ConversationView


TEMPLATES = Path(admin.__file__).parent / "templates"
FLAG = "panel_polish_dec_enabled"
TODAY = date(2026, 12, 3)
MANAGER = {"login": "medina", "name": "Тест", "admin": False}


def task(tid, day):
    return SimpleNamespace(id=tid, scheduled_at=None, scheduled_date=day,
                           user_id="getvisa:996700000000", status="planned",
                           ai_summary="", kind="call", priority="normal",
                           comment=f"synthetic-task-{tid}", direction="visa", manager_id="medina")


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(admin.settings, "crm_standalone_enabled", False)
    monkeypatch.setattr(admin, "current_manager", lambda request: MANAGER)
    monkeypatch.setattr(admin, "_bishkek_today", lambda: TODAY)
    monkeypatch.setattr(admin, "_conv_map", AsyncMock(return_value={}))
    request = Request({"type": "http", "method": "GET", "path": "/admin/calendar",
                       "headers": [], "query_string": b""})
    request.state.simple_on = True
    request.state.chat_redesign = True
    request.state.workday_on = True
    request.state.cases_write_on = True
    return request


@pytest.mark.parametrize("polish", [False, True])
@pytest.mark.parametrize("view", ["list", "day"])
def test_calendar_on_off(monkeypatch, setup, polish, view):
    rows = [task(1, TODAY - timedelta(days=1)), task(2, TODAY)]
    monkeypatch.setattr(admin, "_fetch_calendar_tasks", AsyncMock(return_value=rows))
    flag = AsyncMock(return_value=polish)
    monkeypatch.setattr(admin, "_media_flag", flag)
    response = asyncio.run(admin.calendar_view(setup, MANAGER, view=view))
    page = response.body.decode()
    flag.assert_awaited_once_with(FLAG)
    assert response.context["polish_on"] is polish  # survives the real chrome processor
    first, second = ("synthetic-task-2", "synthetic-task-1") if polish else ("synthetic-task-1", "synthetic-task-2")
    assert page.index(first) < page.index(second)
    if polish:
        folded = re.search(r'<details class="overdue-tasks">(.*?)</details>\s*\n', page, re.S)
        assert folded and 'Просрочено <span class="n">1</span>' in folded[1]
        assert page.index('<h2>Сегодня</h2>') < page.index('<details class="overdue-tasks">')
    else:
        assert 'class="overdue-tasks"' not in page
    if view == "list":
        assert ('href="https://wa.me/' in page) is polish
    # Tasks remain actionable, including those hidden in the collapsed section.
    for tid in (1, 2):
        assert f'/admin/calendar/task/{tid}/complete' in page
    assert ('.move .pop { position:static;' in page) is polish


@pytest.mark.parametrize("polish", [False, True])
@pytest.mark.parametrize("workday,cases", [(True, True), (False, True), (True, False), (False, False)])
def test_contract_under_header(setup, polish, workday, cases):
    setup.state.workday_on = workday
    setup.state.cases_write_on = cases
    conv = ConversationView(user_id="getvisa:996700000000", phone="996700000000", funnel="visa")
    response = admin.templates.TemplateResponse(setup, "_conversation.html", {
        "c": conv, "polish_on": polish, "manager": MANAGER, "tasks": [],
        "outcomes": [], "lost_reasons": [], "quick_replies": {},
    })
    page = response.body.decode()
    links = list(re.finditer(r'<a[^>]+href="[^" ]+/contract"[^>]*>', page))
    assert len(links) == int(workday and cases)
    if links:
        header_end = page.index('</header>')
        assert (links[0].start() > header_end) is polish
        if polish:
            assert links[0].start() < page.index('class="msgs', header_end)


@pytest.mark.parametrize("polish", [False, True])
@pytest.mark.parametrize("view", ["list", "day", "week"])
def test_failed_task_load_is_not_empty_calendar(monkeypatch, setup, polish, view):
    def unavailable():
        raise RuntimeError("synthetic database failure")

    monkeypatch.setattr(admin, "_domain_sessionmaker", unavailable)
    monkeypatch.setattr(admin, "_media_flag", AsyncMock(return_value=polish))
    response = asyncio.run(admin.calendar_view(setup, MANAGER, view=view))
    page = response.body.decode()
    assert response.context["tasks_load_error"] is True
    assert 'role="alert">Не удалось загрузить задачи — обновите страницу' in page
    for misleading in ("На сегодня дел нет", "На завтра пока ничего", "На этот день задач нет", "Все задачи на день закрыты"):
        assert misleading not in page


def test_runtime_flag_default_and_registration(monkeypatch):
    assert admin.settings.model_fields[FLAG].default is False
    assert admin.FEATURE_FLAGS[FLAG]["title"] == "Шлифовка панели (декабрь)"
    from app.core import flags
    get_flag = AsyncMock(return_value=True)
    monkeypatch.setattr(flags, "get_flag", get_flag)
    monkeypatch.setattr(admin.settings, FLAG, False)
    assert asyncio.run(admin._media_flag(FLAG)) is True
    get_flag.assert_awaited_once_with(FLAG, False)
    compose = (TEMPLATES.parents[2] / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'PANEL_POLISH_DEC_ENABLED: ${PANEL_POLISH_DEC_ENABLED:-false}' in compose


def js_function(source, name):
    start = source.index('    async function ' + name + '(')
    end = source.index('\n    }', start) + len('\n    }')
    return source[start:end]


def test_boards_check_http_errors():
    source = (TEMPLATES / "boards.html").read_text(encoding="utf-8")
    for name in ('onCardMoved', 'archiveConversation', 'archiveSelectedInbox', 'archiveNoiseInbox'):
        body = js_function(source, name)
        assert re.search(r'if\s*\(!r\.ok\)\s*throw', body), name
        assert 'catch' in body and 'boardActionStatus(' in body, name
    assert 'evt.from.insertBefore(card,' in js_function(source, 'onCardMoved')
    assert 'id="board-action-status" role="status"' in source


@pytest.mark.parametrize("failure", ["http", "network"])
def test_failed_move_restores_original_position(failure):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable for synthetic JS execution')
    source = (TEMPLATES / "boards.html").read_text(encoding="utf-8")
    script = r'''
const assert = require('node:assert/strict');
let _dragging = false, _suppressCardClickUntil = 0, status = '', refreshed = false;
const window = {};
const document = {querySelector() { refreshed = true; return null; }};
function boardActionStatus(message) { status = message; }
const from = {insertBefore(item, next) { this.restored = [item, next]; }};
const next = {parentNode: from};
const card = {_boardNextSibling: next, getAttribute() { return 'synthetic'; }};
const to = {closest() { return {getAttribute() { return 'new'; }}; }};
const evt = {from, to, item: card};
'''
    script += ('\nasync function fetch() { throw new Error("offline"); }\n' if failure == 'network'
               else '\nasync function fetch() { return {ok:false, status:403}; }\n')
    script += js_function(source, 'onCardMoved')
    script += r'''
(async () => {
  await onCardMoved(evt);
  assert.deepEqual(from.restored, [card, next]);
  assert.ok(status.length > 0);
  assert.equal(refreshed, false);
  assert.equal(window.__boardDragging, false);
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
