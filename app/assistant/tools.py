"""Инструменты помощника — ТОЛЬКО чтение, права того, кто спросил.

Каждый инструмент — тонкая обёртка над кодом панели, которая уже фильтрует данные по
менеджеру (`_visible_models`, `_can_view_conversation`, `_fetch_calendar_tasks`,
`_filter_conversations`). Своей логики доступа здесь нет: если панель не покажет
человеку клиента, помощник тоже не покажет.

Модуль намеренно не импортирует ни одного записывающего сервиса (тест это проверяет).
В LLM уходит: поле «номер» — последние 4 цифры, но id и ссылка содержат полный номер
(getvisa:996…), плюс анкета, сводка и тексты сообщений. Так оставлено на пилот решением
Алана 29.11; маскировать по-настоящему — токен вместо id (ревью 29.11, Fable).
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from fastapi import Request

from app.assistant.where import WHERE

MAX_LIST = 10
MAX_RESULT_CHARS = 6000


def _mask(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return f"…{digits[-4:]}" if len(digits) >= 4 else ""


def _link(user_id: str) -> str:
    # Полная страница клиента — /admin?open=<id>, как во всех списках панели.
    # /admin/conversation/<id> — это кусок для подгрузки (HTMX): по прямой ссылке
    # открывался голый фрагмент без меню. Найдено проверкой в браузере 29.11.
    return f"/admin?open={quote(user_id, safe=':')}"


def _name(name: str, phone: str) -> str:
    """Имя без номера: карточка без имени показывает номер — его в LLM не отдаём."""
    name = (name or "").strip()
    if not name or name == phone or len(re.sub(r"\D", "", name)) >= 6:
        return ""
    return name


def _row(m: dict) -> dict:
    return {
        "id": m["user_id"], "имя": _name(m.get("name") or "", m.get("phone") or ""),
        "номер": _mask(m["phone"]), "направление": m.get("funnel_label") or "",
        "ведёт": m.get("assigned_to") or "бот/никто",
        "ждёт": m.get("wait_label") or "", "последнее": (m.get("last_text") or "")[:140],
        "кто_писал_последним": m.get("last_sender") or "", "ссылка": _link(m["user_id"]),
    }


async def waiting_clients(request: Request, manager: dict, args: dict) -> dict:
    from app.admin.router import _focus_sorted, _media_flag, _visible_models
    models = await _visible_models(request, manager)
    # Тот же порядок, что на «Главной» (ревью 28.11): иначе брошенные лиды снова наверху.
    ranked = _focus_sorted(models, fresh_first=await _media_flag("panel_fresh_first_enabled"))
    try:
        limit = max(1, min(int(args.get("limit") or MAX_LIST), MAX_LIST))
    except (TypeError, ValueError):
        limit = MAX_LIST
    # Замер 29.11: одним списком с общим счётом модель называла «свежими» тех, кто ждёт
    # двое суток. Отдаём два списка — перепутать нечего.
    fresh = [m for m in ranked if (m.get("last_min") or 0) < 24 * 60]
    old = [m for m in ranked if (m.get("last_min") or 0) >= 24 * 60]
    return {"ждут_меньше_суток": len(fresh), "ждут_дольше_суток": len(old),
            "свежие": [_row(m) for m in fresh[:limit]],
            "давние_первые": [_row(m) for m in old[:3]],
            "экран": "/admin/focus"}


async def find_client(request: Request, manager: dict, args: dict) -> dict:
    from app.admin.router import _visible_models
    q = str(args.get("query") or "").strip().lower()
    if len(q) < 2:
        return {"ошибка": "нужно имя или хотя бы 2 символа (цифры номера)"}
    digits = re.sub(r"\D", "", q)
    found = []
    for m in await _visible_models(request, manager):
        name = (m.get("name") or "").lower()
        phone = re.sub(r"\D", "", m.get("phone") or "")
        if (q in name) or (len(digits) >= 4 and digits in phone):
            found.append(m)
    found.sort(key=lambda m: m.get("last_min") if m.get("last_min") is not None else 1e9)
    return {"найдено": len(found), "клиенты": [_row(m) for m in found[:5]]}


async def client_summary(request: Request, manager: dict, args: dict) -> dict:
    from app.admin.router import _can_view_conversation
    from app.integrations.panel.store import get_conversation_store
    uid = str(args.get("id") or "").strip()
    conv = await get_conversation_store().get(uid) if uid else None
    if conv is None or not _can_view_conversation(conv, manager):
        # Тот же ответ, что и для несуществующего: не подтверждаем чужого клиента.
        return {"ошибка": "клиент не найден — сначала find_client"}
    q = conv.qualification or {}
    msgs = [{"кто": m.sender, "текст": (m.text or "")[:200],
             "когда": m.created_at.isoformat(timespec="minutes") if m.created_at else ""}
            for m in (conv.messages or [])[-6:]]
    # Ссылка первой и длинные поля урезаны: при обрезке JSON на MAX_JSON теряется хвост,
    # а не ссылка и не последние сообщения (ревью 29.11).
    return {
        "ссылка": _link(conv.user_id),
        "имя": _name(q.get("name") or "", conv.phone or ""), "номер": _mask(conv.phone or conv.user_id),
        "направление": conv.funnel or "", "этап": conv.stage, "исход": conv.outcome or "",
        "ведёт": conv.assigned_to or "", "бот_молчит": bool(conv.intercepted),
        "анкета": {k: str(v)[:200] for k, v in q.items()
                   if k not in ("name", "phone") and v not in ("", None)},
        "сводка_ии": (conv.ai_summary or "")[:600],
        "следующий_шаг": (conv.manager_next_step or "")[:300],
        "последние_сообщения": msgs,
    }


async def my_tasks(request: Request, manager: dict, args: dict) -> dict:
    from app.admin.router import _bishkek_today, _conv_map, _fetch_calendar_tasks
    today = _bishkek_today()
    login = str(manager.get("login") or "").strip().lower()
    # «Мои» — именно мои: полному админу `_fetch_calendar_tasks` отдаёт задачи всех (ревью 28.11).
    tasks = [t for t in await _fetch_calendar_tasks(manager, today, today + timedelta(days=7))
             if (t.manager_id or "").strip().lower() == login]
    names = await _conv_map({t.user_id for t in tasks if t.user_id}, manager)

    def view(t) -> dict:
        c = names.get(t.user_id)
        name = ((c.qualification or {}).get("name") if c else "") or ""
        return {"когда": t.scheduled_date.isoformat(), "что": t.kind, "клиент": name,
                "комментарий": (t.comment or "")[:120],
                "ссылка": _link(t.user_id) if c else "/admin/calendar"}
    overdue = [t for t in tasks if t.scheduled_date < today]
    now = [t for t in tasks if t.scheduled_date == today]
    later = [t for t in tasks if t.scheduled_date > today]
    return {"просрочено": len(overdue), "сегодня": len(now), "на_неделе": len(later),
            "просроченные": [view(t) for t in overdue[:MAX_LIST]],
            "на_сегодня": [view(t) for t in now[:MAX_LIST]], "экран": "/admin/calendar"}


async def report_numbers(request: Request, manager: dict, args: dict) -> dict:
    from datetime import date
    from app.admin.router import (DEFAULT_DIRECTION, DIRECTION_KEYS, _bishkek_today,
                                  _direction_from_scope, _domain_sessionmaker,
                                  _filter_conversations, _manager_bot_scope, _media_flag)
    from app.integrations.panel.reports import compute_reports
    from app.integrations.panel.store import get_conversation_store
    if not await _media_flag("panel_reports_enabled"):
        return {"ошибка": "отчёты выключены"}
    scope_dir = _direction_from_scope(_manager_bot_scope(manager))
    wanted = str(args.get("direction") or "")
    # Менеджер со скоупом видит только своё направление — как на странице отчётов.
    direction = scope_dir or (wanted if wanted in DIRECTION_KEYS else DEFAULT_DIRECTION)
    # Полная история тяжёлая (20.10: 100% CPU) — в пределах одного вопроса считаем раз.
    memo = getattr(request.state, "assistant_reports", None)
    if memo is None:
        memo = {}
        request.state.assistant_reports = memo
    if direction in memo:
        return memo[direction]
    convs = _filter_conversations(await get_conversation_store().all_conversations(), manager)
    tasks = []
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        async with _domain_sessionmaker()() as s:
            tasks = await CalendarTaskService.list_all(
                s, date_from=date(2020, 1, 1), date_to=_bishkek_today() + timedelta(days=730))
    except Exception:  # noqa: BLE001 — без задач отчёт всё равно отвечает
        pass
    data = compute_reports(convs, tasks, direction=direction)
    data["экран"] = f"/admin/reports?direction={direction}"
    for key in ("источники", "клиенты_по_странам", "причины_закрытия"):
        if isinstance(data.get(key), dict):
            data[key] = dict(list(data[key].items())[:15])
    memo[direction] = data
    return data


async def where_is(request: Request, manager: dict, args: dict) -> dict:
    return {"карта": WHERE}


async def knowledge(request: Request, manager: dict, args: dict) -> dict:
    from app.agent.prompts.knowledge import TOURS_FAQ, VISA_FAQ
    from app.core.branding import VISA_SERVICE_PRICES
    topic = str(args.get("topic") or "visa")
    if topic == "tours":
        return {"источник": "база знаний туров (app/agent/prompts/knowledge.py)", "текст": TOURS_FAQ}
    return {"источник": "прайс и база знаний виз (branding.py, knowledge.py)",
            # Замер 29.11: правило в промпте Haiku пропускал — кладём его рядом с цифрами.
            "правило": ("Перечисли строки прайса как есть. НЕ складывай в «итого», НЕ упоминай "
                        "депозит и суммы на счёте, НЕ обещай выдачу."),
            "прайс_услуг": VISA_SERVICE_PRICES, "текст": VISA_FAQ}


TOOLS: dict[str, tuple[Any, dict]] = {
    "waiting_clients": (waiting_clients, {
        "description": "Кто из клиентов ждёт ответа, в порядке очереди (дольше ждёт — выше).",
        "input_schema": {"type": "object", "properties": {"limit": {"type": "integer"}}}}),
    "find_client": (find_client, {
        "description": "Найти клиента по имени или цифрам номера. Возвращает id для client_summary.",
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                         "required": ["query"]}}),
    "client_summary": (client_summary, {
        "description": "Карточка клиента по id из find_client/waiting_clients: этап, кто ведёт, анкета, последние сообщения.",
        "input_schema": {"type": "object", "properties": {"id": {"type": "string"}},
                         "required": ["id"]}}),
    "my_tasks": (my_tasks, {
        "description": "Задачи того, кто спрашивает: просроченные, на сегодня, на неделю.",
        "input_schema": {"type": "object", "properties": {}}}),
    "report_numbers": (report_numbers, {
        "description": "Цифры отчёта: новые лиды за день/неделю/месяц, источники, страны, по менеджерам, задачи, причины закрытия.",
        "input_schema": {"type": "object", "properties": {
            "direction": {"type": "string", "enum": ["visa", "tours", "tickets"]}}}}),
    "where_is": (where_is, {
        "description": "Где в панели сделать действие (и как это называлось в Битриксе).",
        "input_schema": {"type": "object", "properties": {}}}),
    "knowledge": (knowledge, {
        "description": "Прайс и база знаний агентства. Цены, документы и сроки — ТОЛЬКО отсюда.",
        "input_schema": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": ["visa", "tours"]}}}}),
}


def schemas() -> list[dict]:
    return [{"name": name, **spec} for name, (_, spec) in TOOLS.items()]


async def call(name: str, request: Request, manager: dict, args: dict) -> str:
    entry = TOOLS.get(name)
    if entry is None:
        return json.dumps({"ошибка": f"нет инструмента {name}"}, ensure_ascii=False)
    try:
        result = await entry[0](request, manager, args or {})
    except Exception:  # noqa: BLE001 — сбой инструмента не роняет ответ
        import logging
        logging.getLogger(__name__).warning("assistant tool %s failed", name, exc_info=True)
        result = {"ошибка": "данные сейчас не прочитались"}
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_RESULT_CHARS:
        # Не режем JSON посередине молча: модель должна знать, что данные неполные.
        text = text[:MAX_RESULT_CHARS] + " …[ОБРЕЗАНО: данные неполные, назови это в ответе]"
    return text
