"""Роутер админ-панели (FastAPI + Jinja2 + HTMX).

Канбан-доски диалогов, полный контекст переписки, перехват (бот замолкает),
ответ менеджера клиенту, исход сделки. Аккаунты менеджеров — сессия (cookie),
список логинов в settings.managers. Действия пишутся в аудит-лог.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from urllib.parse import quote
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)
from fastapi.templating import Jinja2Templates

from app.agent.llm import chat, llm_enabled
from app.channels import outbound
from app.config import settings
from app.core import budget
from app.core.branding import quick_replies_for
from app.core.intercept import set_intercept
from app.core.leadstate import HUMAN_STAGES, STAGE_TO_COLUMN, is_noise, is_silent
from app.core.manager_scope import BOT_SCOPE_BY_MANAGER, bot_scope_for
from app.core.own_outbound import mark_own
from app.integrations.panel.store import get_conversation_store

log = logging.getLogger("admin")

# Кэш тумблеров вида. Без него каждый запрос панели — включая `/stats` каждые 10 секунд
# с каждой открытой вкладки и каждый htmx-партиал — открывал в PG отдельные сессии. Вид меняется
# раз в месяц, пять секунд задержки на переключение тумблера никто не заметит.
# В ключ кэша входят дефолты из настроек: поменялись они — кэш недействителен. Иначе
# переключение тумблера в env (и подмена настроек в тестах) пять секунд не замечалось бы.
_LOOK_TTL = 5.0
_look_cache: dict[str, object] = {"at": 0.0, "key": None, "new_look": None,
                                  "focus_on": None, "chat_redesign": None,
                                  "workday_on": None, "cases_write_on": None,
                                  "simple_on": None, "manual_lead_on": None,
                                  "send_unknown_on": None, "bitrix_archive_on": None,
                                  "pilot_summary_on": None, "reports_on": None}


async def _load_new_look(request: Request) -> None:
    """Прочитать тумблер вида и положить в `request.state`.

    Зависимость роутера, а не десять правок в обработчиках: `_chrome` синхронный и
    `await` не умеет, а флаг живёт в базе и обязан переключаться без выкатки. Висит на
    уровне APIRouter — выполняется для каждой страницы панели ровно один раз.
    """
    import time

    from app.core import flags as _flags
    now = time.monotonic()
    key = (bool(settings.admin_new_look_enabled), bool(settings.admin_focus_enabled),
           bool(settings.admin_chat_redesign_enabled),
           # Четвёртым — иначе подмена флага в тестах не видна весь TTL, и гейт флапает.
           bool(settings.admin_workday_enabled), bool(settings.service_cases_enabled),
           bool(settings.panel_simple_mode_enabled),
           bool(settings.panel_missing_cards_enabled),
           bool(settings.panel_manual_lead_enabled),
           bool(settings.panel_send_unknown_status_enabled),
           bool(settings.panel_bitrix_archive_enabled),
           bool(settings.panel_pilot_summary_enabled))
    # Помощник решается по человеку (общий тумблер + пилотный логин, свой кеш 30 с) и
    # ДО ветки кеша вида: она выходит из функции раньше — так 28.11 терялись «Отчёты».
    from app import assistant as _assistant
    request.state.assistant_on = await _assistant.allowed(current_manager(request))
    request.state.send_once_on = (not settings.crm_standalone_enabled
                                  and await _media_flag("panel_send_once_enabled"))
    if (_look_cache["key"] == key and _look_cache["new_look"] is not None
            and now - float(_look_cache["at"]) < _LOOK_TTL):
        request.state.new_look = bool(_look_cache["new_look"])
        request.state.focus_on = bool(_look_cache["focus_on"])
        request.state.chat_redesign = bool(_look_cache["chat_redesign"])
        request.state.workday_on = bool(_look_cache["workday_on"])
        request.state.cases_write_on = bool(_look_cache["cases_write_on"])
        request.state.simple_on = bool(_look_cache["simple_on"])
        request.state.missing_cards_on = bool(_look_cache["missing_cards_on"])
        request.state.manual_lead_on = bool(_look_cache["manual_lead_on"])
        request.state.send_unknown_on = bool(_look_cache["send_unknown_on"])
        request.state.bitrix_archive_on = bool(_look_cache["bitrix_archive_on"])
        request.state.pilot_summary_on = bool(_look_cache["pilot_summary_on"])
        request.state.reports_on = bool(_look_cache["reports_on"])
        return
    try:
        new_look = await _flags.get_flag("admin_new_look_enabled",
                                        settings.admin_new_look_enabled)
        focus_on = await _flags.get_flag("admin_focus_enabled", settings.admin_focus_enabled)
        chat_redesign = await _flags.get_flag("admin_chat_redesign_enabled",
                                            settings.admin_chat_redesign_enabled)
        workday_on = await _flags.get_flag("admin_workday_enabled",
                                           settings.admin_workday_enabled)
        cases_write_on = await _flags.get_flag("service_cases_enabled",
                                               settings.service_cases_enabled)
        simple_on = await _flags.get_flag("panel_simple_mode_enabled",
                                          settings.panel_simple_mode_enabled)
        missing_cards_on = await _flags.get_flag("panel_missing_cards_enabled",
                                                 settings.panel_missing_cards_enabled)
        # «Новый клиент» в меню. Отдельная CRM — своя форма (`crm_intake`), не эта.
        manual_lead_on = (not settings.crm_standalone_enabled) and await _flags.get_flag(
            "panel_manual_lead_enabled", settings.panel_manual_lead_enabled)
        send_unknown_on = await _flags.get_flag("panel_send_unknown_status_enabled",
                                                settings.panel_send_unknown_status_enabled)
        bitrix_archive_on = (not settings.crm_standalone_enabled) and await _flags.get_flag(
            "panel_bitrix_archive_enabled", settings.panel_bitrix_archive_enabled)
        pilot_summary_on = (not settings.crm_standalone_enabled) and await _flags.get_flag(
            "panel_pilot_summary_enabled", settings.panel_pilot_summary_enabled)
        reports_on = await _flags.get_flag("panel_reports_enabled",
                                           settings.panel_reports_enabled)
        _look_cache.update({"at": now, "key": key, "new_look": new_look,
                            "focus_on": focus_on, "chat_redesign": chat_redesign,
                            "workday_on": workday_on,
                            "cases_write_on": cases_write_on,
                            "simple_on": simple_on,
                            "missing_cards_on": missing_cards_on,
                            "manual_lead_on": manual_lead_on,
                            "send_unknown_on": send_unknown_on,
                            "bitrix_archive_on": bitrix_archive_on,
                            "pilot_summary_on": pilot_summary_on,
                            "reports_on": reports_on})
    except Exception:  # noqa: BLE001 — база моргнула: показываем прежний вид, не 500
        new_look, focus_on = (bool(settings.admin_new_look_enabled),
                              bool(settings.admin_focus_enabled))
        chat_redesign = bool(settings.admin_chat_redesign_enabled)
        workday_on = bool(settings.admin_workday_enabled)
        cases_write_on = bool(settings.service_cases_enabled)
        simple_on = bool(settings.panel_simple_mode_enabled)
        missing_cards_on = bool(settings.panel_missing_cards_enabled)
        manual_lead_on = False
        send_unknown_on = False
        bitrix_archive_on = False
        pilot_summary_on = False
        reports_on = False
    request.state.new_look = bool(new_look)
    request.state.focus_on = bool(focus_on)
    request.state.chat_redesign = bool(chat_redesign)
    request.state.workday_on = bool(workday_on)
    request.state.cases_write_on = bool(cases_write_on)
    request.state.simple_on = bool(simple_on)
    request.state.missing_cards_on = bool(missing_cards_on)
    request.state.manual_lead_on = bool(manual_lead_on)
    request.state.send_unknown_on = bool(send_unknown_on)
    request.state.bitrix_archive_on = bool(bitrix_archive_on)
    request.state.pilot_summary_on = bool(pilot_summary_on)
    # 28.11.2026: без этой строки «Отчёты» пропадали из меню на каждом запросе, который
    # обновлял кеш, — видны были только запросы из кеша.
    request.state.reports_on = bool(reports_on)


router = APIRouter(prefix="/admin", tags=["admin"],
                   dependencies=[Depends(_load_new_look)])
def _pilot_summary_visible(manager) -> bool:
    from app.admin.pilot_summary import allowed_directions
    return bool(manager) and bool(allowed_directions(manager))


def _chrome(request: Request) -> dict:
    """Общий контекст шапки для КАЖДОГО шаблона: кто вошёл, админ ли, направление.

    Через context_processor, а не десятью правками в обработчиках: именно расхождение
    шапки от страницы к странице и дало десять самостоятельных документов, пять
    вариантов плитки-числа и шесть вариантов кнопки.
    """
    manager = current_manager(request)
    is_admin = manager is not None and _manager_bot_scope(manager) is None
    direction = current_direction(request, manager) if manager else DEFAULT_DIRECTION
    # `directions` (переключатель) здесь НЕ отдаём: он зависит от рантайм-флага, а
    # context_processor синхронный и `await` не умеет. Его передаёт `index()`.
    return {"manager": manager, "is_admin": is_admin, "direction": direction,
            # Свои направления — для вкладок доски в простом режиме (общий вход 30.11).
            "own_directions": manager_directions(manager),
            "standalone_crm": settings.crm_standalone_enabled,
            "crm_bot_mode": settings.crm_standalone_enabled and settings.crm_data_mode == "bot",
            "direction_label": dict(DIRECTIONS).get(direction, direction),
            # Тумблеры кладёт сюда `_load_new_look` (зависимость роутера).
            "new_look": bool(getattr(request.state, "new_look",
                                     settings.admin_new_look_enabled)),
            "focus_on": bool(getattr(request.state, "focus_on",
                                     settings.admin_focus_enabled)),
            # Простой режим: вторичные действия прячутся до того, как станут нужны.
            "simple_on": bool(getattr(request.state, "simple_on",
                                      settings.panel_simple_mode_enabled)),
            # Ссылка на список «нет карточки в Bitrix» — только когда экран включён.
            "missing_cards_on": bool(getattr(request.state, "missing_cards_on",
                                             settings.panel_missing_cards_enabled)),
            # «Новый клиент» (звонок, офис, Instagram) — `app/admin/clients.py`.
            "manual_lead_on": bool(getattr(request.state, "manual_lead_on", False)),
            # Статус «неизвестно» у ручного сообщения (MSG-02) — `app/admin/send_unknown.py`.
            "send_unknown_on": bool(getattr(request.state, "send_unknown_on", False)),
            "send_once_on": bool(getattr(request.state, "send_once_on", False)),
            # «Архив Битрикса» в «Ещё» у админа — `app/admin/bitrix_archive.py`.
            "bitrix_archive_on": bool(getattr(request.state, "bitrix_archive_on", False)),
            # «Сводка пилота» — полному админу и руководителю направления (`pilot_summary.py`).
            # Проверка прав относится к сводке. 12.11 строку отчётов вставили между
            # флагом и `and`, и проверка уехала к отчётам: обычный менеджер видел
            # «Сводку пилота» в меню и получал 403. Отчёты — менеджеру тоже (см. `reports`).
            "pilot_summary_on": bool(getattr(request.state, "pilot_summary_on", False))
                                and _pilot_summary_visible(manager),
            "reports_on": bool(getattr(request.state, "reports_on", False)),
            "assistant_on": bool(getattr(request.state, "assistant_on", False)),
            "chat_redesign": bool(getattr(request.state, "chat_redesign",
                                          settings.admin_chat_redesign_enabled)),
            "workday_on": bool(getattr(request.state, "workday_on",
                                       settings.admin_workday_enabled)),
            # Гейт ЗАПИСИ, отдельный от показа экрана: можно включить просмотр на
            # реальных данных, не открывая операции над услугами и деньгами.
            "cases_write_on": bool(getattr(request.state, "cases_write_on",
                                           settings.service_cases_enabled))}


# Лямбда, а не ссылка: `_chrome` и его зависимости объявлены ниже в файле, а
# процессор вызывается на каждый ответ, то есть уже после загрузки модуля.
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"),
                            context_processors=[lambda r: _chrome(r)])
# Отметка попытки для кнопки «Отправить ещё раз» у `unknown` (MSG-02, `send_unknown.py`).
templates.env.globals["unknown_seen"] = lambda message_id: __import__(
    "app.admin.send_unknown", fromlist=["seen_token"]).seen_token(message_id)

# Доски (вкладки) — по воронкам. Визы и Туры основные, Билеты — третья.
FUNNELS = [("visa", "Визы"), ("tours", "Туры"), ("tickets", "Билеты")]

# Направление = рабочее пространство бренда. Требование Алана 01.10.2026: «лучше
# разделить туры и визы, невозможно читать» — держать два потока в одном списке
# нельзя. Менеджер направление НЕ выбирает: оно выводится из его бота
# (`manager_scope.BOT_SCOPE_BY_MANAGER`). Полный админ переключает явно, выбор живёт
# в сессии. Новых правил доступа это не вводит — фильтрация по-прежнему на скоупе.
DIRECTIONS = [("visa", "GetVisa · визы"), ("tours", "Frunze Travel · туры"),
              ("tickets", "Билеты")]
DIRECTION_KEYS = {key for key, _ in DIRECTIONS}
DEFAULT_DIRECTION = "visa"
# Короткие ярлыки воронок для бейджа в инбоксе/поиске (где смешаны все воронки).
FUNNEL_LABELS = {"visa": "Визы", "tours": "Туры", "tickets": "Билеты"}
# Человеческие названия этапов для строки контекста в шапке чата. Менеджер должен
# понимать, где клиент, не открывая меню: «Визы · квалификация» читается, а
# «visa · qualification» — нет.
STAGE_LABELS = {"greeting": "первый контакт", "qualification": "квалификация",
                "progress": "подбор", "office": "визит в офис",
                "manager": "у менеджера", "follow_up": "дожим",
                "new": "новый", "done": "завершён"}
FAQ_TABS = FUNNELS + [("common", "Общие")]

# Колонки канбана и маппинг внутренних стадий диалога в колонку.
BOARD_COLUMNS = [
    ("greeting", "Новый"),
    ("qualification", "Квалификация"),
    ("progress", "Подбор / оценка"),
    ("office", "В офис / консультация"),
    ("manager", "У менеджера"),
    ("silent", "Молчат (на дожим)"),
    ("follow_up", "Повторное касание"),
]

# Колонки ПО НАПРАВЛЕНИЮ — решение Алана 11.11.2026 по ответам Медины (вопрос 1).
# Доска была одна на все направления, и визовая воронка в ней не читалась: у виз нет
# «подбора», зато есть консультация и касания, а порядок другой.
#
# Стадии НЕ новые: это те же ключи колонок, только названия и порядок визовые. Так
# сделано намеренно — её «В работе» это наша `qualification` («менеджер связался и
# уточняет»), а «Консультация» это `progress`. Новая стадия потребовала бы правки
# машины состояний и всех детекторов, которые по стадиям судят; если Медина скажет,
# что «В работе» и «Квалификация» у неё разные вещи — тогда и добавим.
#
# Три касания одной колонкой — рекомендация исполнителя: у неё это три стадии, но
# три колонки заняли бы треть доски ради номера касания, который уже есть на
# карточке (`followup_pings`). Ждём её ответа; поменять состав — одна правка здесь.
BOARD_COLUMNS_BY_FUNNEL = {
    "visa": [
        ("greeting", "Новый лид"),
        ("qualification", "В работе"),
        ("progress", "Консультация"),
        ("silent", "Ожидаем ответ"),
        ("follow_up", "Касания"),
        ("office", "Записан в офис"),
        ("manager", "У менеджера"),
    ],
}


def board_columns_for(funnel: str, *, by_direction: bool) -> list[tuple[str, str]]:
    """Набор колонок доски. Флаг OFF — общий набор, как было до 11.11.2026.

    Ключи колонок у всех наборов одни и те же, поэтому `COLUMN_TO_STAGE`,
    `STAGE_TO_COLUMN` и перенос карточки мышью не зависят от выбора набора.
    """
    if not by_direction:
        return BOARD_COLUMNS
    return BOARD_COLUMNS_BY_FUNNEL.get(funnel or "", BOARD_COLUMNS)
# Обратный маппинг для ручного переноса (drag-and-drop): колонка → каноническая стадия.
# Стадии-ключи = ключи колонок, чтобы карточка осталась в той колонке, куда её положили.
COLUMN_TO_STAGE = {key: key for key, _ in BOARD_COLUMNS if key != "silent"}

# Колонка «давние» (просьба Алана 30.11.2026): диалоги, где последнее сообщение старше
# `board_stale_days`, уходят из рабочих колонок в отдельную последнюю, чтобы не мешать
# новым и актуальным. Это НЕ стадия: в `COLUMN_TO_STAGE` её нет, перенос мышью туда
# отклоняется, стадия диалога не меняется. Клиент написал снова — карточка сама
# вернулась в свою колонку. Тумблер `board_stale_column_enabled`, дефолт OFF.
STALE_COLUMN = "stale"

# Палитра градиентов для аватаров (детерминированно по имени/номеру).
AVATAR_GRADIENTS = [
    "linear-gradient(135deg,#2dd4bf,#0d9488)",
    "linear-gradient(135deg,#818cf8,#4f46e5)",
    "linear-gradient(135deg,#c084fc,#7c3aed)",
    "linear-gradient(135deg,#fbbf24,#d97706)",
    "linear-gradient(135deg,#fb7185,#e11d48)",
    "linear-gradient(135deg,#38bdf8,#0284c7)",
    "linear-gradient(135deg,#34d399,#059669)",
]
WAIT_WARM_MIN = 5    # клиент ждёт дольше — карточка теплеет
WAIT_HOT_MIN = 20    # ждёт долго — горит

# Исходы диалога для ручной отметки менеджером.
OUTCOMES = [("won", "✅ Оплатил"), ("office", "🏢 Дошёл в офис"), ("lost", "❌ Слился")]

# Причины закрытия лида — дословно восемь пунктов Медины (ответы 11.11.2026, вопрос 5).
# Она просила НЕ заводить отдельную стадию «некачественный клиент», а спрашивать
# причину у отказа: «Лучше сделать отдельные причины закрытия лида». Порядок её.
LOST_REASONS = [
    ("no_answer", "Не отвечает"),
    ("not_interested", "Не заинтересован"),
    ("price", "Высокая стоимость услуг"),
    ("changed_mind", "Передумал оформлять визу"),
    ("competitor", "Обратился в другую компанию"),
    ("not_eligible", "Не подходит по требованиям"),
    ("spam", "Ошибочное обращение или спам"),
    ("postponed", "Отложил поездку"),
]
_LOST_REASON_LABELS = dict(LOST_REASONS)

# Поля визовой карточки (ответ Медины 6: «отдельные поля вместо свободной анкеты»,
# и вопрос 21: отчёт «клиенты по странам»). Заполняет менеджер руками: автозаполнения
# из переписки нет, потому что замер 12.11.2026 на 2418 боевых визовых диалогах показал,
# что туровый разбор даёт для виз мусор — страны «Турция/Таиланд» (куда визы
# кыргызстанцу не нужны: это пересказ прошлых поездок) и даты в 2027 году.
#
# Справочник типов — закрытый, как у причин закрытия: свободный ввод убивает
# группировку в отчёте, ради которой поля и заводились.
VISA_TYPES = [
    ("tourist", "Туристическая"),
    ("guest", "Гостевая"),
    ("work", "Рабочая"),
    ("study", "Учебная"),
    ("business", "Деловая"),
    ("transit", "Транзитная"),
    ("medical", "Лечение"),
    ("immigration", "Иммиграционная"),
]
_VISA_TYPE_LABELS = dict(VISA_TYPES)

# Гражданство: список, а не свободная строка, по той же причине. КР первым — это
# подавляющее большинство клиентов бишкекского агентства; в замере гражданство назвали
# прямо всего 9 клиентов из 2418, так что угадывать его по переписке нечем.
VISA_CITIZENSHIPS = [
    ("KG", "Кыргызстан"),
    ("RU", "Россия"),
    ("KZ", "Казахстан"),
    ("UZ", "Узбекистан"),
    ("TJ", "Таджикистан"),
    ("other", "Другое"),
]
_VISA_CITIZENSHIP_LABELS = dict(VISA_CITIZENSHIPS)

# Валюты из визового прайса (официальный прайс: 250$ / 100€ и т.д.).
VISA_CURRENCIES = ["USD", "EUR", "KGS", "RUB"]

# BOT_SCOPE_BY_MANAGER now lives in app.core.manager_scope (shared with scheduler jobs);
# re-exported via the import above so existing references keep working.


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _minutes_since(dt: datetime | None, now: datetime) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # SQLite отдаёт naive — считаем UTC
    return max(0.0, (now - dt).total_seconds() / 60)


def _initials(name: str | None, user_id: str) -> str:
    if name:
        parts = name.split()
        if len(parts) >= 2:
            return (parts[0][:1] + parts[1][:1]).upper()
        return name[:2].upper()
    return user_id[-2:]


def _avatar(user_id: str) -> str:
    return AVATAR_GRADIENTS[sum(user_id.encode()) % len(AVATAR_GRADIENTS)]


def _time_label(mins: float | None) -> str:
    if mins is None:
        return ""
    if mins < 1:
        return "сейчас"
    if mins < 60:
        return f"{int(mins)} мин"
    if mins < 1440:
        return f"{int(mins // 60)} ч"
    return f"{int(mins // 1440)} дн"


def _card_model(conv, now: datetime) -> dict:
    """Обогащённая карточка для доски: аватар, сигналы срочности, время, «кто ведёт»."""
    name = conv.qualification.get("name")
    phone = conv.phone or conv.user_id
    since = _minutes_since(conv.last_message_at, now)
    # «Клиент ждёт» = последним писал клиент и ему ещё не ответили (ни бот, ни менеджер).
    waiting = conv.last_sender == "client"
    wait_min = since if waiting else None
    if wait_min is None:
        level = "none"
    elif wait_min >= WAIT_HOT_MIN:
        level = "hot"
    elif wait_min >= WAIT_WARM_MIN:
        level = "warm"
    else:
        level = "fresh"
    # «Требуют ответа человека» = клиент ждёт И диалог у менеджера/перехвачен.
    needs_reply = waiting and (conv.intercepted or conv.stage in HUMAN_STAGES)
    noise = is_noise(conv, now, settings)
    silent = is_silent(conv, now, settings)
    return {
        "user_id": conv.user_id, "phone": phone, "name": name or phone,
        "bot_id": conv.bot_id,
        "initials": _initials(name, phone),
        "avatar": _avatar(phone),
        "channel": conv.channel, "stage": conv.stage, "intercepted": conv.intercepted,
        "funnel": conv.funnel or "", "funnel_label": FUNNEL_LABELS.get(conv.funnel, conv.funnel or "—"),
        "assigned_to": conv.assigned_to, "outcome": conv.outcome,
        "last_text": conv.last_text, "last_sender": conv.last_sender,
        "time_label": _time_label(since),
        "wait_label": _time_label(wait_min) if wait_min is not None else "",
        "wait_level": level,                       # none|fresh|warm|hot
        "needs_reply": needs_reply,
        "is_noise": noise,
        "is_silent": silent,
        "lead_temperature": conv.lead_temperature,
        "source": getattr(conv, "source", "") or "",
        "source_headline": getattr(conv, "source_headline", "") or "",
        "sort_key": (wait_min if wait_min is not None else -1),
        # Минут с последнего сообщения (любого отправителя): ключ «свежие сверху».
        "last_min": since,
    }


def _fresh_cap_min() -> float:
    return max(1, int(settings.panel_fresh_wait_cap_hours or 72)) * 60.0


def _last_key(m: dict) -> float:
    """Свежее — меньше. Диалог без даты — в самый конец."""
    last = m.get("last_min")
    return float("inf") if last is None else float(last)


def _fresh_rank(m: dict, cap_min: float) -> tuple:
    """Ждёт ответа не дольше потолка — первая группа, дольше ждёт — выше. Остальное
    (ответили или брошено давно) — вторая группа, по свежести последнего сообщения."""
    wait = m["sort_key"]
    if 0 <= wait <= cap_min:
        return (0, -wait)
    return (1, _last_key(m))


# ---------------- авторизация (сессия менеджера) ----------------
def current_manager(request: Request) -> dict | None:
    """Текущий менеджер из cookie-сессии (или None).

    Сессия сверяется с ТЕКУЩИМ `MANAGERS` на каждом запросе. Раньше подписанная cookie
    жила 14 дней сама по себе: снятый из `prod.env` логин (grisha/daulet/marsel после
    общего входа 02.12.2026) или запись с пустым паролем («вход закрыт») сохраняли
    доступ до конца срока cookie. Роль (`admin`, имя) тоже берётся из конфигурации,
    а не из cookie. Находка кросс-вендорного ревью (Codex) 02.12.2026.
    """
    m = request.session.get("manager")
    if not isinstance(m, dict):
        return None
    if settings.crm_standalone_enabled:
        return m                         # отдельную CRM проверяет её CrmBoundary, не этот путь
    login = str(m.get("login") or "").strip()
    for mgr in settings.manager_list():
        if (mgr.login or "").strip() != login:
            continue
        if not (mgr.password or "").strip():
            break                        # пустой пароль = вход закрыт, и старые сессии тоже
        fresh = {"login": mgr.login, "name": mgr.name or mgr.login, "admin": bool(mgr.admin)}
        if fresh != m:
            request.session["manager"] = fresh
        return fresh
    else:
        if settings.demo_login and any(d.get("login") == login for d in _demo_profiles()):
            return m
    request.session.pop("manager", None)
    return None


def require_admin(request: Request) -> dict:
    """Зависимость: пускаем только залогиненного менеджера, иначе 401."""
    m = current_manager(request)
    if not m:
        raise HTTPException(status_code=401, detail="login required")
    return m


async def require_kg_entry_access(request: Request) -> dict:
    """Зависимость маршрутов `kg_*` (въездная CRM по PDF): полный админ ИЛИ визовый
    менеджер при `kg_entry_manager_access_enabled`.

    Заменила `require_full_admin` на этих маршрутах (PM-ревью 30.10.2026). Сама по себе
    только пускает к шлюзу `app/admin/kg_entry._gate`: направление, услуга, админские
    экраны и запись проверяются там. Без флага поведение дословно прежнее — 403
    «admin only» любому не-админу. Живёт здесь, а не в `kg_entry`, чтобы модули `kg_*`
    могли ссылаться на неё при импорте в любом порядке.
    """
    m = require_admin(request)                 # 401 без логина
    from app.core import flags as _flags
    from app.core.live_authz import actor_for
    actor = actor_for(m)
    if actor.is_full_admin:
        return m
    if "visa" in actor.allowed_directions and await _flags.get_flag(
            "kg_entry_manager_access_enabled", settings.kg_entry_manager_access_enabled):
        return m
    raise HTTPException(status_code=403, detail="admin only")


def require_full_admin(request: Request) -> dict:
    """Зависимость: только полный админ (видит все воронки). Скоуп-менеджер → 403.

    Статистика, статус системы и аудит — админские: скоуп-менеджеру там делать нечего.
    """
    m = require_admin(request)                 # сперва проверка логина (401)
    if _manager_bot_scope(m) is not None:
        raise HTTPException(status_code=403, detail="admin only")
    return m


def _check_credentials(login: str, password: str) -> dict | None:
    """Логин и пароль менеджера. Понимает и открытый пароль, и scrypt-хеш.

    Стрипаем обе стороны: случайный пробел вокруг логина или пароля (в форме ИЛИ в
    prod.env при копипасте) не должен ронять вход. Сравнение — `compare_digest`, от
    таймингов; хеш проверяет `passwords.verify_password` тем же способом.

    ВАЖНО для вызывающего: при захешированном пароле это ~60 мс чистого счёта, и
    функция СИНХРОННАЯ. Звать её прямо из async-хендлера нельзя — она заблокирует
    цикл событий, а в том же процессе живут вебхуки бота. Поэтому `login_submit`
    зовёт её через `run_in_threadpool` (предупреждение аудита 12.11.2026).
    """
    from app.core.passwords import verify_password
    login = (login or "").strip()
    password = (password or "").strip()
    for mgr in settings.manager_list():
        if (secrets.compare_digest(login.encode(), (mgr.login or "").strip().encode())
                and verify_password(password, mgr.password or "")):
            return {"login": mgr.login, "name": mgr.name or mgr.login, "admin": bool(mgr.admin)}
    return None


def _manager_bot_scope(manager: dict | None) -> set[str] | None:
    """Return bot ids visible to this manager. None means unrestricted admin view."""
    return bot_scope_for(manager, admin_user=settings.admin_user,
                         strict=settings.crm_standalone_enabled)


def _can_view_conversation(conv, manager: dict | None) -> bool:
    if settings.crm_standalone_enabled and getattr(conv, 'channel', '') == 'manual':
        from app.core.live_authz import actor_for
        actor = actor_for(manager)
        return (actor.is_full_admin or (
            getattr(conv, 'funnel', '') in actor.allowed_directions and
            getattr(conv, 'assigned_to', '') == actor.manager_id))
    scope = _manager_bot_scope(manager)
    if scope is None:
        return True
    if not scope:
        return False
    bot_id = getattr(conv, "bot_id", "") or ""
    user_id = getattr(conv, "user_id", "") or ""
    return bot_id in scope or any(user_id.startswith(f"{allowed}:") for allowed in scope)


def _filter_conversations(convs: list, manager: dict | None) -> list:
    if settings.crm_standalone_enabled:
        return [c for c in convs if _can_view_conversation(c, manager)]
    return [c for c in convs if _can_view_conversation(c, manager)]


def _direction_from_scope(scope: set[str] | None) -> str | None:
    """Направление менеджера по его ботам. None — полный админ, выбирает сам."""
    if scope is None:
        return None
    if any(bot.startswith("getvisa") for bot in scope):
        return "visa"
    if any(bot.startswith("frunze_tours") for bot in scope):
        return "tours"
    # Логина нет в карте скоупов: он и так не видит ни одного диалога
    # (`_can_view_conversation` на пустом скоупе отдаёт False). Отдаём дефолт,
    # чтобы страница отрисовалась пустой, а не упала.
    return DEFAULT_DIRECTION


def manager_directions(manager: dict | None) -> list[str]:
    """Направления, в которых работает этот вход, в порядке DIRECTIONS.

    Полный админ — все. Менеджер — по его ботам, тем же источником, что и права
    (`live_authz.actor_for`). Больше одного — только у общего входа руководителей (30.11).
    """
    if not manager:
        return []
    if _manager_bot_scope(manager) is None:
        return [k for k, _ in DIRECTIONS]
    from app.core.live_authz import actor_for
    allowed = actor_for(manager).allowed_directions
    return [k for k, _ in DIRECTIONS if k in allowed]


def report_direction(manager: dict | None, wanted: str) -> tuple[str, list]:
    """Какое направление считать в отчётах и между чем дать выбор.

    Полный админ выбирает любое; менеджер с несколькими направлениями — только среди
    своих; менеджер с одним — своё, выбора нет (ревью 29.11: ?direction=tours у
    визового менеджера показывал туровые задачи).
    """
    scope_direction = _direction_from_scope(_manager_bot_scope(manager))
    if scope_direction is None:
        return (wanted if wanted in DIRECTION_KEYS else DEFAULT_DIRECTION), list(DIRECTIONS)
    own = manager_directions(manager)
    if len(own) > 1:
        return (wanted if wanted in own else own[0]), [(k, l) for k, l in DIRECTIONS if k in own]
    return scope_direction, []


def current_direction(request: Request, manager: dict | None = None) -> str:
    """Текущее рабочее пространство: своё у менеджера, выбранное у полного админа."""
    manager = manager if manager is not None else current_manager(request)
    own = _direction_from_scope(_manager_bot_scope(manager))
    if own:
        return own
    chosen = str(request.session.get("direction") or "").strip().lower()
    return chosen if chosen in DIRECTION_KEYS else DEFAULT_DIRECTION


async def _split_on() -> bool:
    from app.core import flags as _flags           # локально, как и остальные обращения
    return await _flags.get_flag("admin_direction_split_enabled",
                                 settings.admin_direction_split_enabled)


async def _visible_models(request: Request, manager: dict | None) -> list[dict]:
    """Карточки для этого человека: скоуп всегда, направление — только полному админу.

    Менеджеру со скоупом по направлению НЕ фильтруем. Его боты уже дают разделение, а
    фильтр по воронке прятал бы лид, у которого воронка разошлась с ботом: находка
    независимого ревью 01.10 — такой лид исчезал сразу из инбокса, поиска и доски, то
    есть найти его было нельзя вообще. На проде сейчас расхождений нет (1909 визовых на
    визовом боте, 1048 туровых на туровом), но в M3 появятся продукты и билетная воронка.

    Один источник правды для инбокса, поиска и счётчиков: иначе бейдж считает одно, а
    список показывает другое (вторая находка того же ревью).
    """
    models = await _all_models(_now(), manager)
    if _manager_bot_scope(manager) is not None:
        return models
    if not await _split_on():
        return models
    direction = current_direction(request, manager)
    return [m for m in models if _model_direction(m) == direction]


def _model_direction(model: dict) -> str:
    """Направление карточки. Воронка главнее, но у нового лида её ещё нет —
    тогда берём бота, иначе неклассифицированный лид исчез бы из инбокса."""
    funnel = (model.get("funnel") or "").strip()
    if funnel in DIRECTION_KEYS:
        return funnel
    bot_id = (model.get("bot_id") or "").strip()
    if bot_id.startswith("getvisa"):
        return "visa"
    if bot_id.startswith("frunze_tours"):
        return "tours"
    return DEFAULT_DIRECTION


def _demo_profiles() -> list[dict]:
    """Virtual demo logins for per-manager views, even if MANAGERS lacks the account."""
    return [
        {"login": "ademi", "name": "Адеми"},
        {"login": "sezim", "name": "Сезим"},
        {"login": "medina", "name": "Медина"},
        {"login": "eliza", "name": "Элиза"},
    ]


def _demo_managers() -> list[dict]:
    """Список менеджеров для кнопок быстрого входа (только при demo_login)."""
    if not settings.demo_login:
        return []
    rows = [{"login": m.login, "name": m.name or m.login} for m in settings.manager_list()]
    by_login = {row["login"]: row for row in rows}
    for row in _demo_profiles():
        by_login.setdefault(row["login"], row)
    return list(by_login.values())


def _home_for(request: Request, manager: dict | None) -> str:
    """Куда вести менеджера после входа, если он не пришёл по конкретной ссылке.

    В простом режиме обычный менеджер попадает на «Фокус»: один следующий клиент, одно
    поле, одна кнопка — 26 элементов против 199 в инбоксе (замер 21.10). Полный админ
    по-прежнему приходит на доску: ему нужна общая картина, а не очередь.
    """
    simple = bool(getattr(request.state, "simple_on", settings.panel_simple_mode_enabled))
    focus_on = bool(getattr(request.state, "focus_on", settings.admin_focus_enabled))
    if simple and focus_on and manager is not None and _manager_bot_scope(manager) is not None:
        return "/admin/focus"
    return "/admin"


def _safe_next(target: str | None) -> str:
    """Куда вернуть менеджера после входа. Чужое — отбрасываем.

    Менеджер приходит по ссылке из уведомления (`/admin?open=<диалог>`), логинится — и
    без этого возврата попадал бы на главную, где нужный диалог опять надо искать.

    Принимаем только собственные пути панели. `//evil.example` и `javascript:` браузер
    трактует как внешний адрес, поэтому одной проверки на ведущий слэш мало: это
    классическая дыра открытого редиректа, через неё уводят на фишинговый логин.
    """
    value = (target or "").strip()
    if not value.startswith("/admin") or value.startswith("//") or "\\" in value:
        return "/admin"
    return value


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = ""):
    if current_manager(request):
        return RedirectResponse(_safe_next(next), status_code=303)
    return templates.TemplateResponse(request, "login.html",
                                      {"error": None, "demo_managers": _demo_managers(),
                                       "next": _safe_next(next)},
                                      headers={"Cache-Control": "no-store"})


@router.post("/login/demo")
async def login_demo(request: Request, login: str = Form(...)):
    """Быстрый вход для демо (без пароля). Доступен ТОЛЬКО при settings.demo_login."""
    if not settings.demo_login:
        raise HTTPException(status_code=404, detail="not found")
    mgr = next((m for m in settings.manager_list() if m.login == login), None)
    if mgr is None:
        demo = next((m for m in _demo_profiles() if m["login"] == login), None)
        if demo is None:
            raise HTTPException(status_code=404, detail="manager not found")
        request.session["manager"] = demo
        await get_conversation_store().add_audit(demo["login"], "login")
        return RedirectResponse("/admin", status_code=303)
    request.session["manager"] = {"login": mgr.login, "name": mgr.name or mgr.login,
                                   "admin": bool(mgr.admin)}
    await get_conversation_store().add_audit(mgr.login, "login")
    return RedirectResponse("/admin", status_code=303)


@router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request, login: str = Form(...), password: str = Form(...),
                       next: str = Form(default="")):
    from app.admin import ratelimit
    ip = request.client.host if request.client else "unknown"
    target = _safe_next(next)
    if ratelimit.is_blocked(ip):
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Слишком много попыток. Подождите минуту.",
                                           "demo_managers": _demo_managers(),
                                           "next": target}, status_code=429)
    # В отдельном потоке: проверка хеша это ~60 мс счёта, и на общем цикле событий
    # они встали бы поперёк вебхуков бота в том же процессе.
    from starlette.concurrency import run_in_threadpool
    manager = await run_in_threadpool(_check_credentials, login.strip(), password)
    if manager is None:
        ratelimit.note_failure(ip)        # к блокировке ведут только провалы
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Неверный логин или пароль",
                                           "demo_managers": _demo_managers(),
                                           "next": target}, status_code=401)
    request.session["manager"] = manager
    await get_conversation_store().add_audit(manager["login"], "login")
    # Возврат туда, откуда пришли: менеджер тапнул ссылку на диалог из уведомления,
    # и после входа должен попасть в этот диалог, а не на общую доску. Явную ссылку
    # домашний экран не перебивает — иначе простой режим ломал бы этот сценарий.
    #
    # «Явная» — это адрес, отличный от общей главной. Пустого `next` из браузера не
    # приходит никогда: `login_form` кладёт в скрытое поле `_safe_next("")`, то есть
    # «/admin», а `index` без сессии редиректит на `/admin/login?next=%2Fadmin`.
    # Сравнение с пустой строкой поэтому не работало, и менеджер попадал на доску
    # (находка независимого ревью 21.10). Ссылка на диалог — это «/admin?open=…»,
    # она главной не равна и домашний экран перебивает, как и задумано.
    if _safe_next(next) == "/admin":
        target = _home_for(request, manager)
    return RedirectResponse(target, status_code=303)


@router.post("/logout")
async def logout(request: Request):
    request.session.pop("manager", None)
    return RedirectResponse("/admin/login", status_code=303)


def _build_board(cards: list, now: datetime,
                 layout: list[tuple[str, str]] | None = None,
                 fresh_first: bool = False,
                 column_cap: int = 0,
                 stale_days: int = 0) -> tuple[list[dict], dict]:
    """Колонки канбана (карточки обогащены и отсортированы: ждут дольше — наверх) + метрики.

    `layout` — набор колонок направления (`board_columns_for`). По умолчанию общий
    набор: так вызов остаётся совместимым, а поведение при флаге OFF — прежним.
    `column_cap` > 0 — в колонке рисуются первые N карточек (после сортировки);
    `total` колонки и метрики считаются по всем, `hidden` — сколько не нарисовано.
    `stale_days` > 0 — карточки, где последнее сообщение старше N дней, идут в отдельную
    последнюю колонку «Старше N дн.» (`STALE_COLUMN`), какой бы ни была стадия; кроме
    «Требуют ответа» — те остаются в рабочих колонках.
    """
    layout = list(layout or BOARD_COLUMNS)
    stale_min = max(0, int(stale_days or 0)) * 1440
    if stale_min:
        layout.append((STALE_COLUMN, f"Старше {int(stale_days)} дн."))
    buckets: dict[str, list] = {key: [] for key, _ in layout}
    models = [_card_model(c, now) for c in cards]
    for m in models:
        # «Требуют ответа» в давние НЕ уходят: это забытые клиенты, им место на виду
        # (ревью 30.11). Остальное старше N дней — в последнюю колонку.
        if (stale_min and not m["needs_reply"] and m.get("last_min") is not None
                and m["last_min"] >= stale_min):
            buckets[STALE_COLUMN].append(m)
            continue
        column = "silent" if m["is_silent"] else STAGE_TO_COLUMN.get(m["stage"], "greeting")
        # Карточка со стадией, которой в наборе направления нет, не должна потеряться:
        # кладём её в первую колонку, как и неизвестную стадию.
        if column not in buckets:
            column = layout[0][0]
        buckets[column].append(m)
    for key, col in buckets.items():
        if fresh_first or key == STALE_COLUMN:   # в давних — свежие сверху всегда
            col.sort(key=_last_key)          # свежий последний ответ/вопрос — наверх
        else:
            col.sort(key=lambda m: m["sort_key"], reverse=True)  # дольше ждёт — наверх
    cap = max(0, int(column_cap or 0))
    columns = []
    for key, label in layout:
        full = buckets[key]
        # Первые N плюс все «требуют ответа» за обрезкой (порядок прежний): иначе фильтр
        # «Требуют ответа» показывал бы пустую колонку при сотне ждущих за кнопкой «Ещё».
        shown = ([m for i, m in enumerate(full) if i < cap or m["needs_reply"]]
                 if cap else full)
        columns.append({"key": key, "label": label, "cards": shown, "is_empty": not full,
                        "total": len(full), "hidden": len(full) - len(shown)})
    metrics = {
        "total": len(cards),
        "waiting": sum(1 for m in models if m["wait_level"] != "none"),
        "needs_reply": sum(1 for m in models if m["needs_reply"]),
        "noise": sum(1 for m in models if m["is_noise"]),
        "silent": sum(1 for m in models if m["is_silent"]),
        "intercepted": sum(1 for c in cards if c.intercepted),
    }
    return columns, metrics


@router.get("", response_class=HTMLResponse)
async def index(request: Request):
    """Главная страница панели с вкладками-досками. Без сессии — на форму логина."""
    manager = current_manager(request)
    if not manager:
        # Запомнить, куда шли: ссылка из уведомления несёт `?open=<диалог>`, и без
        # этого менеджер после входа оказывался на общей доске, теряя нужный диалог.
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/admin/login?next={quote(target, safe='')}", status_code=303)
    # manager / is_admin / direction приходят из `_chrome` (context_processor) и одинаковы
    # на всех страницах. Переключатель зависит от рантайм-флага, поэтому только здесь:
    # он нужен там, где работают с лидами, и появляется лишь когда разделение включено.
    split_on = await _split_on()
    is_admin = _manager_bot_scope(manager) is None
    return templates.TemplateResponse(
        request, "boards.html",
        {"funnels": FUNNELS, "split_on": split_on,
         "directions": DIRECTIONS if (is_admin and split_on) else []},
        headers={"Cache-Control": "no-store"})


@router.post("/direction")
async def set_direction(request: Request, direction: str = Form(""),
                        manager: dict = Depends(require_full_admin)):
    """Переключить рабочее пространство (визы / туры / билеты). Только полный админ.

    Менеджеру со скоупом здесь 403 (зависимость): его направление выведено из бота,
    и права выбирать чужой поток переключатель не даёт — фильтрация всё равно идёт
    по скоупу, а не по этому значению.
    """
    value = (direction or "").strip().lower()
    if value not in DIRECTION_KEYS:
        raise HTTPException(status_code=400, detail="unknown direction")
    request.session["direction"] = value
    await get_conversation_store().add_audit(manager["login"], "direction", value)
    return RedirectResponse("/admin", status_code=303)


async def _reports_conversations() -> list:
    """Диалоги для `compute_reports`: без истории, с датой первого сообщения."""
    store = get_conversation_store()
    loader = getattr(store, "all_conversations_for_reports", None)
    return await (loader() if loader else store.all_conversations())


@router.get("/reports", response_class=HTMLResponse)
async def reports(request: Request, direction: str = "",
                  manager: dict = Depends(require_admin)):
    """Отчёты по списку Медины (её ответы по воронкам, раздел «Отчёты и доступ»).

    Доступна менеджеру, а не только полному админу: её просьба была видеть свои
    цифры, и прятать от неё число собственных лидов смысла нет. Направление по
    умолчанию берётся из её же скоупа ботов, поэтому визовый менеджер видит визы.

    Считает `panel.reports.compute_reports`, который для метрик без данных отдаёт
    ПРИЧИНУ, а не ноль: ноль и «нечем мерить» выглядят одинаково, а значат
    противоположное.
    """
    if not await _media_flag("panel_reports_enabled"):
        raise HTTPException(status_code=404, detail="reports are off")

    from app.integrations.panel.reports import compute_reports

    # Менеджер с одним направлением видит только своё: ?direction=tours у визового
    # раньше показывал задачи туровых менеджеров по логинам (переписку — нет, она
    # фильтруется отдельно). Выбор направления — только у полного админа. Ревью 29.11.
    chosen, switch = report_direction(manager, direction)

    convs = _filter_conversations(await _reports_conversations(), manager)
    tasks = []
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        async with _domain_sessionmaker()() as s:
            # Диапазон заведомо широкий: просроченные задачи тянутся с 31.07, и
            # узкое окно спрятало бы ровно то, ради чего отчёт и нужен.
            tasks = await CalendarTaskService.list_all(
                s, date_from=date(2020, 1, 1), date_to=_bishkek_today() + timedelta(days=730))
    except Exception:  # noqa: BLE001 — доменной базы может не быть; отчёт обязан открыться
        log.warning("reports: задачи не прочитались", exc_info=True)

    data_presence = None
    if await _media_flag("reports_data_aware_enabled"):
        from app.core.live_authz import actor_for_request
        from app.integrations.panel.report_data import load_report_data_presence
        from app.integrations.panel.reports import ReportDataPresence

        data_presence = ReportDataPresence()  # Ошибка никогда не превращается в ноль.
        try:
            actor = await actor_for_request(manager)
            async with _domain_sessionmaker()() as s:
                data_presence = await load_report_data_presence(s, actor=actor, direction=chosen)
        except Exception:  # noqa: BLE001 — отчёт остаётся доступен без доменной базы
            log.warning("reports: признаки наличия данных не прочитались")

    data = compute_reports(convs, tasks, direction=chosen, data_presence=data_presence)
    money = None
    money_error = False
    if await _media_flag("reports_money_enabled"):
        from app.core.live_authz import actor_for_request
        from app.integrations.panel.report_money import load_money_report
        try:
            actor = await actor_for_request(manager)
            async with _domain_sessionmaker()() as s:
                money = await load_money_report(s, actor=actor, direction=chosen)
        except Exception as exc:  # noqa: BLE001 — ошибка не превращается в ноль: показываем её
            log.error("reports: деньги по договорам не прочитались: %s", type(exc).__name__)
            money_error = True
        for key in ("contracts", "payments", "debts"):
            if money is not None:
                data["пока_не_считается"].pop(key, None)
    return templates.TemplateResponse(
        request, "reports.html",
        # `direction` затирает шапка (`_chrome`, context_processor идёт ПОСЛЕ контекста
        # обработчика) — у общего входа там всегда «visa». Выбор отчёта — отдельным именем.
        {"r": data, "manager": manager, "direction": chosen, "report_direction": chosen,
         # Переключатель шапки меняет направление сессии, а отчёт читает ?direction=:
         # нажатие в шапке отчёт не меняло, а два ряда тех же кнопок ломали шапку админа.
         "directions": [],
         "report_directions": switch,
         "lost_reason_labels": _LOST_REASON_LABELS,
         "money": money, "money_error": money_error},
        headers={"Cache-Control": "no-store"})


@router.post("/assistant/ask")
async def assistant_ask(request: Request, manager: dict = Depends(require_admin)):
    """Вопрос помощнику (этап 1, только чтение). Выключен для человека → 404."""
    from app import assistant
    if not await assistant.allowed(manager):
        raise HTTPException(status_code=404, detail="not found")
    # Только JSON: простую форму text/plain браузер шлёт кросс-доменно без preflight (ревью 28.11).
    if not (request.headers.get("content-type") or "").lower().startswith("application/json"):
        raise HTTPException(status_code=415, detail="json required")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    from app.assistant.agent import ask
    result = await ask(request, manager, str(body.get("q") or ""), body.get("history"))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.get("/analytics", response_class=HTMLResponse)
async def analytics(request: Request, period: str = "all",
                    manager: dict = Depends(require_full_admin)):
    """Дашборд «ИИ vs менеджер»: containment, исходы, воронки, время ответа/перехвата.
    period — окно периода (today|7d|30d|all)."""
    from app.core import observ
    from app.integrations.panel.analytics import PERIODS, compute_analytics, compute_today_stats
    convs = _filter_conversations(await get_conversation_store().all_conversations(), manager)
    now = _now()
    data = compute_analytics(convs, period=period, now=now)
    today = compute_today_stats(convs, now)
    if _manager_bot_scope(manager) is None:
        usage_today = observ.snapshot().get("usage_daily", {}).get(date.today().isoformat(), {})
        today.update({
            "spend_today": await budget.spend_today(),
            "budget_usd": settings.llm_daily_budget_usd,
            "budget_status": await budget.status(),
            "llm_calls": usage_today.get("calls", 0),
            "llm_cost": usage_today.get("cost", 0.0),
        })
    return templates.TemplateResponse(request, "analytics.html",
                                      {"a": data, "manager": manager, "funnels": FUNNELS,
                                       "periods": PERIODS, "period": period, "today": today},
                                      headers={"Cache-Control": "no-store"})


@router.get("/buyers", response_class=HTMLResponse)
async def buyers(request: Request, manager: dict = Depends(require_admin)):
    """«Покупатели сегодня»: авто-триаж 🟢 + сводка владельца. Скоуп-фильтр по ботам менеджера."""
    from app.integrations.panel.buyers import compute_buyers
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    data = compute_buyers(convs, _now())
    return templates.TemplateResponse(request, "buyers.html",
                                      {"b": data, "manager": manager},
                                      headers={"Cache-Control": "no-store"})


@router.get("/morning", response_class=HTMLResponse)
async def morning(request: Request, manager: dict = Depends(require_admin)):
    """Утренний «горячий лист» (Фаза 0 календаря): green/warm лиды, ждущие звонка. Скоуп по ботам."""
    from app.core.morning_brief import build_brief
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    data = build_brief(convs, _now())
    return templates.TemplateResponse(request, "morning.html",
                                      {"b": data, "manager": manager},
                                      headers={"Cache-Control": "no-store"})


@router.get("/buyers/feed", response_class=HTMLResponse)
async def buyers_feed(request: Request, manager: dict = Depends(require_admin)):
    """HTMX-partial ленты 🟢 (поллинг every 30s): сервер владеет сортировкой и цветом ожидания."""
    from app.integrations.panel.buyers import compute_buyers
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    data = compute_buyers(convs, _now())
    return templates.TemplateResponse(request, "_buyers_feed.html",
                                      {"b": data, "manager": manager},
                                      headers={"Cache-Control": "no-store"})


@router.post("/buyers/{user_id}/claim", response_class=HTMLResponse)
async def buyers_claim(user_id: str, manager: dict = Depends(require_admin)):
    """«Взять в работу» из ленты: атомарный claim (гонка менеджеров) + перехват. Карточка исчезает.

    `allow_takeover=False`: в ленте менеджер подбирает ничьё одним кликом, не зная, что
    по этому контакту может быть доменный владелец с другого номера. Право 2.2 здесь не
    действует — забрать клиента коллеги можно только осознанно, из диалога.
    """
    conv = await _require_visible_conversation(user_id, manager)
    allowed, deny_notice = await _ownership_guard(conv, manager, "claim",
                                                  allow_takeover=False)
    if not allowed:
        from html import escape
        return HTMLResponse(f'<div class="lead-card taken">{escape(deny_notice)}</div>')
    ok = await get_conversation_store().claim(user_id, manager["login"])
    if not ok:
        from html import escape
        conv = await get_conversation_store().get(user_id)
        who = escape(getattr(conv, "assigned_to", "") or "другой менеджер")
        return HTMLResponse(f'<div class="lead-card taken">Уже взял: {who}</div>')
    await _set_intercept(user_id, True)
    await get_conversation_store().add_audit(manager["login"], "takeover", user_id)
    return HTMLResponse("")  # успешный claim → карточка убирается из ленты


@router.get("/cards", response_class=HTMLResponse)
async def cards(request: Request, manager: dict = Depends(require_full_admin)):
    """Состояние карточек Битрикса: что сделал контроллер, что застряло, что требует людей.

    Всё считается по нашей базе и накопленным метрикам, БЕЗ похода в портал: страница
    должна открываться мгновенно. Полный срез с порталом снимает
    `scripts/tour_funnel_report.py`.
    """
    from app.core import flags as _flags
    from app.core import pipeline_metrics
    from app.core.bots import registry
    from app.integrations.crm.bitrix_pipeline import _catchup_stage, _stage_reached, _work_started

    snap = await pipeline_metrics.status()
    # Кто попадает на экран: только каналы, где стадией управляет бот. Визы сюда не входят —
    # там карточки двигают руками менеджеры, и наше `bitrix_stage_by_bot` о них ничего не
    # знает. Без этого фильтра страница показывала 1115 «ждут движения», хотя реальная
    # очередь была 153: остальное — визовые диалоги, которые никуда и не поедут.
    pipeline_on, started_on = set(), set()
    global_pipe = await _flags.get_flag("bitrix_pipeline_enabled", settings.bitrix_pipeline_enabled)
    global_started = await _flags.get_flag("bitrix_stage_dialog_started_enabled",
                                           settings.bitrix_stage_dialog_started_enabled)
    for bot in registry.all():
        if await _flags.get_flag(f"bitrix_pipeline_enabled:{bot.id}", global_pipe):
            pipeline_on.add(bot.id)
        if await _flags.get_flag(f"bitrix_stage_dialog_started_enabled:{bot.id}", global_started):
            started_on.add(bot.id)
    stage_map = settings.bitrix_stage_map or {}
    titles = {"NEW": "Новый лид", "UC_S0NTF8": "Выявление потребностей",
              "UC_Y4VY7B": "Переписка/Недозвоны", "UC_1I1YV0": "1 касание",
              "UC_T9AEO4": "2 касание", "UC_A492DB": "3 касание",
              "UC_PNSIIB": "Предложение отправлено"}
    since = datetime.now(timezone.utc) - timedelta(days=settings.bitrix_stage_catchup_days)

    funnel: dict[str, int] = {}
    stuck: list[dict] = []
    totals = {"dialogs": 0, "with_lead": 0, "work_started": 0, "waiting": 0}
    store = get_conversation_store()
    for conv in await store.all_conversations_light():
        last = getattr(conv, "last_message_at", None)
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last is not None and last < since:
            continue
        bot_id = (getattr(conv, "bot_id", "") or str(conv.user_id).partition(":")[0]).strip()
        if bot_id not in pipeline_on:
            continue
        totals["dialogs"] += 1
        if not (getattr(conv, "bitrix_lead_id", "") or ""):
            continue
        totals["with_lead"] += 1
        by_bot = getattr(conv, "bitrix_stage_by_bot", "") or "NEW"
        funnel[by_bot] = funnel.get(by_bot, 0) + 1
        if _work_started(conv):
            totals["work_started"] += 1
        stage = _catchup_stage(conv, dialog_started=bot_id in started_on)
        if stage and not _stage_reached(getattr(conv, "bitrix_stage_by_bot", "") or "",
                                        stage_map.get(stage, "")):
            totals["waiting"] += 1
            if len(stuck) < 30:
                stuck.append({"conv_key": conv.user_id,
                              "lead": getattr(conv, "bitrix_lead_id", ""),
                              "stage": stage,
                              "target": titles.get(stage_map.get(stage, ""), "—"),
                              "intercepted": bool(getattr(conv, "intercepted", False))})

    order = ("NEW", "UC_S0NTF8", "UC_Y4VY7B", "UC_1I1YV0", "UC_T9AEO4", "UC_A492DB", "UC_PNSIIB")
    rows = [{"id": st, "title": titles.get(st, st), "count": funnel.get(st, 0)}
            for st in order if funnel.get(st)]
    return templates.TemplateResponse(
        request, "cards.html",
        {"manager": manager, "snap": snap, "rows": rows, "totals": totals,
         "stuck": stuck, "conflicts": await pipeline_metrics.conflicts(),
         "now": time.time()},
        headers={"Cache-Control": "no-store"})


@router.get("/system", response_class=HTMLResponse)
async def system(request: Request, manager: dict = Depends(require_full_admin)):
    """Статус системы: LLM, тишина вебхуков, бэкенды, счётчики сбоев, боты."""
    from app.core import observ, tours_health
    from app.integrations.tourvisor import quota as tv_quota
    snap = observ.snapshot()
    flag_views = await _flag_views()
    bot_flags = await _bot_flag_views()
    stt_flags = await _stt_flag_views()
    data = {
        "llm_enabled": llm_enabled(),
        "spend_today": await budget.spend_today(),
        "budget_usd": settings.llm_daily_budget_usd,
        "budget_status": await budget.status(),
        "last_inbound_ago": observ.last_inbound_ago(),
        "state_backend": settings.state_backend,
        "panel_backend": settings.panel_backend,
        "crm_backend": settings.crm_backend,
        "followup_enabled": settings.followup_enabled,
        "alerts_configured": bool(settings.alert_whatsapp_to and settings.alert_bot_id),
        "webhook_secret_set": bool(settings.webhook_secret),
        "llm_failures": snap.get("llm_failures", 0),
        "send_failures": snap.get("send_failures", 0),
        "llm_failure_ago": snap.get("llm_failure_ago"),
        "send_failure_ago": snap.get("send_failure_ago"),
        # Сообщение не записалось в панель (клиенту ответ при этом ушёл) — 08.12.2026.
        "inbound_log_failures": snap.get("inbound_log_failures", 0),
        "outbound_log_failures": snap.get("outbound_log_failures", 0),
        # Подбор туров: и расход квоты, и РЕЗУЛЬТАТ. Раньше в панели не было ни того, ни
        # другого — поэтому месяц пустых подборов прошёл незамеченным.
        "tours_health": await tours_health.status(),
        "tourvisor_quota": await tv_quota.status(),
    }
    return templates.TemplateResponse(request, "system.html",
                                      {"s": data, "manager": manager,
                                       "flags": flag_views, "bot_flags": bot_flags,
                                       "stt_flags": stt_flags,
                                       "visa_queue": await _visa_queue_views()},
                                      headers={"Cache-Control": "no-store"})


def _sale_check_note() -> str:
    """Честно сказать, чего не хватает: молчаливый тумблер уже стоил нам инцидента."""
    if not settings.public_base_url:
        return "⚠️ Не задан PUBLIC_BASE_URL — ссылки некуда вести."
    if not (settings.webhook_secret or "").strip():
        return "⚠️ Пустой WEBHOOK_SECRET — подписать ссылку нечем, вопрос не уйдёт."
    if not settings.bitrix_autodeal_enabled:
        return ("ℹ️ «Заводить сделку» выключен: лид уедет в «Подписан», но сделки "
                "в воронке FrunzeTravel не будет.")
    return ""


# Тумблеры фич для менеджера: ключ → заголовок, описание, дефолт (из env), примечание.
def _workday_note(cases_on: bool | None = None) -> str:
    """Сказать правду о предпосылке: включать экран рано, если запись выключена.

    «Рабочий день» может оказаться пуст не потому, что работы нет, а потому что
    запись в реестр выключена или у продуктов нет опубликованного процесса — тогда
    `sign_contract` отказывает и услуг не появится. Тумблер обязан это сказать,
    иначе экран выглядит сломанным.
    """
    # Состояние записи — рантайм-флаг (тумблер в админке, живёт в БД), а не env:
    # тумблер, включённый кнопкой, env не меняет, и подсказка по env могла врать.
    if cases_on is None:
        cases_on = settings.service_cases_enabled
    if not cases_on:
        return "Запись в реестр услуг выключена отдельным тумблером — действия недоступны."
    return ""


FEATURE_FLAGS = {
    "precontract_all_directions_enabled": {
        "title": "Предварительное дело для туров и билетов",
        "desc": "Открывать карточку до договора и записывать подписанный договор для всех направлений.",
        "default": lambda: settings.precontract_all_directions_enabled,
        "note": lambda: "",
    },
    "reports_money_enabled": {
        "title": "Отчёты: договоры, оплаты, должники",
        "desc": ("Вместо «не считается» отчёт показывает подписанные договоры за день, неделю и "
                 "месяц, сумму договоров, полученные оплаты и задолженность по валютам, и список "
                 "должников со ссылкой на карточку. Считает так же, как карточка дела."),
        "default": lambda: settings.reports_money_enabled,
        "note": lambda: "",
    },
    "reports_data_aware_enabled": {
        "title": "Учитывать наличие данных в пояснениях отчёта",
        "desc": "Различать отсутствие дел, оплат и заявок, ошибку загрузки и ещё не рассчитанные метрики.",
        "default": lambda: settings.reports_data_aware_enabled,
        "note": lambda: "",
    },
    "bitrix_pipeline_enabled": {
        "title": "Конвейер лидов Bitrix",
        "desc": "Двигать лид вперёд и поддерживать краткое досье в карточке.",
        "default": lambda: settings.bitrix_pipeline_enabled,
        "note": lambda: "",
    },
    "bitrix_stage_catchup_enabled": {
        "title": "Двигать карточку, даже когда диалог ведёт менеджер",
        "desc": ("Раньше стадия лида замирала, как только менеджер вступал в переписку: "
                 "бот считал, что раз он замолчал, то и карточку трогать нельзя. По турам "
                 "так стояло 64 карточки из 72 — факты клиента собраны, а лид висит в "
                 "«Новый». Тумблер разделяет две разные вещи: менеджер ПИШЕТ клиенту и "
                 "менеджер ДВИГАЕТ карточку. Если стадию меняли руками, бот по-прежнему "
                 "замирает и назад карточку не тянет. Плюс раз в десять минут догоняет "
                 "стадии по диалогам, где факты уже собраны."),
        "default": lambda: settings.bitrix_stage_catchup_enabled,
        "note": lambda: ("" if settings.bitrix_stage_map
                         else "⚠️ Пустой BITRIX_STAGE_MAP — двигать некуда."),
    },
    "bitrix_deal_contact_enabled": {
        "title": "Привязывать клиента к сделке в Битриксе",
        "desc": ("В Битриксе телефон живёт у контакта, а не у сделки: без контакта "
                 "менеджер не может позвонить прямо из карточки. Замер 11.09: из пяти "
                 "сделок в воронке FrunzeTravel контакт есть у двух — тех, что завели "
                 "руками. С тумблером бот ищет контакт по телефону клиента, а если его "
                 "в портале нет — заводит с именем и номером. Это НОВЫЕ записи в CRM "
                 "заказчика, поэтому решение за ним. Выключено — сделка всё равно "
                 "создаётся, просто без телефона."),
        "default": lambda: settings.bitrix_deal_contact_enabled,
        "note": lambda: ("" if settings.bitrix_autodeal_enabled
                         else "ℹ️ «Заводить сделку» выключен — привязывать пока некуда."),
    },
    "sale_check_enabled": {
        "title": "Спрашивать менеджера вечером: «клиент оплатил?»",
        "desc": ("Кнопка «Оплатил» в панели живёт с июля — ей воспользовались 1-3 раза "
                 "за 90 дней. Не из-за лени: в момент продажи менеджер в WhatsApp, а не "
                 "в админке. Из-за этого владелец пятую неделю подряд видит в сводке "
                 "«Продано: 0» при 251 обращении за неделю, а в воронке FrunzeTravel "
                 "лежат 5 сделок за три месяца. С тумблером бот раз в день вечером "
                 "присылает менеджеру список его диалогов, где работа шла, а исход не "
                 "отмечен — по две ссылки на каждый: «Оплатил» и «Не сложилось». Одно "
                 "отмечен — по три ссылки на каждый: «Оплатил», «Не сложилось» и "
                 "«Ещё думает». Одно касание, заходить никуда не нужно; ссылка "
                 "открывает страницу с кнопкой, само открытие ничего не записывает. "
                 "Отметка «Оплатил» ведёт лид в «Подписан» — а сделка в воронке "
                 "появится, только если включён тумблер «Заводить сделку». Не больше "
                 "пяти диалогов в сообщении и один раз в сутки на менеджера."),
        "default": lambda: settings.sale_check_enabled,
        "note": lambda: _sale_check_note(),
    },
    "pipeline_controller_alert_enabled": {
        "title": "Сообщать, когда контроллер карточек встал",
        "desc": ("07.09 догоняющий проход сутки подряд не двигал ни одной карточки "
                 "при очереди в 27 штук, и об этом не узнал никто: результат прогона "
                 "уходил только в лог. Тумблер включает сторожа: очередь стоит "
                 "несколько прогонов подряд, джоба не отработала два часа, портал "
                 "сыплет ошибками или карточку вернули назад — приходит сообщение. "
                 "Пустая очередь при нулевом движении молчит: делать было нечего."),
        "default": lambda: settings.pipeline_controller_alert_enabled,
        "note": lambda: ("" if settings.ops_alert_chat_ids
                         else "⚠️ Пустой OPS_ALERT_CHAT_IDS — сообщать некому."),
    },
    "usage_report_enabled": {
        "title": "Еженедельный отчёт об использовании CRM",
        "desc": ("По понедельникам с 09:00 до 12:00 по Бишкеку только владельцу: "
                 "сообщения из панели, выполненные людьми задачи, просрочка, услуги, "
                 "платежи и исходы. Сравнение с предыдущими 7 днями."),
        "default": lambda: settings.usage_report_enabled,
        "note": lambda: ("" if settings.ops_alert_chat_ids and str(settings.ops_alert_chat_ids[0]).strip()
                         else "⚠️ Не задан первый OPS_ALERT_CHAT_IDS — владелец не указан."),
    },
    "bitrix_stage_dialog_started_enabled": {
        "title": "Уводить карточку из «Нового лида», как только начали работать",
        "desc": ("Бот двигал стадию только по полной квалификации — направление, даты и "
                 "состав туристов. Этот порог проходят 11% туровых диалогов, потому что "
                 "85% забирает менеджер раньше, чем бот успевает выяснить. Итог: 340 из "
                 "426 туровых лидов за месяц стояли в «Новом лиде», и статистику по "
                 "воронке взять было неоткуда. С тумблером карточка уезжает в "
                 "«Переписка/Недозвоны» — туда же, куда визовые менеджеры переносят "
                 "карточки руками, — как только с клиентом реально начали работать: "
                 "менеджер перехватил, диалог закреплён или клиенту ответили. Никто не "
                 "ответил — карточка честно остаётся в «Новом». В «Выявление "
                 "потребностей» карточка едет отдельно и только тогда, когда потребность "
                 "ДЕЙСТВИТЕЛЬНО выяснена (направление, даты, состав): 09.09 проверка "
                 "показала, что из 281 карточки в этой стадии 264 были пустыми, и стадия "
                 "врала менеджеру. Ручной перенос по-прежнему замораживает бота."),
        "default": lambda: settings.bitrix_stage_dialog_started_enabled,
        "note": lambda: ("" if (settings.bitrix_stage_map or {}).get("dialog_started")
                         else "⚠️ В BITRIX_STAGE_MAP нет ключа dialog_started — двигать некуда."),
    },
    "dossier_when_intercepted_enabled": {
        "title": "Вести досье в карточке, пока диалог ведёт менеджер",
        "desc": ("Требование заказчика по турам: бот заполняет карточку сам, менеджер лишь "
                 "сверяется с клиентом, когда тот пришёл в офис. Раньше бот переставал вести "
                 "сводку, как только менеджер вступал в переписку, — а перехвачено 8 из 11 "
                 "туровых диалогов, то есть досье не появлялось почти нигде. Текст, "
                 "написанный человеком, бот не трогает: увидел в поле чужую правку — "
                 "оставил как есть."),
        "default": lambda: settings.dossier_when_intercepted_enabled,
        "note": lambda: "",
    },
    "dossier_refresh_enabled": {
        "title": "Обновлять досье в карточке, когда клиент назвал новое",
        "desc": ("Досье записывалось один раз — часто в самом начале, пустым, — и больше не "
                 "менялось: клиент потом называл страну и даты, бот клал их в нашу базу, а в "
                 "Битрикс они не доезжали. Замер 14.09: у 28 из 52 клиентов бот знал "
                 "направление, а в карточке его не было. Стадию это не двигает; текст, "
                 "дописанный менеджером, по-прежнему не трогается."),
        "default": lambda: settings.dossier_refresh_enabled,
        "note": lambda: "",
    },
    "bitrix_lead_fields_enabled": {
        "title": "Заполнять поля карточки: страна, даты, туристы",
        "desc": ("Менеджер смотрит в поля «Какая страна ?», «Даты поездки ?», «Количество "
                 "туристов», а не в комментарий — 14.09 они были пусты во всех 165 свежих "
                 "туровых карточках. Бот пишет только в ПУСТОЕ поле: что вписал человек, то "
                 "и остаётся. Общие карточки Открытой линии (много клиентов на одной) не "
                 "трогает."),
        "default": lambda: settings.bitrix_lead_fields_enabled,
        "note": lambda: "",
    },
    "dossier_shared_cards_enabled": {
        "title": "Подписывать досье на общих карточках номером клиента",
        "desc": ("Открытая линия иногда сажает на одну карточку нескольких клиентов — "
                 "замер 11.09: таких карточек 74, на одной 19 человек. Бот перезаписывал "
                 "комментарий целиком, и менеджер читал сводку последнего написавшего как "
                 "сводку про всю карточку. С тумблером каждая сводка подписана номером, "
                 "чужие сохраняются; показываем 10 свежих клиентов. Обычных карточек "
                 "(один клиент) это не касается."),
        "default": lambda: settings.dossier_shared_cards_enabled,
        "note": lambda: "",
    },
    "watchdog_telegram_enabled": {
        "title": "Сторож сбоев пишет в Telegram",
        "desc": ("Сторож всплеска сбоев (LLM и отправка) настроен на WhatsApp-номер, "
                 "которого нет: поля пусты, и он молчал всё это время. С тумблером он "
                 "шлёт в тот же Telegram, куда уже приходят баланс и сторож карточек. "
                 "Ночью про тишину вебхуков не пишет — ночью клиенты и так не пишут, "
                 "а упавший канал ловит сторож Wappi, который спрашивает статус профиля."),
        "default": lambda: settings.watchdog_telegram_enabled,
        "note": lambda: ("адресат WhatsApp не задан — работает Telegram"
                         if not (settings.alert_whatsapp_to and settings.alert_bot_id) else ""),
    },
    "llm_fallback_handoff_enabled": {
        "title": "При сбое бот зовёт менеджера, а не обещает вернуться",
        "desc": ("Когда ход не удался (у LLM кончились деньги, упал инструмент), бот "
                 "отвечал «Секундочку, уточню детали и вернусь к вам». 17-22.09 так "
                 "случилось 178 раз за шесть дней, и никто не вернулся. Хуже того, эта "
                 "отписка считалась ответом: диалог выглядел отвеченным, и сторож "
                 "«клиент ждёт» его не видел. С тумблером бот честно говорит про "
                 "заминку и диалог остаётся НЕотвеченным: он виден в панели и в утреннем "
                 "горячем листе как ждущий ответа. Живой пинг менеджеру уходит только "
                 "по диалогам, которые уже у человека (перехвачены или стадия «менеджер») "
                 "— на аварии 17-22.09 это было бы 185 случаев из 328; остальные 143 "
                 "висели в приветствии и видны только в панели."),
        "default": lambda: settings.llm_fallback_handoff_enabled,
        "note": lambda: "",
    },
    "openrouter_balance_check_enabled": {
        "title": "Следить за балансом OpenRouter",
        "desc": ("Предупреждает заранее: «осталось столько-то, хватит примерно на N дней». "
                 "Порог считается в днях, а не в долларах — при туровом трафике деньги "
                 "уходят примерно вдесятеро быстрее, чем при визовом. 21.08 бот замолчал "
                 "на исходе счёта, и узнали об этом от клиента."),
        "default": lambda: settings.openrouter_balance_check_enabled,
        "note": lambda: ("" if settings.openrouter_api_key
                         else "⚠️ Нет ключа OpenRouter — спрашивать баланс нечем."),
    },
    "silence_alert_only_on_gap": {
        "title": "Тревожить тишиной только при поломке",
        "desc": ("Раньше сторож писал «канал молчит 12 часов» и по здоровым каналам: "
                 "клиенты просто спят, а порог стоит впритык к обычной ночи — три "
                 "красных сообщения из четырёх приходили сразу после неё. С тумблером "
                 "будим только когда Wappi принимает сообщения, а до нас они не доходят: "
                 "это настоящая поломка. «Тихо и там, и у нас» — отсутствие клиентов, "
                 "а не авария."),
        "default": lambda: settings.silence_alert_only_on_gap,
        "note": lambda: "",
    },
    "bitrix_health_enabled": {
        "title": "Следить за доступностью Битрикса",
        "desc": ("Сообщает, если портал перестал принимать запросы бота: карточки и "
                 "переписка в это время копятся у нас. Одиночный сбой пропускается — "
                 "тревога только после нескольких неудач подряд."),
        "default": lambda: settings.bitrix_health_enabled,
        "note": lambda: ("" if settings.bitrix24_webhook_url
                         else "⚠️ Вебхук Битрикса не настроен."),
    },
    "tour_facts_enabled": {
        "title": "Запоминать сказанное клиентом сразу",
        "desc": ("Направление, город вылета, даты, бюджет и состав попадают в карточку в тот "
                 "момент, когда клиент их назвал, — не дожидаясь, пока бот запустит подбор. "
                 "Раньше карточка оставалась пустой, если до подбора дело не дошло."),
        "default": lambda: settings.tour_facts_enabled,
        "note": lambda: "",
    },
    "offer_change_notice_enabled": {
        "title": "Сигнал «клиент передумал»",
        "desc": ("Если клиент уже получил подборку и после этого сменил страну или город "
                 "вылета, менеджеру уходит короткое сообщение «было → стало». Смену "
                 "бюджета, дат и состава бот отрабатывает сам и не беспокоит."),
        "default": lambda: False,
        "note": lambda: "",
    },
    "panel_polish_dec_enabled": {
        "title": "Шлифовка панели (декабрь)",
        "desc": "Сегодня первым, свёрнутая просрочка, WhatsApp и договор на виду, перенос на телефоне.",
        "default": lambda: settings.panel_polish_dec_enabled,
        "note": lambda: "",
    },
    "panel_simple_mode_enabled": {
        "title": "Простой режим панели",
        "desc": ("Порог входа для менеджера: вторичные действия прячутся, пока не нужны "
                 "(разбор списка, перенос задач), а после входа менеджер попадает на «Фокус» — "
                 "один клиент за раз. Ни одна возможность не удаляется. У полного админа "
                 "домашний экран прежний."),
        "default": lambda: settings.panel_simple_mode_enabled,
        "note": lambda: "замер 21.10: в инбоксе 199 элементов, в работе менеджера — 5",
    },
    "kg_entry_enabled": {
        "title": "Въездные визы в КР (ТЗ Гриши)",
        "desc": ("Бот распознаёт на визовом номере разговор про въезд ИНОСТРАНЦА в "
                 "Кыргызстан и ведёт его отдельно от выездных виз для граждан КР. "
                 "При сомнении остаётся прежнее поведение. Пока речь не разрешена "
                 "отдельным тумблером, исход один — передача специалисту."),
        "default": lambda: settings.kg_entry_enabled,
        "note": lambda: "воронка остаётся «визы»; выездной клиент ветку не задевает",
    },
    "kg_entry_say_confirmed_enabled": {
        "title": "Разрешить боту произносить въездные правила",
        "desc": ("Отдельно от самой ветки. Пока выключено, бот НЕ называет режим въезда, "
                 "лимит дней и срок регистрации, даже если единица знаний подтверждена "
                 "человеком. Включать только после приёмки источников Гришей (J05)."),
        "default": lambda: settings.kg_entry_say_confirmed_enabled,
        "note": lambda: "подтверждённых единиц знаний: 0 из 208",
    },
    "kg_entry_stop_factors_enabled": {
        "title": "Стоп-факторы 4.1: работа по туристической визе",
        "desc": ("Клиент сам говорит, что будет работать, и просит при этом "
                 "туристическую, гостевую или деловую визу. Бот обязан сказать, что "
                 "так нельзя, и создать заявку специалисту. Распознаёт КОД по реплике "
                 "клиента, а не модель по промпту: на живой модели эта история не "
                 "проходила с самого начала — бот задавал уточняющий вопрос вместо "
                 "ответа. Единое разрешение боту произносить не разрешено — эта "
                 "рекомендация уходит менеджеру в причину передачи."),
        "default": lambda: settings.kg_entry_stop_factors_enabled,
        "note": lambda: "запрет общий для всех гражданств; сумм и сроков не называет",
    },
    "kg_entry_routing_v2_enabled": {
        "title": "Маршрутизация v2: кто попадает во въездную ветку",
        "desc": ("Распознаёт падежи («визы Кыргызстана», «из Кыргызстана»), формы "
                 "глаголов («въехал», «entered»), кыргызский язык («Кыргызстанга виза "
                 "керекпи»). «Бишкек» сам по себе ветку больше НЕ включает: 26.10 из-за "
                 "него запрос билетов Бишкек — Сеул уехал в ветку для иностранцев. И "
                 "главное: при сомнении бот спрашивает «в Кыргызстан или из "
                 "Кыргызстана?», а не уводит клиента молча в выездную воронку."),
        "default": lambda: settings.kg_entry_routing_v2_enabled,
        "note": lambda: ("замер прода 28.10: из 2324 диалогов потеряно 4 (все мусор), "
                         "но 1 из 8 за пять дней забран неверно"),
    },
    "kg_entry_outbound_isolation_enabled": {
        "title": "Въездной клиент не получает выездные автоответы",
        "desc": ("Иностранцу, который едет В Кыргызстан, на вопрос «какие документы» "
                 "уходил список для выездных виз (страховка, справка с работы), на "
                 "«сколько стоит» — обещание назвать прайс, а фразу бота про Единое "
                 "разрешение ремень подменял на «рабочими визами не занимаемся (США: "
                 "B1/B2…)». С этим тумблером выездной FAQ и выездной ремень для "
                 "въездного диалога не срабатывают; выездные клиенты на том же номере "
                 "получают всё как прежде."),
        "default": lambda: settings.kg_entry_outbound_isolation_enabled,
        "note": lambda: "PM-ревью 30.10: воспроизведено прямым вызовом, на живой модели не мерили",
    },
    "kg_entry_fees_reply_enabled": {
        "title": "Бот называет цену электронной визы в Кыргызстан",
        "desc": ("На прямой вопрос иностранца «сколько стоит виза» бот называет цену с нашим "
                 "оформлением: туристическая на 30 дней (однократная) 102$ / срочно 210$, "
                 "деловая (многократная) на 1 месяц 120$ / 260$, на 2 месяца 155$ / 297$, "
                 "на 3 месяца 188$ / 381$; гражданам Узбекистана — бизнес-виза 90 дней, "
                 "5500 сом. Добавляет: гарантий нет, при отказе оплата не возвращается. "
                 "Про рабочие, учебные и транзитные визы, штрафы и продление бот сумм "
                 "по-прежнему не называет и передаёт вопрос специалисту."),
        "default": lambda: settings.kg_entry_fees_reply_enabled,
        "note": lambda: ("цены — ответы Марселя на встрече 09.12.2026 "
                         "(docs/sources/2026-12/marsel-otvety-2026-12-09.md)"),
    },
    "visa_usa_business_price_enabled": {
        "title": "США: деловая поездка 600$",
        "desc": ("Без тумблера бот на любой вопрос о цене по США называет 250$ — и "
                 "деловому клиенту тоже. С тумблером: назвал деловую цель — 600$, цель "
                 "не назвал — обе ставки, туристическая 250$ и деловая 600$. Консульский "
                 "сбор 185$ называется в обоих случаях, как и раньше."),
        "default": lambda: settings.visa_usa_business_price_enabled,
        "note": lambda: "600$ — Гриша 05.11 устно, Марсель 13.11.2026 письменно",
    },
    "kg_entry_manager_access_enabled": {
        "title": "Въездная CRM по PDF доступна визовым менеджерам",
        "desc": ("Экраны «въезд в Кыргызстан» (анкета, заявки, документы, сроки, "
                 "статусы) открываются менеджерам визового направления по их услугам, "
                 "а не только полному администратору. Туровые менеджеры, чужие услуги "
                 "и прямые ссылки закрыты на сервере. Публикация знаний, решения по "
                 "единицам базы и импорт остаются за администратором."),
        "default": lambda: settings.kg_entry_manager_access_enabled,
        "note": lambda: ("работает только при ADMIN_KG_ENTRY_ENABLED=true; "
                         "действия по политикам (интервью, уведомления, расчёты) "
                         "требуют оператора в политике"),
    },
    "panel_missing_cards_enabled": {
        "title": "Список «нет карточки в Bitrix»",
        "desc": ("Клиенты, которые писали нам, но карточка в портале по ним так и не "
                 "появилась: зеркало не сработало, портал отвечал отказом или тумблер "
                 "был выключен. Экран только читает и даёт скачать список номеров, "
                 "ничего в Bitrix не создаёт."),
        "default": lambda: settings.panel_missing_cards_enabled,
        "note": lambda: "замер прода 21.10: 811 диалогов без карточки, из них 355 не в архиве",
    },
    "panel_manual_lead_enabled": {
        "title": "«Новый клиент» вручную (замена Bitrix)",
        "desc": ("Кнопка в меню «Ещё»: менеджер заводит клиента, который позвонил, пришёл в "
                 "офис или написал в Instagram. Карточка — на WhatsApp-номер его направления, "
                 "закреплена за автором, бот в неё не вмешивается. Клиенту ничего не уходит."),
        "default": lambda: settings.panel_manual_lead_enabled,
        "note": lambda: "",
    },
    "panel_send_once_enabled": {
        "title": "Текст из панели: одна отправка на форму",
        "desc": ("Повтор формы возвращает сохранённый результат. Таймаут и пустой ID "
                 "WhatsApp — неизвестный исход. Только обычная панель и текст; "
                 "PostgreSQL хранит ключ после рестарта."),
        "default": lambda: settings.panel_send_once_enabled,
        "note": lambda: "",
    },
    "panel_send_unknown_status_enabled": {
        "title": "«Неизвестно, дошло ли» вместо «не доставлено»",
        "desc": ("Если WhatsApp не ответил вовремя или оборвал связь уже после отправки, "
                 "сообщение могло дойти до клиента. Тогда в чате пишется «Не уверены, что "
                 "дошло — проверьте в WhatsApp», а повтор — только с подтверждением «клиент "
                 "может получить сообщение дважды». Явный отказ (нет связи, не оплачено) — "
                 "по-прежнему «не доставлено»."),
        "default": lambda: settings.panel_send_unknown_status_enabled,
        "note": lambda: "",
    },
    "panel_bitrix_archive_enabled": {
        "title": "Архив Битрикса: поиск старого клиента",
        "desc": ("Страница в «Ещё» у администратора: поиск по телефону в выгрузке Битрикса "
                 "(контакт, лиды, сделки, комментарии). Только чтение файлов архива на "
                 "сервере, в портал не ходит. Менеджерам пока не открыта: направление "
                 "клиента в архиве надёжно не определяется."),
        "default": lambda: settings.panel_bitrix_archive_enabled,
        "note": lambda: ("каталог: " + (settings.bitrix_archive_dir or "не задан (BITRIX_ARCHIVE_DIR)")),
    },
    "panel_pilot_summary_enabled": {
        "title": "Сводка пилота для руководителя направления",
        "desc": ("Страница в «Ещё»: за сегодня, вчера и 7 дней — новые обращения, ответы из "
                 "панели, сколько клиентов ждали дольше X минут, ошибки отправки, продажи; по "
                 "менеджерам, каждая цифра раскрывается в список. Видят полный админ и "
                 "руководители из PANEL_DIRECTION_LEADS — только своё направление."),
        "default": lambda: settings.panel_pilot_summary_enabled,
        "note": lambda: ("руководители: " + (", ".join(f"{d}: {', '.join(v) or '—'}" for d, v in
                         (settings.panel_direction_leads or {}).items()) or "не заданы")),
    },
    "auto_close_after_touches_enabled": {
        "title": "Закрывать лид сам после трёх касаний",
        "desc": ("Ответ Медины 11.11.2026 (вопрос 4): «Если клиент не отвечает, "
                 "переводим его в стадию „Не реализовано“ с причиной „Не выходит на "
                 "связь“. При этом сохраняем всю историю переписки». С тумблером это "
                 "делает система: когда все три касания сделаны и после последнего "
                 "клиент молчит ещё несколько дней, исход становится «Слился», "
                 "причина — «Не отвечает». Переписка остаётся целой; если клиент "
                 "напишет снова, исход и причина снимаются сами — но только наши, "
                 "ручной «Слился» менеджера остаётся. Закрытий не больше "
                 "20 в сутки, и клиент, ответивший после касаний, не закрывается "
                 "вовсе. Нужно, потому что "
                 "вручную «Слился» не ставят почти никогда: на 11.11 таких отметок "
                 "в базе было НОЛЬ при 4574 диалогах."),
        "default": lambda: settings.auto_close_after_touches_enabled,
        "note": lambda: (f"после {settings.auto_close_after_days} дн молчания, "
                         f"не больше {settings.auto_close_batch_limit} за прогон"),
    },
    "lost_reason_enabled": {
        "title": "Спрашивать причину, когда клиент слился",
        "desc": ("Ответы Медины 11.11.2026 (вопрос 5): отдельная стадия «некачественный "
                 "клиент» не нужна, нужна ПРИЧИНА у отказа. С тумблером при нажатии "
                 "«Слился» менеджер выбирает одну из восьми: не отвечает, не "
                 "заинтересован, высокая стоимость, передумал, ушёл в другую компанию, "
                 "не подходит по требованиям, ошибка или спам, отложил поездку. "
                 "Причина видна в карточке и попадает в журнал рядом с исходом; при "
                 "смене исхода на другой она стирается. Без тумблера «Слился» "
                 "работает как раньше, одним нажатием."),
        "default": lambda: settings.lost_reason_enabled,
        "note": lambda: f"причин в справочнике: {len(LOST_REASONS)}",
    },
    "visa_card_fields_enabled": {
        "title": "Отдельные поля визовой карточки",
        "desc": ("Ответы Медины 11.11.2026 (вопрос 6): гражданство, страна назначения, "
                 "тип визы, даты поездки и стоимость вместо свободной анкеты — чтобы по "
                 "ним можно было фильтровать и собрать её отчёт «клиенты по странам» "
                 "(вопрос 21). Заполняет МЕНЕДЖЕР руками в карточке; бот сюда ничего не "
                 "пишет. Замер 12.11.2026 по 2418 боевым визовым диалогам: анкета пуста "
                 "у 94%, а туровый разбор переписки даёт для виз неверные данные — "
                 "страны «Турция/Таиланд», куда виза кыргызстанцу не нужна, и даты в "
                 "2027 году. Поэтому автозаполнение не подключено: пустое поле честнее "
                 "неверного. Блок виден только в визовой воронке."),
        "default": lambda: settings.visa_card_fields_enabled,
        "note": lambda: f"типов визы в справочнике: {len(VISA_TYPES)}",
    },
    "task_autoclose_on_reply_enabled": {
        "title": "Автозадачи закрываются сами, когда менеджер ответил",
        "desc": ("Бот ставит задачи «позвонить» (ночная заявка, касания 1/3/6). Менеджер "
                 "отвечает клиенту с телефона — ответ виден в переписке, а задача висела. "
                 "С тумблером задачу, поставленную БОТОМ, закрываем как выполненную, если "
                 "после её создания менеджер написал этому клиенту. Задачи, поставленные "
                 "человеком, не трогаем. Клиенту ничего не уходит."),
        "default": lambda: settings.task_autoclose_on_reply_enabled,
        "note": lambda: "",
    },
    "assistant_enabled": {
        "title": "Помощник «Спросить» в панели (только чтение)",
        "desc": ("Окно, куда менеджер пишет вопрос обычным языком: кто ждёт ответа, что с "
                 "клиентом, мои задачи, цифры отчёта, где что в панели. Отвечает данными "
                 "панели с правами того, кто спросил, ничего не меняет и клиентам не пишет. "
                 "Менеджеру нужен ещё личный тумблер assistant_enabled:<логин> (пилот)."),
        "default": lambda: settings.assistant_enabled,
        "note": lambda: "",
    },
    "visa_touch_tasks_enabled": {
        "title": "Касания до договора — задачи менеджеру",
        "desc": ("Ответы Медины 11.11.2026 (вопросы 2 и 3): «хотелось бы, чтобы система "
                 "автоматически напоминала менеджеру о необходимости связаться». Бот "
                 "НЕ пишет клиенту — он создаёт задачу владельцу лида, а её готовый "
                 "текст кладёт в комментарий, чтобы скопировать и отправить самому. "
                 "График: 1 день, 3 дня, 6 дней молчания, не больше трёх касаний. "
                 "Берутся лиды, где последними писали МЫ и клиент не ответил, включая "
                 "перехваченные менеджером (автодожим такие пропускает). Ограничители: "
                 "не больше порции за прогон и не старше 30 дней молчания — урок 07.09, "
                 "когда дожим собрался отправить 818 сообщений залпом."),
        "default": lambda: settings.visa_touch_tasks_enabled,
        "note": lambda: (f"график {','.join(str(d) for d in settings.touch_after_days)} дн, "
                         f"порция {settings.touch_batch_limit}, не старше "
                         f"{settings.touch_max_age_days} дн"
                         + ("" if not settings.followup_enabled else
                            " | ⚠️ автодожим бота тоже включён — клиент получит два касания")),
    },
    "tours_group_search_enabled": {
        "title": "Туры: группы больше 8 человек",
        "desc": ("01.12.2026: TourVisor ищет максимум 8 взрослых. На «10-12 человек» поиск "
                 "падал, и клиент слышал «поиск временно недоступен». С тумблером бот ищет "
                 "на двоих, говорит клиенту, что цена за двоих, и передаёт группу менеджеру."),
        "default": lambda: settings.tours_group_search_enabled,
        "note": lambda: "",
    },
    "touch_hygiene_enabled": {
        "title": "Касания: не дублировать и снимать после исхода",
        "desc": ("Симуляция месяца 30.11.2026. Два правила для касаний 1/3/6: (1) клиенту "
                 "поставили «Оплатил» или «Слился» — открытые касания по нему отменяются; "
                 "(2) касание не ставится, если по клиенту человек уже поставил открытую "
                 "задачу на сегодня или просроченную (на проде было 9 таких пар). Задачи, "
                 "поставленные человеком, не трогаем. Клиенту ничего не уходит."),
        "default": lambda: settings.touch_hygiene_enabled,
        "note": lambda: "",
    },
    "touch_supersede_enabled": {
        "title": "Касания: новое заменяет прежнее",
        "desc": ("11.12.2026: у 252 клиентов висело по 2–4 касания разом — «Касание 1» не "
                 "сделано, а сверху уже «Касание 2» и «3». С тумблером новое касание "
                 "отменяет прежнее открытое касание того же клиента: у клиента одна задача. "
                 "Задачи, поставленные человеком, не трогаем. Уже накопленное не чистит — "
                 "это отдельная разовая команда. Клиенту ничего не уходит."),
        "default": lambda: settings.touch_supersede_enabled,
        "note": lambda: "",
    },
    "panel_fresh_first_enabled": {
        "title": "Свежие лиды сверху (Входящие, Фокус, доска, поиск)",
        "desc": ("Показ Грише 14.11.2026: панель показывала старые лиды, а не свежие. "
                 "Сортировка «дольше всех ждёт — выше» поднимала брошенные диалоги "
                 "месячной давности, свежие уходили за обрезку страницы. С тумблером: "
                 "ждущие ответа не дольше потолка — наверху (дольше ждёт — выше), "
                 "остальное — по свежести последнего сообщения; доска и поиск — по "
                 "свежести. Ничего не скрывается и не архивируется. Выключение "
                 "возвращает прежний порядок мгновенно."),
        "default": lambda: settings.panel_fresh_first_enabled,
        "note": lambda: f"потолок ожидания {settings.panel_fresh_wait_cap_hours} ч",
    },
    "panel_board_column_cap_enabled": {
        "title": "Доска: не больше N карточек в колонке",
        "desc": ("Замер 27.11.2026: доска виз — 6.5 МБ и 2692 карточки одной страницей, "
                 "опрос перерисовывает её каждые 15 секунд — панель лагает. С тумблером в "
                 "колонке видны первые N (по текущей сортировке; вместе со «Свежие лиды "
                 "сверху» — самые свежие), счётчик колонки и метрики — по всем, кнопка "
                 "«Показать все» снимает обрезку. Ничего не скрывается из базы."),
        "default": lambda: settings.panel_board_column_cap_enabled,
        "note": lambda: f"N = {settings.panel_board_column_cap}",
    },
    "board_stale_column_enabled": {
        "title": "Доска: давние диалоги — в отдельную колонку",
        "desc": ("Просьба Алана 30.11.2026: диалоги старше месяца мешают новым и актуальным. "
                 "С тумблером карточка, где последнее сообщение старше N дней, уходит из "
                 "рабочих колонок в последнюю колонку «Старше N дн.» (там свежие сверху). "
                 "Кроме «Требуют ответа» — забытые клиенты остаются на виду. Перетаскивать "
                 "в эту колонку и из неё нельзя. "
                 "Стадия, исход и переписка не меняются, ничего не архивируется; клиент "
                 "написал снова — карточка сама вернулась в свою колонку. Метрики доски "
                 "считаются по всем. Выключение возвращает прежний вид мгновенно."),
        "default": lambda: settings.board_stale_column_enabled,
        "note": lambda: f"N = {settings.board_stale_days}",
    },
    "board_columns_by_direction_enabled": {
        "title": "Колонки доски — свои для каждого направления",
        "desc": ("Решение Алана 11.11.2026 по ответам Медины. Доска была одна на все "
                 "направления: у виз показывались «Квалификация» и «Подбор / оценка», "
                 "которых в визовой работе нет. С тумблером у виз свои названия и "
                 "порядок: Новый лид → В работе → Консультация → Ожидаем ответ → "
                 "Касания → Записан в офис → У менеджера. Стадии диалога НЕ меняются, "
                 "поэтому перенос карточки мышью, детекторы и отчёты работают как "
                 "раньше, а выключение тумблера возвращает прежний вид мгновенно. "
                 "Туры и билеты остаются на общем наборе."),
        "default": lambda: settings.board_columns_by_direction_enabled,
        "note": lambda: "",
    },
    "awaiting_working_hours_enabled": {
        "title": "«Клиент ждёт» — считать только рабочие часы",
        "desc": ("Ответ заказчика 2.5 от 05.11.2026 про рабочее окно CRM. Сейчас сторож "
                 "считает ожидание по календарю: клиент написал в 23:00 — к утру "
                 "«ждёт 11 часов», и пинги идут ночью и у виз с 9 до 10, когда "
                 "менеджеров нет. С тумблером ожидание считается в рабочих минутах "
                 "направления (туры с 9:00, визы с 10:00, пн–сб) — тем же счётчиком, "
                 "которым уже считает очередь «ждут ответа» и сводка пилота. "
                 "ПОРОГ ДЕТЕКТОРА ОТ ЭТОГО МЕНЯЕТСЯ: до включения — калибровка на "
                 "истории (scripts/alert_replay.py)."),
        "default": lambda: settings.awaiting_working_hours_enabled,
        "note": lambda: f"порог X = {settings.alert_awaiting_minutes} мин",
    },
    "manager_sees_direction_cases_enabled": {
        "title": "Менеджер видит всех клиентов своего направления",
        "desc": ("Ответ заказчика 2.1 от 05.11.2026. До этого менеджер видел в реестре "
                 "услуг только СВОИХ клиентов: направление считалось командой, а не "
                 "общим доступом. С тумблером в списке «все» видны услуги коллег по "
                 "своему направлению — чужое направление по-прежнему закрыто. "
                 "Видеть — не значит двигать: этап и деньги правит только владелец, "
                 "для вмешательства клиента нужно сначала забрать себе."),
        "default": lambda: settings.manager_sees_direction_cases_enabled,
        "note": lambda: "",
    },
    "manager_can_take_colleague_dialog_enabled": {
        "title": "Менеджер может забрать клиента коллеги",
        "desc": ("Ответ заказчика 2.2 от 05.11.2026. Отменяет правило «перехват чужого "
                 "запрещён» ВНУТРИ своего направления: менеджер жмёт «Взять себе» на "
                 "диалоге коллеги и становится владельцем переписки; открытые задачи "
                 "уходят с клиентом. Между направлениями запрет остаётся. Передать "
                 "клиента ТРЕТЬЕМУ менеджеру по-прежнему может только администратор: "
                 "это распоряжение чужой работой, а не взятие на себя. Передача "
                 "пишется в журнал. С 11.11.2026 вместе с клиентом переезжает и его "
                 "УСЛУГА: незавершённые дела этого направления переходят новому "
                 "владельцу, закрытые остаются как есть. Если услуга не перешла "
                 "(например, её заблокировала другая операция), это видно в карточке "
                 "и чинится переназначением — взятие клиента из-за такой ошибки не "
                 "откатывается."),
        "default": lambda: settings.manager_can_take_colleague_dialog_enabled,
        "note": lambda: ("" if settings.reassign_moves_tasks_enabled else
                         "ℹ️ «Дела переходят вместе с клиентом» выключен — задачи "
                         "останутся у прежнего владельца."),
    },
    "reassign_moves_tasks_enabled": {
        "title": "Передача клиента переносит его задачи",
        "desc": ("Когда администратор передаёт клиента другому менеджеру, открытые задачи "
                 "по этому клиенту (звонки, встречи) уходят новому владельцу. Каждый перенос "
                 "пишется в историю задачи. Клиенту ничего не уходит."),
        "default": lambda: settings.reassign_moves_tasks_enabled,
        "note": lambda: "",
    },
    "panel_client_card_enabled": {
        "title": "Заметки и карточка клиента (замена Bitrix)",
        "desc": ("Внутренние заметки менеджера в переписке и карточка клиента: все его "
                 "обращения, задачи, услуги, заметки и история ответственных. Только своё "
                 "направление. Клиенту ничего не уходит."),
        "default": lambda: settings.panel_client_card_enabled,
        "note": lambda: "",
    },
    "pilot_reply_queue_enabled": {
        "title": "Очередь «ждут ответа» (пилот виз)",
        "desc": ("Отдельный список: клиент ждёт ответа менеджера дольше X рабочих минут "
                 "(часы приёма, ночь не считается). Свои и ничьи диалоги, дольше всех — сверху."),
        "default": lambda: settings.pilot_reply_queue_enabled,
        "note": lambda: f"X = {settings.pilot_reply_sla_minutes} мин (ждёт решения Гриши)",
    },
    "panel_send_media_enabled": {
        "title": "Отправка файлов из панели",
        "desc": ("Менеджер прикладывает фото или документ (PDF, JPG, PNG, WEBP, DOCX, XLSX) "
                 "в окне диалога, клиент получает его в WhatsApp. Проверки владельца — как у "
                 "текста. Включать после проверки на тестовом номере."),
        "default": lambda: settings.panel_send_media_enabled,
        "note": lambda: "",
    },
    "panel_media_view_enabled": {
        "title": "Просмотр файлов клиента в панели",
        "desc": ("Ссылка «Открыть» у фото и документов клиента: файл берётся из WhatsApp "
                 "через Wappi по запросу, у нас не хранится."),
        "default": lambda: settings.panel_media_view_enabled,
        "note": lambda: "",
    },
    "sale_by_full_payment_enabled": {
        "title": "Продажа = полная оплата по договору",
        "desc": ("После каждой денежной операции в карточке услуги бот считает баланс: если "
                 "оплаты в валюте договора покрыли его сумму, диалог клиента отмечается "
                 "«оплатил», а в журнал пишется продажа с делом и суммой. Частичная оплата — "
                 "не продажа; уже поставленный исход не перезатирается; возврат после продажи "
                 "«оплатил» не снимает, только помечает. Bitrix не трогает."),
        "default": lambda: settings.sale_by_full_payment_enabled,
        "note": lambda: "",
    },
    "sale_check_panel_contract_enabled": {
        "title": "Вечерняя ссылка «Оплатил» — в панель, не в Bitrix",
        "desc": ("Ответ менеджера по вечерней ссылке по-прежнему отмечает диалог, но лид в "
                 "Bitrix в «Подписан» не переводится, а страница ведёт к договору в панели — "
                 "сумму и оплаты вносят там."),
        "default": lambda: settings.sale_check_panel_contract_enabled,
        "note": lambda: "",
    },
    "bitrix_read_back_enabled": {
        "title": "Учёт продаж из Bitrix",
        "desc": ("Каждые 10 минут забирать из портала лиды «Подписан» и отмечать туровые "
                 "диалоги проданными. Сейчас это единственный автоматический учёт продаж — "
                 "выключать только при отказе от Bitrix."),
        "default": lambda: settings.bitrix_read_back_enabled,
        "note": lambda: "",
    },
    "bitrix_autodeal_enabled": {
        "title": "Автосоздание сделок Bitrix",
        "desc": "Создавать сделку в туровой воронке после статуса «Подписан».",
        "default": lambda: settings.bitrix_autodeal_enabled,
        "note": lambda: "",
    },
    "bots_enabled": {
        "title": "Авто-ответы бота (главный рубильник)",
        "desc": ("Если выключить — бот перестаёт отвечать клиентам во всех воронках "
                 "(туры / визы / билеты). Входящие сообщения по-прежнему попадают в панель, "
                 "и менеджеры ведут диалоги вручную. Включите обратно, чтобы бот снова "
                 "отвечал автоматически."),
        "default": lambda: True,
        "note": lambda: "",
    },
    "followup_enabled": {
        "title": "Автодожим молчащих клиентов",
        "desc": ("Если клиент замолчал на этапе квалификации дольше 24 часов, бот сам отправит "
                 "один мягкий напоминающий месседж и переместит карточку в «Повторное касание». "
                 "Ночью (22:00–09:00 по Бишкеку) не беспокоит. Каждому клиенту — не больше одного "
                 "раза; как только клиент ответит, диалог продолжается обычным образом."),
        "default": lambda: settings.followup_enabled,
        "note": lambda: "",
    },
    "followup_enabled:tours": {
        "title": "Автодожим — только по турам",
        "desc": ("Дожим отдельно по воронкам: у туров и виз разные заказчики и разные номера. "
                 "Этот тумблер включает дожим ТОЛЬКО туровым клиентам. Замер 15.09: в очереди "
                 "42 туровых диалога, молчащих от суток до двух недель; уходят порциями по 20 "
                 "каждые 5 минут и только с 09:00 до 22:00 по Бишкеку. Пока выключены и он, и "
                 "общий тумблер — по турам не уходит ничего."),
        "default": lambda: settings.followup_enabled,
        "note": lambda: "",
    },
    "followup_enabled:visa": {
        "title": "Автодожим — только по визам",
        "desc": ("То же самое для визовой воронки (номер GetVisa, заказчик Гриша). Замер 15.09: "
                 "в очереди 77 визовых диалогов — это 77 сообщений его клиентам, поэтому "
                 "включать только с его ведома."),
        "default": lambda: settings.followup_enabled,
        "note": lambda: "",
    },
    "followup_enabled:tickets": {
        "title": "Автодожим — только по билетам",
        "desc": ("То же для воронки авиабилетов. Воронка тонкая, очередь обычно пустая."),
        "default": lambda: settings.followup_enabled,
        "note": lambda: "",
    },
    "dozhim_enabled": {
        "title": "Дожим + ценовая вилка",
        "desc": ("Бот активнее ведёт тёплого клиента в офис или к менеджеру и отрабатывает "
                 "возражение по цене без обещания скидок, процентов или специальных цен."),
        "default": lambda: settings.dozhim_enabled,
        "note": lambda: "",
    },
    "tours_cards_enabled": {
        "title": "Подборка туров карточками",
        "desc": ("Бот присылает клиенту варианты в том же виде, что и менеджеры: отдельная "
                 "карточка на отель — название, звёзды, вылет и курорт, дата и ночи, тип "
                 "номера и состав, питание, цена. Пять вариантов за раз, дешёвые сверху, и "
                 "ссылка на страницу подборки, где клиент листает их с фото. Без тумблера "
                 "бот пересказывает варианты своими словами и умещает в пару фраз один отель."),
        "default": lambda: settings.tours_cards_enabled,
        "note": lambda: ("" if settings.public_base_url
                         else "не задан PUBLIC_BASE_URL — карточки уйдут без ссылки на подборку"),
    },
    "admin_workday_enabled": {
        "title": "«Рабочий день» и карточка услуги",
        "desc": ("Экран, где видно договоры, остаток денег, брони, билеты и задачи — всё, "
                 "что система уже знает об услуге. Услуги выстроены по срочности, и рядом "
                 "с каждой написано, ПОЧЕМУ она выше: просроченная задача, неоплаченный "
                 "остаток, бронь без подтверждения. Отдельно сверху — задачи, взятые в "
                 "работу и не завершённые: по ним неизвестно, ушло ли сообщение клиенту. "
                 "OFF: маршрутов нет, ссылки в меню нет, панель прежняя."),
        "default": lambda: settings.admin_workday_enabled,
        "note": lambda: _workday_note(),
    },
    "contract_print_enabled": {
        "title": "Договор по услуге для печати",
        "desc": ("Показывает сотруднику печатную форму договора для подписи клиентом на бумаге. "
                 "Доступ совпадает с просмотром карточки услуги. Печать не присваивает номер "
                 "и не фиксирует подписание. OFF: страницы и ссылки нет."),
        "default": lambda: settings.contract_print_enabled,
        "note": lambda: "Реквизиты Исполнителя задаются в CONTRACT_COMPANY_*; пустые поля отмечены в договоре.",
    },
    "service_cases_enabled": {
        "title": "Запись в реестр услуг",
        "desc": ("Разрешает ДЕЙСТВИЯ над услугами: двигать этапы, вносить оплаты, "
                 "фиксировать возвраты, закрывать задачи. Отдельно от показа — можно "
                 "включить «Рабочий день» и посмотреть на реальных данных, ничего не "
                 "меняя. OFF: экран виден, кнопки действий заблокированы, и любая "
                 "попытка записи честно отвечает «запись выключена»."),
        "default": lambda: settings.service_cases_enabled,
        "note": lambda: "",
    },
    "admin_focus_enabled": {
        "title": "Экран «Фокус» — кому ответить сейчас",
        "desc": ("Один экран вместо трёх. Сейчас на вопрос «с кем работать прямо сейчас» "
                 "отвечают доска, «Покупатели сегодня» и «Горячий лист» — менеджер сам "
                 "решает, какому верить. «Фокус» показывает следующего клиента крупно: что "
                 "спросил, сколько ждёт, бриф от ИИ и поле ответа. Рекламный мусор в начало "
                 "очереди не ставится. Действия те же, что на доске."),
        "default": lambda: settings.admin_focus_enabled,
        "note": lambda: "",
    },
    "admin_new_look_enabled": {
        "title": "Новый вид панели",
        "desc": ("Новый визуальный язык: бирюзовая палитра вместо синей, шрифт Onest, "
                 "спокойная шапка и полноценная тёмная тема с кнопкой переключения — "
                 "панель открывают и ночью. Разметка, кнопки и действия те же самые: "
                 "выключили тумблер — вернулся прежний вид, без выкатки."),
        "default": lambda: settings.admin_new_look_enabled,
        "note": lambda: "меняется только внешний вид, функционал не трогается",
    },
    "admin_chat_redesign_enabled": {
        "title": "Новый вид переписки",
        "desc": ("Экран диалога «Пальма»: читаемые пузыри вместо прежних — в тёмной теме "
                 "старые давали контраст 1.52:1 при норме 4.5, то есть переписку бота и "
                 "менеджера было физически не прочитать. Шапка в одну строку с контекстом "
                 "«продукт · этап · сколько ждёт клиент · кто ведёт», телефон и остальное — "
                 "в меню, быстрые ответы лентой вместо семи кнопок столбиком, досье "
                 "свёрнуто под перепиской. Действия и эндпоинты те же: выключили тумблер — "
                 "вернулся прежний экран, без выкатки."),
        "default": lambda: settings.admin_chat_redesign_enabled,
        "note": lambda: "меняется только вид переписки, отправка и перехват не трогаются",
    },
    "admin_inbox_limit_enabled": {
        "title": "Инбокс страницей, а не всей базой",
        "desc": ("Сейчас список «Ждут ответа» отдаётся целиком — на проде это 1.95 МБ и 1012 "
                 "карточек в одном ответе, и он перезагружает себя каждые 10 секунд, то есть "
                 "около 12 МБ в минуту на телефон менеджера. Замер: с тумблером тот же список "
                 "весит 0.11 МБ. Показываются первые "
                 "60, остальные — по кнопке «Показать все»; счётчики, поиск и массовый архив "
                 "по-прежнему работают по всей базе."),
        "default": lambda: settings.admin_inbox_limit_enabled,
        "note": lambda: f"на странице {settings.admin_inbox_page_size} карточек",
    },
    "bitrix_prefer_openline_lead": {
        "title": "Бот пишет в карточку менеджера (Bitrix)",
        "desc": ("Сейчас бот заводит в Битриксе собственную карточку, которую менеджер "
                 "не видит: она принадлежит служебному аккаунту. С этим тумблером бот "
                 "дописывает переписку в ту карточку клиента, которую менеджер уже "
                 "открывает — созданную интеграцией WhatsApp. Если такой карточки ещё "
                 "нет, бот подождёт 10 минут и только потом заведёт свою, сразу на "
                 "нужного менеджера. Клиенту при этом ничего не отправляется."),
        "default": lambda: settings.bitrix_prefer_openline_lead,
        "note": lambda: ("" if settings.bitrix_assignee_by_bot
                         else "не задан BITRIX_ASSIGNEE_BY_BOT — запасные карточки уйдут без владельца"),
    },
    "wappi_health_enabled": {
        "title": "Проверка каналов у Wappi",
        "desc": ("Каждые несколько минут спрашивает у Wappi состояние каждого номера "
                 "WhatsApp: авторизован ли он и открыто ли приложение. Если номер "
                 "отвалился и ждёт QR — уведомление приходит сразу, а не через часы "
                 "тишины. Отдельно предупреждает, когда подписка Wappi по номеру подходит "
                 "к концу: иначе канал однажды умрёт молча. Ложных тревог не даёт: это "
                 "точный ответ Wappi, а не догадка по молчанию клиентов."),
        "default": lambda: settings.wappi_health_enabled,
        "note": lambda: ("" if settings.wappi_token
                         else "не задан WAPPI_TOKEN — проверка молчит"),
    },
    "wappi_webhook_types_check_enabled": {
        "title": "Проверка типов вебхуков у Wappi",
        "desc": ("01.12.2026: у новых номеров Wappi были включены не все типы вебхуков — "
                 "ответы менеджеров с телефона до бота не доходили, и бот отвечал поверх "
                 "менеджера. С тумблером сторож каналов предупреждает, если у номера нет "
                 "любого из пяти нужных типов, и пишет, что из-за этого не работает."),
        "default": lambda: settings.wappi_webhook_types_check_enabled,
        "note": lambda: ("" if settings.wappi_health_enabled
                         else "выключена проверка каналов у Wappi — эта проверка внутри неё"),
    },
    "channel_heartbeat_enabled": {
        "title": "Сторож тишины на каналах (предохранитель)",
        "desc": ("Запасная проверка к основной: следит, что по каждому номеру вообще "
                 "приходят сообщения, и зовёт владельца, если по каналу тихо дольше "
                 "12 часов. Нужна для случая, когда номер авторизован, но сообщения до "
                 "нас не доходят — такое Wappi не покажет. Порог намеренно большой: по "
                 "замеру за 21 сутки более чувствительные пороги давали 2-5 ложных "
                 "тревог в сутки, а от шумного сторожа отписываются."),
        "default": lambda: settings.channel_heartbeat_enabled,
        "note": lambda: "",
    },
    "service_notes_shield_enabled": {
        "title": "Не проговаривать служебные заметки клиенту",
        "desc": ("Боту на каждый ход подкладывают служебные справки — сегодняшняя дата, "
                 "часы приёма, язык клиента, текст объявления. Технически они приходят "
                 "как будто их написал клиент, и на пустой ход («Спасибо», «Хорошо», "
                 "фото) бот отвечает на справку, а не человеку: «Спасибо! Я учёл: "
                 "сегодня 21.08.2026, рабочие часы 09:00–19:00… Готов помогать "
                 "клиентам!». Так было 9 раз с 11 июля, в последний — при менеджере. "
                 "Тумблер прячет справки за рамку «это не речь клиента» и вырезает из "
                 "ответа проговорки, если они всё же случились."),
        "default": lambda: settings.service_notes_shield_enabled,
        "note": lambda: "",
    },
    "schengen_total_fix_enabled": {
        "title": "Шенген: не писать «220€ плюс консульский сбор»",
        "desc": ("Прайс верный: сопровождение 100€ + консульский сбор 90€ + сервисный 30€ = "
                 "220€. Но модель, сложив, иногда дописывает «итого 220€ плюс консульский "
                 "сбор оплачивается отдельно» — клиент слышит, что сбор сверху ещё раз "
                 "(симуляция 12.12.2026: 3 из 9 ответов с ценой Шенгена). Тумблер срезает "
                 "такой хвост после «220€», остальной ответ не трогает."),
        "default": lambda: settings.schengen_total_fix_enabled,
        "note": lambda: "",
    },
    "wappi_inbox_enabled": {
        "title": "WhatsApp: потерянное входящее не пропадает молча",
        "desc": ("Каждое сообщение клиента сначала записывается в базу, потом бот его "
                 "разбирает. Если через 10 минут по нему нет доставленного ответа бота или "
                 "менеджера, владельцу уходит сводка в Telegram. Бот сам ничего повторно "
                 "не отправляет. ПЕРЕД включением — миграция inbox_watch_0044."),
        "default": lambda: settings.wappi_inbox_enabled,
        "note": lambda: "",
    },
    "crm_sales_enabled": {
        "title": "Новая CRM продаж: раздел «Заявки» (шаг 1)",
        "desc": ("Туры, авиабилеты, страховки: пул заявок с ответом за 15 минут, «Забрать себе», "
                 "этапы со скриптом и чек-листами, отказ с причиной. Денег, договоров и WhatsApp ещё "
                 "нет. Менеджер видит чужие заявки только коротко. ПЕРЕД включением — миграция "
                 "crm_sales_0045 и crm_sales_0046 и профили сотрудников раздела."),
        "default": lambda: settings.crm_sales_enabled,
        "note": lambda: "",
    },
    "stt_guard_enabled": {
        "title": "Фильтр доверия к расшифровке голосовых",
        "desc": ("Проверяет расшифровку голосового перед тем, как отдать её боту: пустой "
                 "текст, чужой алфавит, склеенные слова, повторы, а на спорных — короткая "
                 "проверка дешёвой моделью. Сейчас работает в режиме наблюдения: вердикт "
                 "виден менеджеру пометкой ⚠️ рядом с расшифровкой, но текст боту всё равно "
                 "уходит и ответы клиенту не меняются. Снять этот тумблер = аварийно "
                 "выключить проверку всем ботам сразу."),
        "default": lambda: settings.stt_guard_enabled,
        "note": lambda: "",
    },
    "bitrix_mirror_enabled": {
        "title": "Зеркалирование диалогов в Bitrix",
        "desc": ("Дублировать переписку (клиент / бот / менеджер) в Bitrix24: на первое "
                 "сообщение создаётся ЛИД, дальше каждая реплика падает комментарием в его "
                 "таймлайн. Менеджер сам конвертит Лид → Сделку после оплаты. Клиенту ничего "
                 "повторно не отправляется. Работает, только если задан вебхук портала."),
        "default": lambda: settings.bitrix_mirror_enabled,
        "note": lambda: ("" if settings.bitrix24_webhook_url
                         else "⚠️ Задайте BITRIX24_WEBHOOK_URL в prod.env, иначе зеркало не работает."),
    },
    "tours_summary_enabled": {
        "title": "Еженедельная тур-сводка владельцу в Telegram",
        "desc": ("Раз в неделю (утро понедельника) отправляет владельцу личным сообщением "
                 "честную сводку по турам из наших данных: лиды, сколько дошло до офиса, "
                 "продажи (по ручным отметкам менеджера), топ-направления, конверсия. "
                 "AI-оценка показывается отдельно с пометкой «не подтверждено». Нужен "
                 "личный Telegram владельца (admin)."),
        "default": lambda: settings.tours_summary_enabled,
        "note": lambda: "",
    },
    "tours_pilot_assign_enabled": {
        "title": "Пилот: закреплять туровые лиды за менеджером",
        "desc": ("Новый клиент по турам автоматически закрепляется за пилотным "
                 "менеджером (чтобы ночные заявки попадали в его личную утреннюю "
                 "сводку). Уже закреплённого клиента не трогает. Бота не перехватывает. "
                 "Только боевой туровый бот."),
        "default": lambda: settings.tours_pilot_assign_enabled,
        "note": lambda: "",
    },
    "night_mode_enabled": {
        "title": "Ночной режим ботов (22:00–08:00)",
        "desc": ("Бот авто-отвечает только ночью по Бишкеку (с 22:00 до 08:00), днём "
                 "молчит — клиентов ведут менеджеры вручную. Входящие всё равно "
                 "попадают в панель и утренний бриф. Не включает выключенного кнопкой "
                 "бота — только сужает окно уже включённого."),
        "default": lambda: settings.night_mode_enabled,
        "note": lambda: "",
    },
    "admin_direction_split_enabled": {
        "title": "Разделить туры и визы (рабочие пространства)",
        "desc": ("Инбокс, поиск и счётчики показывают одно направление, а не смешанный "
                 "список: туры и визы перестают наезжать друг на друга. Полный админ "
                 "переключает направление в шапке, выбор запоминается. У менеджера "
                 "направление одно — его бота, переключателя нет и видимость не растёт: "
                 "разделение только сужает показ, права по-прежнему на скоупе. "
                 "Выключено — как раньше: все воронки в одном списке."),
        "default": lambda: settings.admin_direction_split_enabled,
        "note": lambda: "",
    },
    "authz_enforce_enabled": {
        "title": "Жёсткое владение лидами (без перехвата)",
        "desc": ("Менеджер может писать только своим или ничьим клиентам (ничей лид "
                 "закрепляется за первым ответившим). Чужой диалог — только просмотр; "
                 "передать лид может только администратор — кнопкой «Переназначить» "
                 "или собственным перехватом. "
                 "Выключено — как раньше: мягкое предупреждение «уже ведёт X»."),
        "default": lambda: settings.authz_enforce_enabled,
        "note": lambda: "",
    },
    "visa_autoassign_enabled": {
        "title": "Авто-распределение визовых лидов",
        "desc": ("Новый визовый клиент автоматически закрепляется за следующим менеджером "
                 "по очереди («кто дольше всех не получал»). Бот продолжает отвечать сам — "
                 "назначение только фиксирует владельца и шлёт менеджеру личное уведомление "
                 "в Telegram (если настроен chat_id). Временно убрать менеджера из очереди "
                 "можно тумблером «В очереди виз» ниже."),
        "default": lambda: settings.visa_autoassign_enabled,
        "note": lambda: "",
    },
    "awaiting_telegram_enabled": {
        "title": "Напоминать о ждущем клиенте",
        "desc": ("Если клиент написал, диалог у человека (перехват или передача), и никто "
                 "не ответил дольше 10 минут — владелец диалога получает напоминание в "
                 "личный Telegram. Не чаще раза в час на диалог, не больше 8 за тик и "
                 "только по свежим (до суток): старый лид уже не спасти, а дёргать по нему "
                 "менеджера незачем."),
        "default": lambda: settings.awaiting_telegram_enabled,
        "note": lambda: ("" if any((getattr(m, "telegram_chat_id", "") or "").strip()
                                   for m in settings.manager_list())
                         else "⚠️ Ни у одного менеджера не задан telegram_chat_id — "
                              "напоминания уйдут только владельцу бизнеса."),
    },
    "alerts_enabled": {
        "title": "Watchdog-алерты",
        "desc": ("Уведомлять администратора в WhatsApp, если бот не получает входящих дольше "
                 "30 минут или пошёл всплеск сбоев (LLM/отправка). Помогает заметить, что бот "
                 "«отвалился», раньше, чем начнут жаловаться клиенты."),
        "default": lambda: True,
        "note": lambda: ("" if (settings.alert_whatsapp_to and settings.alert_bot_id)
                         else "⚠️ Чтобы алерты отправлялись, задайте в prod.env номер админа "
                              "(ALERT_WHATSAPP_TO) и бота (ALERT_BOT_ID)."),
    },
}


async def _flag_views() -> list[dict]:
    """Состояние всех тумблеров для рендера (значение из БД, дефолт из env)."""
    from app.core import flags
    states = {key: await flags.get_flag(key, spec["default"]())
              for key, spec in FEATURE_FLAGS.items()}
    views = []
    for key, spec in FEATURE_FLAGS.items():
        # Подсказка «Рабочего дня» зависит от соседнего тумблера — берём его настоящее
        # состояние, а не env-дефолт.
        note = (_workday_note(states["service_cases_enabled"])
                if key == "admin_workday_enabled" else spec["note"]())
        views.append({"key": key, "title": spec["title"], "desc": spec["desc"],
                      "on": states[key], "note": note})
    return views


SCENARIO_LABELS = {"tours": "туры", "visa": "визы", "tickets": "билеты"}


async def _bot_flag_views() -> list[dict]:
    """Эффективное состояние per-bot тумблеров с наследованием от главного рубильника."""
    from app.core import flags
    from app.core.bots import registry
    global_on = await flags.get_flag("bots_enabled", True)
    views = []
    for bot in registry.all():
        on = await flags.get_flag(f"bots_enabled:{bot.id}", global_on)
        channel = "WhatsApp" if bot.wappi_profile_id else "Telegram"
        profile = bot.wappi_profile_id or bot.bitrix_bot_id or bot.bitrix_line_id or ""
        views.append({
            "id": bot.id,
            "key": f"bots_enabled:{bot.id}",
            "title": bot.title or bot.id,
            "scenario": bot.scenario,
            "scenario_label": SCENARIO_LABELS.get(bot.scenario, bot.scenario),
            "channel": channel,
            "profile": profile,
            "on": on,
        })
    return views


async def _stt_flag_views() -> list[dict]:
    """Состояние распознавания отдельно от автоответов и причина последней аварии."""
    from app.core import flags, stt_metrics
    from app.core.bots import registry
    global_on = await flags.get_flag("stt_enabled", settings.stt_enabled)
    views = []
    for bot in registry.all():
        default = False if bot.id == "getvisa" else global_on
        on = await flags.get_flag(f"stt_enabled:{bot.id}", default)
        snap = await stt_metrics.snapshot(bot.id)
        views.append({"id": bot.id, "name": bot.manager_name or bot.title or bot.id,
                      "on": on, "breaker": (snap.get("breaker") or {}).get("reason", "")})
    return views


async def _visa_queue_views() -> list[dict]:
    """Sprint 2: состояние очереди виз — кто в ротации, кто временно выключен."""
    from app.core import flags
    views = []
    for login in settings.visa_manager_roster:
        off = await flags.get_flag(f"manager_off:{login}", False)
        views.append({"login": login, "off": off})
    return views


@router.post("/flags/{key}", response_class=HTMLResponse)
async def toggle_flag(key: str, request: Request,
                      manager: dict = Depends(require_full_admin), on: str = Form("0")):
    """Полный админ включает/выключает фичу кнопкой в панели (рантайм-флаг в БД, без
    рестарта). Только full-admin (аудит-фикс HIGH): страница флагов и так видна лишь
    ему, но раньше POST руками мог дёрнуть любой залогиненный менеджер — включая
    kill-switch ботов и новые authz/autoassign-флаги. Пер-бот тумблеры
    (/bots/{id}/toggle, /stt-toggle) с 14.10 тоже только полный админ — решение Алана:
    менеджер не должен случайно оставить ночь без бота-диспетчера или включить платное
    распознавание. Проверка скоупа внутри оставлена как второй рубеж."""
    if key not in FEATURE_FLAGS:
        raise HTTPException(status_code=404, detail="unknown flag")
    from app.core import flags
    value = on in ("1", "true", "on", "True")
    await flags.set_flag(key, value)
    await get_conversation_store().add_audit(
        manager["login"], "flag", "", f"{key}={'on' if value else 'off'}")
    return templates.TemplateResponse(request, "_automation.html",
                                      {"flags": await _flag_views(),
                                       "visa_queue": await _visa_queue_views()})


@router.post("/queue/visa/{login}/toggle", response_class=HTMLResponse)
async def toggle_visa_availability(login: str, request: Request,
                                   manager: dict = Depends(require_full_admin),
                                   off: str = Form("0")):
    """Sprint 2: временно убрать/вернуть менеджера в очередь авто-распределения виз.

    Пишет рантайм-флаг ``manager_off:<login>`` (та же ось доступности, что читает
    round-robin). Только полный админ."""
    login = (login or "").strip().lower()
    if login not in [(l or "").strip().lower() for l in settings.visa_manager_roster]:
        raise HTTPException(status_code=404, detail="not in visa roster")
    from app.core import flags
    value = off in ("1", "true", "on", "True")
    await flags.set_flag(f"manager_off:{login}", value)
    await get_conversation_store().add_audit(
        manager["login"], "queue_toggle", "",
        f"manager_off:{login}={'on' if value else 'off'}")
    return templates.TemplateResponse(request, "_automation.html",
                                      {"flags": await _flag_views(),
                                       "visa_queue": await _visa_queue_views()})


@router.post("/followup/run", response_class=HTMLResponse)
async def run_followup_now(manager: dict = Depends(require_full_admin)):
    """Ручной дожим молчунов по кнопке (не зависит от авто-флага followup_enabled)."""
    from app.core import followup
    result = await followup.run_manual()
    await get_conversation_store().add_audit(
        manager["login"], "followup", "",
        f"manual sent={result['sent']} quiet={result['quiet']}")
    if result["quiet"]:
        msg = "Сейчас тихие часы (Бишкек 22–9) — дожим отложен, попробуйте днём 🌙"
    elif result["sent"] == 0:
        msg = "Сейчас некого дожимать — молчунов нет 👍"
    else:
        msg = f"Готово: отправлено {result['sent']} пингов молчунам ✅"
    return HTMLResponse(f'<span style="color:var(--muted)">{msg}</span>')


@router.post("/bots/{bot_id}/toggle", response_class=HTMLResponse)
async def toggle_bot_flag(bot_id: str, request: Request, manager: dict = Depends(require_full_admin),
                          on: str = Form("0")):
    """Менеджер включает/выключает авто-ответы конкретного бота."""
    from app.core import flags
    from app.core.bots import registry
    bot = registry.by_id(bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail="unknown bot")
    scope = _manager_bot_scope(manager)
    if scope is not None and bot_id not in scope:
        # Свой бот — можно (требование бизнеса), чужой команды — нет (ревью 14.10).
        raise HTTPException(status_code=403, detail="not your bot")
    value = on in ("1", "true", "on", "True")
    key = f"bots_enabled:{bot_id}"
    await flags.set_flag(key, value)
    await get_conversation_store().add_audit(
        manager["login"], "flag", "", f"{key}={'on' if value else 'off'}")
    return templates.TemplateResponse(request, "_bot_toggles.html",
                                      {"bot_flags": await _bot_flag_views(),
                                       "stt_flags": await _stt_flag_views()})


@router.post("/bots/{bot_id}/stt-toggle", response_class=HTMLResponse)
async def toggle_stt_flag(bot_id: str, request: Request, manager: dict = Depends(require_full_admin),
                          on: str = Form("0")):
    """Менять только распознавание: боевой WhatsApp и автоответы остаются включены."""
    from app.core import flags, stt_metrics
    from app.core.bots import registry
    if registry.by_id(bot_id) is None:
        raise HTTPException(status_code=404, detail="unknown bot")
    scope = _manager_bot_scope(manager)
    if scope is not None and bot_id not in scope:
        # Свой бот — можно (требование бизнеса), чужой команды — нет (ревью 14.10).
        raise HTTPException(status_code=403, detail="not your bot")
    value = on in ("1", "true", "on", "True")
    key = f"stt_enabled:{bot_id}"
    await flags.set_flag(key, value)
    if value:
        await stt_metrics.clear_breaker(bot_id)
    await get_conversation_store().add_audit(
        manager["login"], "flag", "", f"{key}={'on' if value else 'off'}")
    return templates.TemplateResponse(request, "_bot_toggles.html",
                                      {"bot_flags": await _bot_flag_views(),
                                       "stt_flags": await _stt_flag_views()})


@router.get("/audit", response_class=HTMLResponse)
async def audit(request: Request, manager: dict = Depends(require_full_admin)):
    """Журнал действий менеджеров (перехват/ответ/исход/перенос/логин)."""
    rows = await get_conversation_store().list_audit(200)
    return templates.TemplateResponse(request, "audit.html",
                                      {"rows": rows, "manager": manager},
                                      headers={"Cache-Control": "no-store"})


def _lines(raw: str) -> list[str]:
    return [line.strip() for line in (raw or "").splitlines() if line.strip()]


def _faq_scope(scope: str) -> str | None:
    return scope if scope in FUNNEL_LABELS else None


@router.get("/faq", response_class=HTMLResponse)
async def faq_page(request: Request, scope: str = "visa",
                   manager: dict = Depends(require_full_admin)):
    """Редактор FAQ-правил: детерминированные ответы до LLM."""
    from app.core.faq import get_faq_store
    scope = scope if scope in {"visa", "tours", "tickets", "common"} else "visa"
    store = get_faq_store()
    rows = await store.list(scope)
    edit_id = int(request.query_params.get("edit") or 0)
    edit = await store.get(edit_id) if edit_id else None
    return templates.TemplateResponse(request, "faq.html", {
        "manager": manager, "tabs": FAQ_TABS, "scope": scope, "rows": rows,
        "edit": edit, "funnels": FUNNELS,
    }, headers={"Cache-Control": "no-store"})


@router.post("/faq/save", response_class=HTMLResponse)
async def faq_save(request: Request, manager: dict = Depends(require_full_admin),
                   entry_id: int = Form(0), scope: str = Form("common"),
                   title: str = Form(""), patterns: str = Form(""),
                   negative_terms: str = Form(""), answer: str = Form(""),
                   priority: int = Form(0), enabled: str = Form("0"),
                   handoff_only: str = Form("0"),
                   allow_during_qualification: str = Form("0")):
    """Создать или обновить FAQ-правило."""
    from app.core.faq import get_faq_store
    data = {
        "id": entry_id,
        "funnel": _faq_scope(scope),
        "enabled": enabled in ("1", "true", "on", "True"),
        "priority": priority,
        "title": title,
        "patterns": _lines(patterns),
        "negative_terms": _lines(negative_terms),
        "answer": answer,
        "handoff_only": handoff_only in ("1", "true", "on", "True"),
        "allow_during_qualification": allow_during_qualification in ("1", "true", "on", "True"),
    }
    if not data["title"] or not data["patterns"] or not data["answer"]:
        raise HTTPException(status_code=400, detail="title, patterns and answer are required")
    row = await get_faq_store().upsert(data, manager["login"])
    action = "faq_update" if entry_id else "faq_create"
    await get_conversation_store().add_audit(manager["login"], action, "", f"{row.id}: {row.title}")
    return RedirectResponse(f"/admin/faq?scope={scope}", status_code=303)


@router.post("/faq/{entry_id}/toggle")
async def faq_toggle(entry_id: int, scope: str = Form("common"),
                     enabled: str = Form("0"), manager: dict = Depends(require_full_admin)):
    """Включить/выключить FAQ-правило."""
    from app.core.faq import get_faq_store
    value = enabled in ("1", "true", "on", "True")
    store = get_faq_store()
    row = await store.get(entry_id)
    await store.set_enabled(entry_id, value, manager["login"])
    await get_conversation_store().add_audit(
        manager["login"], "faq_update" if value else "faq_disable", "",
        f"{entry_id}: {(row.title if row else '')}"
    )
    return RedirectResponse(f"/admin/faq?scope={scope}", status_code=303)


@router.post("/faq/test", response_class=HTMLResponse)
async def faq_test(request: Request, manager: dict = Depends(require_admin),
                   scope: str = Form("common"), text: str = Form("")):
    """Проверить фразу через тот же матчинг, без отправки клиенту."""
    from app.core.faq import get_faq_store, match_faq
    scope = scope if scope in {"visa", "tours", "tickets", "common"} else "common"
    funnel = _faq_scope(scope)
    store = get_faq_store()
    entries = await store.candidates(funnel)
    hit = match_faq(text, funnel, entries)
    return templates.TemplateResponse(request, "faq.html", {
        "manager": manager, "tabs": FAQ_TABS, "scope": scope,
        "rows": await store.list(scope), "edit": None, "funnels": FUNNELS,
        "test_text": text, "test_hit": hit, "tested": True,
    }, headers={"Cache-Control": "no-store"})


@router.get("/board/{funnel}", response_class=HTMLResponse)
async def board(funnel: str, request: Request, manager: dict = Depends(require_admin),
                mine: int = 0, show_all: int = Query(0, alias="all")):
    """HTMX-партиал одной доски: колонки по стадиям с карточками.

    ?mine=1 — Sprint 2: показать только лиды, закреплённые за текущим менеджером.
    ?all=1 — снять обрезку колонок (`panel_board_column_cap_enabled`)."""
    panel = get_conversation_store()
    cards = _filter_conversations(await panel.list_cards(funnel), manager)
    if mine:
        login = str(manager.get("login") or "").strip().lower()
        cards = [c for c in cards
                 if (getattr(c, "assigned_to", "") or "").strip().lower() == login]
    layout = board_columns_for(
        funnel, by_direction=await _media_flag("board_columns_by_direction_enabled"))
    cap_on = await _media_flag("panel_board_column_cap_enabled")
    cap = max(1, int(settings.panel_board_column_cap or 50)) if cap_on and not show_all else 0
    stale_on = await _media_flag("board_stale_column_enabled")
    columns, metrics = _build_board(
        cards, _now(), layout, fresh_first=await _media_flag("panel_fresh_first_enabled"),
        column_cap=cap,
        stale_days=max(1, int(settings.board_stale_days or 30)) if stale_on else 0)
    return templates.TemplateResponse(request, "_board.html", {
        "funnel": funnel, "columns": columns, "metrics": metrics, "mine": mine,
        "show_all": 1 if (cap_on and show_all) else 0, "cap_on": cap_on,
    })


async def _all_models(now: datetime, manager: dict | None = None) -> list[dict]:
    """Обогащённые карточки по ВСЕМ воронкам (для инбокса, поиска, счётчиков).

    Загрузчик карточный, а не полный: инбокс опрашивается раз в 10 секунд, и полная
    история (52 812 сообщений на 20.10.2026) держала контейнер в 100% CPU. Признаки
    истории, нужные детекторам, приходят агрегатом — см. `all_conversations_for_cards`.
    """
    convs = await get_conversation_store().all_conversations_for_cards()
    return [_card_model(c, now) for c in _filter_conversations(convs, manager)]


def _waiting_sorted(models: list[dict], fresh_first: bool = False) -> list[dict]:
    """Кто ждёт ответа (последним писал клиент), дольше всех — наверх.

    `fresh_first`: брошенные дольше потолка уходят вниз, по свежести (см. `_fresh_rank`)."""
    cards = [m for m in models if m["wait_level"] != "none"]
    if fresh_first:
        cap = _fresh_cap_min()
        cards.sort(key=lambda m: _fresh_rank(m, cap))
    else:
        cards.sort(key=lambda m: m["sort_key"], reverse=True)
    return cards


async def _render_inbox_partial(request: Request, *, mode: str = "inbox", query: str = "",
                                show_all: bool = False):
    manager = current_manager(request)
    # Инбокс и поиск живут в пределах направления, когда тумблер включён: смешанный
    # список и был тем, что «невозможно читать».
    models = await _visible_models(request, manager)
    fresh_first = await _media_flag("panel_fresh_first_enabled")
    query = query.strip()
    if mode == "search" and query:
        ql = query.lower()
        # Поиск идёт по ВСЕМ моделям и не ограничивается страницей инбокса: лид,
        # написавший месяц назад, обязан находиться по номеру, иначе он ненаходим вообще.
        cards = [m for m in models
                 if ql in (m["name"] or "").lower() or ql in (m["phone"] or "").lower()
                 or ql in (m["last_text"] or "").lower()]
        if fresh_first:
            cards.sort(key=_last_key)
        else:
            cards.sort(key=lambda m: m["sort_key"], reverse=True)
    else:
        cards = _waiting_sorted(models, fresh_first=fresh_first)
        mode = "inbox"
        query = ""

    # Числа считаем по ПОЛНОМУ списку и только потом режем. Счётчик рекламы уходит в
    # `data-noise-count`, откуда его берёт подтверждение массового архива, а чистит тот
    # архив на сервере — посчитай его по странице, и диалог спросит про двенадцать,
    # а снесёт двести.
    total = len(cards)
    noise_count = sum(1 for c in cards if c["is_noise"])
    from app.core import flags as _flags           # локально, как и остальные обращения
    page_size = max(1, int(settings.admin_inbox_page_size or 1))
    limit_on = await _flags.get_flag("admin_inbox_limit_enabled",
                                     settings.admin_inbox_limit_enabled)
    truncated = bool(limit_on) and not show_all and total > page_size
    if truncated:
        cards = cards[:page_size]
    return templates.TemplateResponse(request, "_attention.html",
                                      {"overdue_on": await _media_flag("pilot_reply_queue_enabled"),
                                       "overdue_sla": settings.pilot_reply_sla_minutes,
                                       "mode": mode, "cards": cards, "query": query,
                                       "noise_count": noise_count, "total": total,
                                       "truncated": truncated, "show_all": show_all,
                                       "page_size": page_size, "fresh_first": fresh_first})


FOCUS_QUEUE_LIMIT = 8      # один в фокусе + семь в очереди: больше за раз не удержать
FOCUS_TASKS_LIMIT = 6   # «Мои дела на сегодня» на главной; остальное — в календаре
FOCUS_HISTORY_LIMIT = 10   # хвост переписки рядом с лидом: последний разговор, не весь диалог


def _as_utc_iso(dt: datetime | None) -> str:
    """ISO-строка со смещением. Naive-время (SQLite в тестах) считаем UTC: без пояса
    браузер примет его за местное, и живой таймер уедет на часовой пояс Бишкека."""
    if dt is None:
        return ""
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _focus_sorted(models: list[dict], fresh_first: bool = False) -> list[dict]:
    """Очередь «кому ответить сейчас»: дольше ждёт — выше, но мусор не возглавляет.

    Простая сортировка по времени ожидания ставит первым рекламный лид со ссылкой из
    инстаграма: он «ждёт» десять часов, потому что ему никто и не собирался отвечать.
    Менеджер открывает экран и первым делом видит «Можно узнать об этом подробнее?».
    Поэтому шум уходит в конец, а внутри каждой группы порядок прежний — по ожиданию.
    """
    waiting = [m for m in models if m["wait_level"] != "none"]
    # «Спасибо, подумаем и напишем» — это не вопрос, а прощание: такой клиент ждёт дольше
    # всех именно потому, что отвечать ему нечего. Пропускаем его вперёд только когда
    # живых вопросов не осталось. Замер на демо-данных: иначе первым в фокусе оказывался
    # именно он, а человек с вопросом про визу стоял четвёртым.
    if fresh_first:
        cap = _fresh_cap_min()
        waiting.sort(key=lambda m: (m["is_noise"], m["is_silent"], _fresh_rank(m, cap)))
    else:
        waiting.sort(key=lambda m: (m["is_noise"], m["is_silent"], -m["sort_key"]))
    return waiting


@router.get("/focus", response_class=HTMLResponse)
async def focus(request: Request, lead: str = "", manager: dict = Depends(require_admin)):
    """Экран «Фокус»: следующий клиент крупно, очередь за ним, ответ не открывая чат.

    Зачем отдельный экран. На вопрос «с кем работать сейчас» сегодня отвечают доска,
    «Покупатели сегодня» и «Горячий лист» — три места с тремя разными порядками. Здесь
    ответ один, и он тот же, что у инбокса: `_visible_models` + ожидание клиента.

    Действий своих не завозим: отправка, перехват и архив — существующие эндпоинты
    карточки. Новый путь к сообщению клиенту означал бы второй набор проверок доступа.
    """
    if not bool(getattr(request.state, "focus_on", settings.admin_focus_enabled)):
        raise HTTPException(status_code=404, detail="not found")
    models = await _visible_models(request, manager)
    ranked = _focus_sorted(models, fresh_first=await _media_flag("panel_fresh_first_enabled"))
    # `lead` — «Позже» и клик по очереди: менеджер выбирает, с кем говорить сейчас.
    # Ищем ТОЛЬКО среди видимых ему: чужой или устаревший id молча падает в начало
    # очереди, а не показывает лид за границей скоупа.
    picked = next((i for i, m in enumerate(ranked) if m["user_id"] == lead), 0) if lead else 0
    # Ротация сохраняет следующего по ранжиру: иначе «Позже» зацикливается на первых двух.
    rotated = ranked[picked:] + ranked[:picked]
    queue = rotated[:FOCUS_QUEUE_LIMIT]
    store = get_conversation_store()
    current = queue[0] if queue else None
    brief, history = {}, []
    if current is not None:
        conv = await store.get(current["user_id"])
        if conv is not None:
            # Хвост переписки: отвечая, менеджер должен видеть, о чём уже говорили. Весь
            # диалог тащить незачем — он бывает на сотни реплик, а на экран всё равно
            # помещается последний разговор.
            history = [{"sender": m.sender, "text": m.text, "at": _as_utc_iso(m.created_at)}
                       for m in conv.messages[-FOCUS_HISTORY_LIMIT:] if m.text]
            brief = {"ai_summary": conv.ai_summary or "",
                     "manager_next_step": conv.manager_next_step or "",
                     # Точка отсчёта для живого таймера на клиенте: сервер отдаёт момент,
                     # браузер сам тикает — иначе время «застывает» между обновлениями.
                     # Обязательно с часовым поясом: naive-строку браузер разберёт как
                     # местное время, и в Бишкеке таймер соврёт на шесть часов.
                     "wait_since": _as_utc_iso(conv.last_message_at)}

    # Простой режим: «мои дела на сегодня» на том же стартовом экране, чтобы менеджеру
    # не ходить в календарь за ответом на второй вопрос дня. Источник и правила доступа —
    # те же, что у календаря (`_fetch_calendar_tasks`: менеджер видит только свои задачи).
    today_tasks, today_total = [], 0
    if bool(getattr(request.state, "simple_on", settings.panel_simple_mode_enabled)):
        today = _bishkek_today()
        rows = [t for t in await _fetch_calendar_tasks(manager, today, today)
                if t.status in ("planned", "rescheduled") and t.scheduled_date <= today]
        convs = await _conv_map({t.user_id for t in rows if t.user_id}, manager)
        cards = [_task_ui(t, today, convs.get(t.user_id or "")) for t in rows]
        cards.sort(key=lambda c: (not c["overdue"], c["time"] or "99:99"))
        today_total, today_tasks = len(cards), cards[:FOCUS_TASKS_LIMIT]

    return templates.TemplateResponse(request, "focus.html",
                                      {"current": current, "brief": brief,
                                       "today_tasks": today_tasks, "today_total": today_total,
                                       "queue": queue[1:], "history": history,
                                       # Числа считаем на сервере: до первого ответа `/stats`
                                       # экран показывал «0 ваш ход» при восьми ждущих и
                                       # выглядел сломанным.
                                       "pulse": {"needs_reply": sum(1 for m in models if m["needs_reply"]),
                                                 "waiting": len(ranked),
                                                 "total": len(models)}})


@router.get("/overdue", response_class=HTMLResponse)
async def overdue_queue(request: Request, manager: dict = Depends(require_admin)):
    """Очередь пилота: клиент ждёт ответа человека дольше X рабочих минут (B2b)."""
    if not await _media_flag("pilot_reply_queue_enabled"):
        raise HTTPException(status_code=404, detail="not enabled")
    from app.core import reply_sla
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    now = _now()
    items = reply_sla.overdue(convs, now, sla_minutes=settings.pilot_reply_sla_minutes,
                              login=str(manager.get("login") or ""),
                              full_admin=_manager_bot_scope(manager) is None)
    rows = [{"user_id": i["user_id"], "name": (i["conv"].qualification.get("name") or i["conv"].phone or i["user_id"]),
             "phone": i["conv"].phone or "", "owner": i["owner"] or "ничей",
             "waited": _time_label(i["waited"]), "last_text": (i["conv"].last_text or "")[:140]} for i in items]
    return templates.TemplateResponse(request, "overdue.html", {
        "rows": rows, "sla": settings.pilot_reply_sla_minutes, "manager": manager,
    }, headers={"Cache-Control": "no-store"})


def _missing_card_rows(convs: list) -> list[dict]:
    """Диалоги без карточки Bitrix, самые свежие сверху.

    Почему это вообще список, а не ноль строк: карточка создаётся зеркалом по ходу
    разговора, и она не появляется, когда зеркало выключено, портал ответил отказом
    (ночные 403) или бот молчал из-за внешнего сбоя. Такой клиент остаётся только у нас,
    и при переносе учёта его легко потерять — поэтому номера видно и можно забрать файлом.
    """
    rows = [c for c in convs if not (getattr(c, "bitrix_lead_id", "") or "").strip()]
    rows.sort(key=lambda c: (c.last_message_at is None, c.last_message_at and -c.last_message_at.timestamp()))
    out = []
    for c in rows:
        out.append({
            "user_id": c.user_id,
            "name": (c.qualification or {}).get("name") or c.phone or c.user_id,
            "phone": c.phone or "",
            "direction": "визы" if "visa" in (c.funnel or "") or "getvisa" in (c.bot_id or "") else "туры",
            "stage": STAGE_LABELS.get(c.stage or "", c.stage or ""),
            "owner": c.assigned_to or "ничей",
            "last_at": c.last_message_at.strftime("%d.%m.%Y") if c.last_message_at else "",
            "last_text": (c.last_text or "")[:120],
            "talked": bool((c.last_text or "").strip()),
        })
    return out


@router.get("/no-card", response_class=HTMLResponse)
async def missing_cards(request: Request, manager: dict = Depends(require_admin)):
    """Клиенты, у которых нет карточки в Bitrix: читаем и показываем, в портал не пишем."""
    if not await _media_flag("panel_missing_cards_enabled"):
        raise HTTPException(status_code=404, detail="not enabled")
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    rows = _missing_card_rows(convs)
    return templates.TemplateResponse(request, "no_card.html", {
        "rows": rows, "manager": manager, "talked": sum(1 for r in rows if r["talked"]),
    }, headers={"Cache-Control": "no-store"})


@router.get("/no-card.csv")
async def missing_cards_csv(request: Request, manager: dict = Depends(require_admin)):
    """Тот же список файлом. Разделитель — точка с запятой, кодировка с BOM: иначе
    Excel в русской Windows открывает CSV одной колонкой и ломает кириллицу."""
    if not await _media_flag("panel_missing_cards_enabled"):
        raise HTTPException(status_code=404, detail="not enabled")
    convs = _filter_conversations(await get_conversation_store().all_conversations_light(), manager)
    rows = _missing_card_rows(convs)
    import csv, io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator=chr(13) + chr(10))
    w.writerow(["Номер", "Имя", "Направление", "Стадия", "Кто ведёт", "Последнее сообщение", "Последняя реплика"])
    for r in rows:
        w.writerow([r["phone"], r["name"], r["direction"], r["stage"], r["owner"], r["last_at"], r["last_text"]])
    await get_conversation_store().add_audit(manager["login"], "export", "",
                                             f"no_card_csv rows={len(rows)}")
    return Response(chr(0xFEFF) + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="clients-without-bitrix-card.csv"',
                             "Cache-Control": "no-store"})


@router.get("/inbox", response_class=HTMLResponse)
async def inbox(request: Request, all: str = "", _: dict = Depends(require_admin)):
    """Единый инбокс: ждущие ответа диалоги по всем воронкам.

    `all=1` — отдать весь список вместо страницы. Этот же параметр уходит в `hx-get`
    развёрнутого списка: без него автообновление через десять секунд свернуло бы его
    обратно, и менеджер решил бы, что панель живёт своей жизнью.
    """
    return await _render_inbox_partial(request, show_all=all in ("1", "true", "yes"))


@router.get("/search", response_class=HTMLResponse)
async def search(request: Request, q: str = "", _: dict = Depends(require_admin)):
    """Поиск по имени / номеру / последнему сообщению across все воронки.
    Пустой запрос возвращает инбокс — так очистка поля возвращает менеджера к списку."""
    q = q.strip()
    if not q:
        return await _render_inbox_partial(request)
    return await _render_inbox_partial(request, mode="search", query=q)


@router.get("/stats", response_class=JSONResponse)
async def stats(request: Request, manager: dict = Depends(require_admin)):
    """Лёгкий счётчик для звуковых уведомлений и бейджа в заголовке вкладки.

    Считает РОВНО то, что показывает инбокс: иначе бейдж и звук срабатывают на лид,
    которого в списке нет (находка независимого ревью 01.10).
    """
    models = await _visible_models(request, manager)
    return JSONResponse({
        "waiting": sum(1 for m in models if m["wait_level"] != "none"),
        "needs_reply": sum(1 for m in models if m["needs_reply"]),
        "noise": sum(1 for m in models if m["is_noise"]),
        "total": len(models),
    })


async def _kg_entry_chat_link(conv, manager) -> str | None:
    """Ссылка на въездное дело из чата (флаг `kg_entry_manager_access_enabled`)."""
    from app.admin.kg_entry import chat_case_link
    return await chat_case_link(conv, manager)


async def _render_conversation(user_id: str, request: Request, manager: dict, *,
                               notice: str = ""):
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    if not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    name = conv.qualification.get("name")
    conv.phone = conv.phone or conv.user_id   # старые карточки без phone → ключ как номер
    # Кем занят, если не нами (мягкое предупреждение — не блок).
    busy_by = conv.assigned_to if conv.assigned_to and conv.assigned_to != manager["login"] else ""
    tasks = await _load_user_tasks(conv.user_id)
    active_tasks = [t for t in tasks if t["active"]]
    # Sprint 2: полный админ видит контрол «Переназначить» (список логинов менеджеров).
    is_full_admin = _manager_bot_scope(manager) is None
    reassign_targets = _reassign_targets(conv) if is_full_admin else []
    # Ответ Гриши 2.2: менеджер может забрать клиента коллеги. Сервер это пропускал
    # (`_ownership_guard`, действие claim), а кнопки в простом режиме не было — 28.11.2026.
    from app.core.live_authz import take_colleague_enabled
    can_take_colleague = bool(busy_by) and not is_full_admin and await take_colleague_enabled()
    return templates.TemplateResponse(request, "_conversation.html", {
        "c": conv,
        "polish_on": await _media_flag("panel_polish_dec_enabled"),
        "precontract_all_directions_on": await _media_flag("precontract_all_directions_enabled"),
        "send_form_key": secrets.token_hex(16),
        "media_view_on": await _media_flag("panel_media_view_enabled"),
        "send_media_on": await _media_flag("panel_send_media_enabled"),
        "send_media_max_mb": settings.panel_send_media_max_mb,
        "crm_bot_mode": settings.crm_standalone_enabled and settings.crm_data_mode == "bot",
        "initials": _initials(name, conv.phone),
        "avatar": _avatar(conv.phone),
        "manager": manager,
        "busy_by": busy_by,
        "notice": notice,
        "is_full_admin": is_full_admin,
        "can_take_colleague": can_take_colleague,
        "reassign_targets": reassign_targets,
        "outcomes": OUTCOMES,
        "lost_reasons": LOST_REASONS,
        "lost_reason_on": await _media_flag("lost_reason_enabled"),
        "lost_reason_label": _LOST_REASON_LABELS.get(
            getattr(conv, "outcome_reason", "") or "", ""),
        # Поля визовой карточки (ответ Медины 6). Блок показываем только в визовой
        # воронке: туровому менеджеру тип визы и гражданство ни к чему, а лишние пять
        # полей в карточке — это пять полей, которые никто не заполнит.
        "visa_fields_on": (conv.funnel == "visa"
                           and await _media_flag("visa_card_fields_enabled")),
        "visa_types": VISA_TYPES,
        "visa_citizenships": VISA_CITIZENSHIPS,
        "visa_currencies": VISA_CURRENCIES,
        "quick_replies": quick_replies_for(conv.funnel),
        "kg_entry_case_url": await _kg_entry_chat_link(conv, manager),
        "funnel_label": FUNNEL_LABELS.get(conv.funnel or "", conv.funnel or "—"),
        # Неизвестный этап лучше не показывать вовсе, чем показывать сырой
        # английский ключ: «silent» в шапке менеджеру ничего не говорит.
        "stage_label": STAGE_LABELS.get(conv.stage or "", ""),
        # Время ожидания считает браузер: сервер отдаёт момент, а не число минут.
        # Иначе между обновлениями раз в 4 секунды «ждёт 1 ч» застывает и врёт.
        # Обязательно со смещением: naive-строку браузер примет за местное время,
        # и в Бишкеке (UTC+6) таймер уедет на шесть часов.
        "wait_since": _as_utc_iso(conv.last_message_at) if conv.last_sender == "client" else "",
        "tasks": tasks,
        "active_tasks": active_tasks,
        "task_kinds": TASK_KIND_LABELS,
        "task_priorities": TASK_PRIORITY_LABELS,
        "today_iso": _bishkek_today().isoformat(),
        # Заметки менеджера (флаг panel_client_card_enabled; None — блока нет).
        "client_notes": await _client_notes_context(request, conv, manager),
        # «Напомнить» в простом режиме: по умолчанию — завтра, это самый частый случай.
        "tomorrow_iso": (_bishkek_today() + timedelta(days=1)).isoformat(),
    })


async def _client_notes_context(request: Request, conv, manager: dict):
    from app.admin import clients
    try:
        return await clients.notes_context(request, conv, manager)
    except Exception:  # noqa: BLE001 — заметки не должны ронять переписку
        log.warning("client notes context failed", exc_info=True)
        return None


async def _require_visible_conversation(user_id: str, manager: dict):
    conv = await get_conversation_store().get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    return conv


@router.get("/conversation/{user_id}", response_class=HTMLResponse)
async def conversation(user_id: str, request: Request, manager: dict = Depends(require_admin)):
    """HTMX-партиал: полный контекст диалога + квалификация + действия менеджера."""
    return await _render_conversation(user_id, request, manager)


def _normalize_user_ids(user_ids: list[str], user_ids_csv: str = "") -> list[str]:
    items: list[str] = []
    for value in user_ids:
        items.extend(part.strip() for part in value.split(","))
    if user_ids_csv:
        items.extend(part.strip() for part in user_ids_csv.split(","))
    return [item for item in dict.fromkeys(items) if item]


@router.post("/conversations/archive", response_class=HTMLResponse)
async def archive_conversations(request: Request, manager: dict = Depends(require_admin),
                                user_ids: list[str] = Form(default=[]),
                                user_ids_csv: str = Form(default="")):
    """Soft-hide a batch of conversations and return the refreshed inbox partial."""
    ids = _normalize_user_ids(user_ids, user_ids_csv)
    panel = get_conversation_store()
    allowed = []
    for item in ids:
        conv = await panel.get(item)
        if conv is not None and _can_view_conversation(conv, manager):
            allowed.append(item)
    count = await panel.set_archived_many(allowed, True)
    await panel.add_audit(manager["login"], "archive_many", "",
                          f"count={count} ids={','.join(allowed)}")
    return await _render_inbox_partial(request)


@router.post("/conversations/archive-noise", response_class=HTMLResponse)
async def archive_noise_conversations(request: Request, manager: dict = Depends(require_admin)):
    """Archive all current noise conversations using the same card model as the inbox.

    Два предохранителя, оба — находки независимого аудита 21.10:

    1. Модели берём через `_visible_models`, а не `_all_models`: число в кнопке и в
       подтверждении считает именно он, с фильтром по направлению. Разойдись они — и
       диалог спросит про двенадцать, а заархивирует все, включая чужое направление.
    2. В журнал пишем САМИ идентификаторы, а не только их количество. Разархивации
       пачкой в панели нет, и по записи «count=256» выборочно вернуть нельзя ничего.
    """
    models = await _visible_models(request, manager)
    ids = [m["user_id"] for m in models if m["is_noise"]]
    panel = get_conversation_store()
    count = await panel.set_archived_many(ids, True)
    await panel.add_audit(manager["login"], "archive_noise", "",
                          f"count={count} ids={','.join(ids)}")
    return await _render_inbox_partial(request)


@router.post("/conversation/{user_id}/archive", response_class=JSONResponse)
async def archive_conversation(user_id: str, manager: dict = Depends(require_admin)):
    """Soft-hide a conversation from boards, inbox, search and counters."""
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    await panel.set_archived(user_id, True)
    await panel.add_audit(manager["login"], "archive", user_id)
    return JSONResponse({"ok": True})


@router.post("/conversation/{user_id}/unarchive", response_class=JSONResponse)
async def unarchive_conversation(user_id: str, manager: dict = Depends(require_admin)):
    """Return a conversation from archive."""
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    await panel.set_archived(user_id, False)
    await panel.add_audit(manager["login"], "unarchive", user_id)
    return JSONResponse({"ok": True})


# ------------- Sprint 2: живое владение лидом (флаг authz_enforce_enabled) -------------

def _authz_direction(conv) -> str:
    """Направление (команда) диалога для правил владения. Воронка «tickets» и пустая
    воронка сводятся к сценарию бота (билеты ведёт команда туров) — команда = бот."""
    from app.core import live_authz
    funnel = (getattr(conv, "funnel", "") or "").strip()
    if funnel in ("visa", "tours"):
        return funnel
    return live_authz.direction_for_bot(getattr(conv, "bot_id", "") or "")


async def _move_cases_to(session, *, contact_id: int, direction: str, actor) -> int:
    """Передать активные услуги клиента новому владельцу переписки. Ответ 2.2.

    Берём только НЕЗАВЕРШЁННЫЕ услуги своего направления: закрытую сделку передавать
    незачем, а событие в её истории выглядело бы как возобновление работы.

    Ошибка по одной услуге не должна ронять взятие клиента: переписка уже перешла, и
    откат оставил бы клиента без владельца вообще. Поэтому каждая услуга отдельно, а
    сбой уходит в лог — расхождение видно в карточке и чинится переназначением.
    """
    from sqlalchemy import select
    from app.domain.models import DomainError, Product, ServiceCase
    from app.domain.service_cases import reassign_case

    rows = (await session.execute(
        select(ServiceCase).join(Product, Product.id == ServiceCase.product_id)
        .where(ServiceCase.contact_id == contact_id,
               Product.direction == direction,
               ServiceCase.outcome.is_(None)))).scalars().all()
    moved = 0
    for case in rows:
        if str(case.owner_login or "").strip().lower() == actor.manager_id:
            continue
        try:
            await reassign_case(session, case.id, target_login=actor.manager_id,
                                by=actor, reason="клиент забран вместе с услугой (2.2)")
            moved += 1
        except DomainError:
            log.warning("take-over: услуга %s не перешла к %s", case.id,
                        actor.manager_id, exc_info=True)
    return moved


def takeover_allowed(actor, action: str, *, allow_takeover: bool) -> bool:
    """Можно ли ПЕРЕБИТЬ активного владельца этим действием. Чистая функция.

    Вынесена из `_ownership_guard` ради проверяемости: в тестах сторож владения
    мокают целиком, и ошибка внутри него не ловилась ничем. Ровно эта ошибка и была
    (ревью 09.11.2026): право 2.2 отдавалось на ЛЮБОЕ действие, включая отправку, и
    авто-захват ничьего лида в гонке молча отбирал клиента у того, кто успел раньше.

    Правило: администратор — как раньше; менеджер с правом 2.2 — только осознанным
    «Взять себе» (`claim`) и только там, где взятие вообще означает перехват
    (`allow_takeover`; в ленте 🟢 и ручном лиде оно означает «подобрать ничьё»).
    """
    if getattr(actor, "is_full_admin", False):
        return True
    return bool(getattr(actor, "can_take_colleague", False)
                and allow_takeover and action == "claim")


async def _ownership_guard(conv, manager: dict, action: str, *,
                           allow_takeover: bool = True) -> tuple[bool, str]:
    """Проверка (и фиксация) владения перед действием менеджера. action: send|claim|release.

    Возвращает (allowed, notice). Успешный claim / авто-захват ничьего лида пишет
    доменный Assignment под row-lock; панельный assigned_to выставляет вызывающий
    код (легаси-путь сохраняется).

    `allow_takeover=False` — вызов, где взятие означает «подобрать ничьё», а не
    «забрать у коллеги»: лента 🟢 и ручное завдение лида. Там право 2.2 не действует,
    и чужой активный владелец остаётся за собой, как было до 05.11.2026. Без этого
    параметра флаг 2.2 превращал один клик в ленте в перехват (ревью 09.11.2026):
    лента показывает диалоги с пустым панельным `assigned_to`, а доменный владелец у
    контакта может быть другой — например, по второму номеру того же клиента.
    Полного администратора параметр НЕ ограничивает: его аварийный перехват в этих
    путях был и до 05.11, и правка его не отменяет.

    Сбой проверки (14.10, перед переводом менеджеров из Bitrix в панель): отправка и
    перехват ЗАПРЕЩАЮТСЯ — письмо клиенту не отзовёшь, а чужой диалог перехватывать нельзя.
    «Вернуть боту» при сбое разрешено: это безопасное направление. Раньше было fail-open.
    """
    from app.core import live_authz
    # CRM на данных бота (B1): владение — граница безопасности, не дисциплина. Проверка
    # всегда включена и НЕ читает общий `app_flags` (предаудит B2).
    strict = settings.crm_standalone_enabled and settings.crm_data_mode == "bot"
    safe = action == "release"

    def _release_on_failure() -> tuple[bool, str]:
        # «Вернуть боту» при сбое — только владельцу, по ничьему диалогу или полному админу:
        # иначе коллега возвращает боту чужой диалог, пока БД недоступна.
        owner = (getattr(conv, "assigned_to", "") or "").strip().lower()
        login = str((manager or {}).get("login") or "").strip().lower()
        if live_authz.actor_for(manager).is_full_admin or owner in ("", login):
            return True, ""
        return False, f"Диалог ведёт {owner} — вернуть боту может владелец или администратор."
    try:
        if not strict and not await live_authz.enforcement_enabled():
            return True, ""
    except Exception:  # noqa: BLE001
        log.warning("authz guard: flag read failed — %s (action=%s)",
                    "allow release" if safe else "deny", action, exc_info=True)
        return _release_on_failure() if safe else (False, "Проверка доступа не удалась — попробуйте ещё раз.")
    user_id_for_panel = str(getattr(conv, "user_id", "") or "")
    direction = _authz_direction(conv)
    if not direction:
        if safe:
            return _release_on_failure()
        return False, "Не удалось определить воронку диалога — действие запрещено."
    try:
        from app.domain import live_assign
        from app.domain.models import DomainError
        from app.domain.permissions import can_reassign, can_send
        actor = await live_authz.actor_for_request(manager)
        async with _domain_sessionmaker()() as s:
            contact = await live_assign.contact_for_channel(
                s, channel=(getattr(conv, "channel", "") or ""),
                raw=conv.phone or conv.user_id)
            asg = await live_assign.active_assignment(s, contact.id, direction)
            owner = (getattr(asg, "manager_id", "") or "") if asg is not None else ""
            if not owner:
                # Легаси-владение из панели (до-доменные клеймы): уважаем его и лениво
                # мигрируем в домен при первом действии самого владельца.
                owner = (getattr(conv, "assigned_to", "") or "").strip().lower()
            if action == "release":
                # Вернуть боту может владелец или полный админ; назначение закрывается.
                if actor.is_full_admin or owner in ("", actor.manager_id):
                    await live_assign.end_active(s, contact.id, direction)
                    await s.commit()
                    return True, ""
                await s.commit()
                return False, (f"Диалог ведёт {owner} — вернуть боту может "
                               "владелец или администратор.")
            if action == "send" and can_send(actor, asg, direction):
                await s.commit()
                return True, ""
            # Ответ заказчика 2.2 от 05.11.2026: забрать клиента коллеги внутри своего
            # направления может и менеджер, не только администратор. До этого правило
            # «перехват запрещён» было безусловным (CLAUDE.md §7). Флаг OFF —
            # `can_take_colleague` False, и строка читается как прежде.
            may_take = actor.is_full_admin or (actor.can_take_colleague and allow_takeover)
            if owner and owner != actor.manager_id and not (
                    action == "claim" and may_take):
                await s.commit()
                if actor.is_full_admin:
                    return False, (f"Диалог ведёт {owner}. Сначала передайте лид "
                                   "(кнопка «Переназначить») — затем пишите.")
                if actor.can_take_colleague and allow_takeover:
                    return False, (f"Диалог ведёт {owner}. Заберите клиента себе "
                                   "(кнопка «Взять себе») — затем пишите.")
                if actor.can_take_colleague:
                    # Лента 🟢 и ручной лид: здесь взятие означает «подобрать ничьё»,
                    # а у клиента есть владелец — возможно, по другому его номеру.
                    # Право 2.2 у менеджера есть, подсказка обязана вести туда, где
                    # оно работает, а не говорить «только администратор» (ревью 09.11).
                    return False, (f"Клиента ведёт {owner}. Откройте его диалог и "
                                   "нажмите «Взять себе».")
                return False, (f"Диалог ведёт {owner}. Перехват запрещён — "
                               "передать лид может только администратор.")
            if action == "claim" and asg is not None and owner == actor.manager_id:
                await s.commit()                # свой лид повторно — без новой ревизии
                return True, ""
            if not can_reassign(actor, asg, actor.manager_id, direction):
                await s.commit()
                return False, "Нет доступа к этой воронке."
            # Ничей лид (или лениво мигрируемый свой, или админский перехват) → закрепляем.
            try:
                await live_assign.assign_locked(
                    s, contact.id, direction, actor.manager_id,
                    assigned_by=actor.manager_id,
                    reason=("takeover" if action == "claim" else "auto_claim_on_send"),
                    # Перехват активного владельца — только осознанным «Взять себе»,
                    # никогда побочным эффектом отправки. Ревью 09.11.2026: с
                    # `allow_emergency` на `send` гонка «A закрепил ничей лид, B в это
                    # же время пишет в него» молча отбирала клиента у A —
                    # `models.reassign_manager` с этим флагом перебивает владельца без
                    # вопросов. Было честным отказом «лид только что взял другой».
                    allow_emergency=takeover_allowed(
                        actor, action, allow_takeover=allow_takeover))
                # ТЗ TASK-04 и ответ 2.3: открытые задачи уходят новому владельцу
                # В ТОЙ ЖЕ транзакции. Раньше это делал только админский маршрут
                # «Переназначить», а взятие лида — нет. С флагом 2.2 взятие стало
                # вторым способом сменить владельца, и без этой строки у коллеги
                # остались бы звонки по клиенту, которого у него уже нет.
                if owner and owner != actor.manager_id and await _media_flag(
                        "reassign_moves_tasks_enabled"):
                    from app.domain.calendar_tasks import CalendarTaskService
                    for task_direction in dict.fromkeys(
                            (direction, getattr(conv, "funnel", "") or "")):
                        if task_direction:
                            await CalendarTaskService.reassign_open_tasks(
                                s, contact_id=contact.id, direction=task_direction,
                                new_manager_id=actor.manager_id,
                                actor=actor.manager_id)
                # Ответ заказчика 2.2 требует забирать клиента «вместе с перепиской И
                # УСЛУГОЙ». До 11.11.2026 переезжала только переписка: услуга
                # оставалась за коллегой, и забравший видел дело, но не мог двигать
                # этап — то есть ответ владельца был выполнен наполовину.
                if owner and owner != actor.manager_id and actor.can_take_colleague:
                    await _move_cases_to(s, contact_id=contact.id, direction=direction,
                                         actor=actor)
                await s.commit()
            except DomainError:
                # Гонка: другой менеджер взял лид между нашим чтением и локом. Это
                # честный отказ бизнес-правила, НЕ инфраструктурный сбой → блокируем.
                return False, ("Диалог только что взял другой менеджер — "
                               "обновите карточку.")
            # Панельное зеркало владения пишем ЗДЕСЬ, сразу после того как домен
            # подтвердил назначение, а не в вызывающем коде. Прежде `takeover` делал
            # это сам и безусловно: при одновременном взятии двумя менеджерами домен
            # отдавал лид одному, а зеркало перезаписывал тот, кто дорисовал карточку
            # вторым. Дальше `contracts._owner` видел расхождение и блокировал
            # оформление услуги словами «назначения в переписке и реестре расходятся».
            # Теперь источник один: кто выиграл у домена, тот и в панели.
            await get_conversation_store().update_meta(
                user_id_for_panel, assigned_to=actor.manager_id)
            return True, ""
    except Exception:  # noqa: BLE001 — инфраструктурный сбой, см. докстринг
        log.warning("authz guard failed — %s (action=%s)",
                    "allow release" if safe else "deny", action, exc_info=True)
        return _release_on_failure() if safe else (False, "Проверка доступа не удалась — попробуйте ещё раз.")


@router.post("/conversation/{user_id}/takeover", response_class=HTMLResponse)
async def takeover(user_id: str, request: Request, manager: dict = Depends(require_admin)):
    """Менеджер перехватывает диалог: бот замолкает, диалог закрепляется за менеджером."""
    conv = await _require_visible_conversation(user_id, manager)
    allowed, deny_notice = await _ownership_guard(conv, manager, "claim")
    if not allowed:
        resp = await _render_conversation(user_id, request, manager, notice=deny_notice)
        resp.headers["X-Action-Outcome"] = "denied"
        return resp
    await _set_intercept(user_id, True)
    # Владельца в панели сторож уже записал, если проверка владения включена. Здесь
    # пишем ещё раз тем же значением — это нужно для режима, где сторож выходит рано
    # (проверка выключена) и домена не касается вовсе. Запись идемпотентна, а при
    # гонке проигравший сюда не доходит: сторож отдаёт ему отказ, и зеркало остаётся
    # за тем, кого подтвердил домен (аудит 12.11.2026).
    await get_conversation_store().update_meta(user_id, assigned_to=manager["login"])
    await get_conversation_store().add_audit(manager["login"], "takeover", user_id)
    resp = await _render_conversation(user_id, request, manager)
    resp.headers["X-Action-Outcome"] = "claimed"
    return resp


@router.post("/conversation/{user_id}/release", response_class=HTMLResponse)
async def release(user_id: str, request: Request, manager: dict = Depends(require_admin)):
    """Вернуть диалог боту (снять перехват и закрепление)."""
    conv = await _require_visible_conversation(user_id, manager)
    allowed, deny_notice = await _ownership_guard(conv, manager, "release")
    if not allowed:
        return await _render_conversation(user_id, request, manager, notice=deny_notice)
    await _set_intercept(user_id, False)
    await get_conversation_store().release_claim(user_id)
    await get_conversation_store().add_audit(manager["login"], "release", user_id)
    return await _render_conversation(user_id, request, manager)


def _manager_session(m) -> dict:
    """Учётка менеджера из настроек в том виде, в каком она лежит в сессии."""
    return {"login": m.login, "name": m.name, "admin": bool(m.admin)}


def _reassign_targets(conv) -> list[str]:
    """Кому можно передать диалог: только тем, кто его увидит.

    Раньше список был «все логины», и визовый диалог уходил туровому менеджеру —
    у неё он не открывается (404), а в панели висит как «ведёт Айсина»: клиент ничей
    по факту. Найдено при сверке с Bitrix 30.10.
    """
    out = []
    for m in settings.manager_list():
        login = (m.login or "").strip()
        if login and _can_view_conversation(conv, _manager_session(m)):
            out.append(login)
    return out


@router.post("/conversation/{user_id}/reassign", response_class=HTMLResponse)
async def reassign(user_id: str, request: Request,
                   manager: dict = Depends(require_full_admin), target: str = Form("")):
    """Полный админ передаёт лид другому менеджеру (аварийный перехват — с историей).

    Работает и при выключенном authz-флаге: пишет доменный Assignment + зеркалит в
    панельный assigned_to, так что включение флага позже ничего не потеряет.
    """
    conv = await _require_visible_conversation(user_id, manager)
    target = (target or "").strip().lower()
    known = {(m.login or "").strip().lower() for m in settings.manager_list()}
    if not target or target not in known:
        raise HTTPException(status_code=400, detail="unknown target manager")
    if target not in {t.lower() for t in _reassign_targets(conv)}:
        resp = await _render_conversation(
            user_id, request, manager,
            notice=f"{target} не видит это направление — передайте менеджеру направления.")
        resp.headers["X-Action-Outcome"] = "denied"
        return resp
    direction = _authz_direction(conv)
    if not direction:
        return await _render_conversation(
            user_id, request, manager, notice="Не удалось определить воронку диалога.")
    try:
        from app.domain import live_assign
        async with _domain_sessionmaker()() as s:
            contact = await live_assign.contact_for_channel(
                s, channel=(getattr(conv, "channel", "") or ""),
                raw=conv.phone or conv.user_id)
            await live_assign.assign_locked(
                s, contact.id, direction, target, assigned_by=manager["login"],
                reason="admin_reassign", allow_emergency=True)
            # ТЗ TASK-04: открытые задачи по клиенту уходят новому владельцу в той же
            # транзакции, что и назначение, — без «карточка у Элизы, звонки у Медины».
            moved = 0
            if await _media_flag("reassign_moves_tasks_enabled"):
                from app.domain.calendar_tasks import CalendarTaskService
                for task_direction in dict.fromkeys((direction, getattr(conv, "funnel", "") or "")):
                    if task_direction:
                        moved += await CalendarTaskService.reassign_open_tasks(
                            s, contact_id=contact.id, direction=task_direction,
                            new_manager_id=target, actor=manager["login"])
            await s.commit()
    except Exception:  # noqa: BLE001
        log.warning("reassign failed", exc_info=True)
        return await _render_conversation(
            user_id, request, manager, notice="Не удалось переназначить — попробуйте ещё раз.")
    await get_conversation_store().update_meta(user_id, assigned_to=target)
    await get_conversation_store().add_audit(manager["login"], "reassign", user_id, target)
    tail = f" Задач перенесено: {moved}." if moved else ""
    return await _render_conversation(
        user_id, request, manager, notice=f"Лид передан менеджеру {target}.{tail}")


def _whatsapp_unconfigured(conv) -> bool:
    """WhatsApp у бота диалога не настроен: Wappi молча вернёт "" и ничего не отправит.

    Без этой проверки менеджер видел галочку «отправлено» у сообщения, которое никуда
    не ушло (замер на стенде 30.10: нет токена → `Wappi send пропущен`, в чате ✓).
    Пустой id при настроенном канале по-прежнему считается отправкой: Wappi иногда
    принимает сообщение без id, и «не доставлено» там дало бы дубль при повторе.
    """
    if (getattr(conv, "channel", "") or "") != "whatsapp":
        return False
    from app.core.bots import registry
    bot = registry.by_id(getattr(conv, "bot_id", "") or "") if getattr(conv, "bot_id", "") else None
    profile = (bot.wappi_profile_id if bot and bot.wappi_profile_id else settings.wappi_profile_id)
    return not (settings.wappi_token and profile)


@router.post("/conversation/{user_id}/send", response_class=HTMLResponse)
async def send_message(user_id: str, request: Request, manager: dict = Depends(require_admin),
                       text: str = Form(""), send_key: str = Form("")):
    """Менеджер отвечает клиенту прямо из панели. Ручная отправка авто-перехватывает диалог."""
    text = text.strip()
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    outcome = "empty"
    strict = settings.crm_standalone_enabled and settings.crm_data_mode == "bot"
    once = (not settings.crm_standalone_enabled
            and await _media_flag("panel_send_once_enabled"))
    if text and once and not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", (send_key or "").strip()):
        resp = await _render_conversation(
            user_id, request, manager, notice="Форма устарела — обновите страницу и отправьте ещё раз.")
        resp.headers["X-Action-Outcome"] = "denied"
        return resp
    idem, bot = "", None
    if text and strict:
        # CRM на данных бота (предаудит B3/M6): только WhatsApp, профиль строго бота диалога,
        # пустой id провайдера — сбой, повтор той же формы не уходит клиенту второй раз.
        refusal = ""
        from app.core.bots import registry
        bot = registry.by_id(getattr(conv, "bot_id", "") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", (send_key or "").strip()):
            refusal = "Форма устарела — обновите страницу и отправьте ещё раз."
        elif (getattr(conv, "channel", "") or "") != "whatsapp":
            refusal = "Из CRM можно ответить только в WhatsApp."
        elif bot is None or not bot.wappi_profile_id:
            refusal = "Для этого номера не настроен профиль WhatsApp — ответьте из Bitrix."
        if refusal:
            resp = await _render_conversation(user_id, request, manager, notice=refusal)
            resp.headers["X-Action-Outcome"] = "denied"
            return resp
        idem = f"crm-send:{user_id}:{send_key.strip()}"[:128]
    if text:
        allowed, deny_notice = await _ownership_guard(conv, manager, "send")
        if not allowed:
            resp = await _render_conversation(user_id, request, manager, notice=deny_notice)
            resp.headers["X-Action-Outcome"] = "denied"
            return resp
        if once:
            from app.admin import send_unknown
            # Не обрезаем user_id/ключ: длинные идентификаторы не должны коллидировать.
            # Текст входит в ключ (ревью Opus 02.12): ответ потерялся, менеджер стёр текст и
            # написал другой — ключ формы прежний, но это новое сообщение, а не повтор.
            idem = "panel-send:" + hashlib.sha256(
                (user_id + "\0" + send_key.strip() + "\0" + text).encode()).hexdigest()

            async def prepare():
                await _set_intercept(user_id, True)
                await panel.update_meta(user_id, assigned_to=manager["login"])
                await panel.add_audit(manager["login"], "send", user_id, text[:120])
                if _whatsapp_unconfigured(conv):
                    raise ValueError("WhatsApp channel is not configured")

            outcome = await send_unknown.send_panel_once(panel, conv, text, idem, prepare)
            resp = await _render_conversation(user_id, request, manager)
            resp.headers["X-Action-Outcome"] = outcome
            return resp
        if strict:
            # Атомарный захват ключа: повтор (двойной клик, потерянный ответ) не уходит клиенту
            # и не перехватывает заново диалог, который менеджер уже вернул боту.
            msg_id, created = await panel.add_message_once(
                user_id, "manager", text, idempotency_key=idem, status="pending")
            if not created:
                resp = await _render_conversation(user_id, request, manager)
                resp.headers["X-Action-Outcome"] = "duplicate"
                return resp
            await _set_intercept(user_id, True)  # отвечает человек → бот молчит
            await panel.update_meta(user_id, assigned_to=manager["login"])
        else:
            await _set_intercept(user_id, True)  # отвечает человек → бот молчит
            await panel.update_meta(user_id, assigned_to=manager["login"])
            msg_id = await panel.add_message(user_id, "manager", text, status="pending")
        try:
            if strict:
                from app.channels.wappi import WappiAdapter
                provider = await WappiAdapter(bot=bot).send(
                    conv.chat_id or conv.phone, text, require_acceptance_id=True)
                if not provider:
                    raise RuntimeError("Wappi did not confirm acceptance")
            else:
                from app.admin import send_unknown
                provider = await outbound.send_to_client(
                    conv.channel, conv.bot_id, conv.chat_id or user_id, text,
                    **await send_unknown.send_kwargs(conv.channel))
                if not provider and _whatsapp_unconfigured(conv):
                    raise RuntimeError("WhatsApp-канал бота не настроен — Wappi пропустил отправку")
            mark_own(provider)
            await panel.mark_message_status(message_id=msg_id, status="sent",
                                            set_provider_msg_id=(provider or None))
            outcome = "sent"
        except asyncio.CancelledError:
            # Обработчик отменили посреди отправки: Wappi мог принять. С флагом MSG-02 —
            # `unknown` с подтверждением повтора, а не вечное `pending` (ревью pdf, п. 3).
            # Флаг OFF — как было: исключение дальше, статус не трогаем.
            from app.admin import send_unknown

            async def _mark_unknown():
                if await send_unknown.enabled():
                    await panel.mark_message_status(message_id=msg_id, status="unknown")
            await asyncio.shield(_mark_unknown())
            raise
        except Exception as exc:  # noqa: BLE001 — не теряем сообщение в логе при сбое канала
            # «неизвестно» вместо «не доставлено», если Wappi мог принять (MSG-02, флаг OFF).
            from app.admin import send_unknown
            outcome = await send_unknown.failure_status(exc)
            await panel.mark_message_status(message_id=msg_id, status=outcome)
            log.warning("manager send %s (channel=%s)", outcome, conv.channel, exc_info=True)
        await panel.add_audit(manager["login"], "send", user_id, text[:120])
    # HTTP 200 нужен обычной карточке даже при отказе; «Фокус» сверяет именно исход действия.
    resp = await _render_conversation(user_id, request, manager)
    resp.headers["X-Action-Outcome"] = outcome
    return resp


async def _media_flag(key: str) -> bool:
    from app.core.flags import get_flag
    try:
        return bool(await get_flag(key, getattr(settings, key)))
    except Exception:  # noqa: BLE001 — нет флага/БД → функция выключена
        return False


# Файлы менеджера клиенту (B2a, 14.10). Тип определяем по сигнатуре, а не по имени/заголовку:
# менеджер не должен случайно отправить исполняемый файл под видом документа.
_ZIP = b"PK\x03\x04"
_SEND_TYPES = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    ".webp": ("image/webp", b"RIFF"),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", _ZIP),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", _ZIP),
}
FILE_MESSAGE_PREFIX = "📎 "


def _safe_filename(name: str) -> str:
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = re.sub(r"[^\w.\- ]+", "_", base, flags=re.UNICODE)[:100].strip(" .")
    return base or "file"


def _office_kind(data: bytes) -> str:
    """'docx' / 'xlsx' по содержимому архива, иначе ''. Любой zip под .docx не проходит."""
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if len(names) > 2000 or sum(i.file_size for i in z.infolist()) > 200 * 1024 * 1024:
                return ""
    except (zipfile.BadZipFile, ValueError, OSError):
        return ""
    if "[Content_Types].xml" not in names:
        return ""
    if any(n.startswith("word/") for n in names):
        return "docx"
    if any(n.startswith("xl/") for n in names):
        return "xlsx"
    return ""


def _sniff_upload(filename: str, data: bytes) -> str | None:
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
    kind = _SEND_TYPES.get(ext)
    if kind is None or not data.startswith(kind[1]):
        return None
    if ext == ".webp" and data[8:12] != b"WEBP":
        return None
    if ext in (".docx", ".xlsx") and _office_kind(data) != ext[1:]:
        return None
    return kind[0]


def _media_signature(data: bytes) -> tuple[str, str]:
    """(mime, расширение) файла клиента по сигнатуре байт — заголовкам провайдера не верим."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    if data.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    if data.startswith(b"PK\x03\x04"):
        kind = _office_kind(data)
        return ("application/octet-stream", kind) if kind else ("application/octet-stream", "zip")
    return "application/octet-stream", "bin"


@router.post("/conversation/{user_id}/send-file", response_class=HTMLResponse)
async def send_file(user_id: str, request: Request, manager: dict = Depends(require_admin),
                    upload: UploadFile = File(...), caption: str = Form("")):
    """Менеджер отправляет клиенту фото/документ. Те же проверки владельца, что у текста."""
    import httpx
    if not await _media_flag("panel_send_media_enabled"):
        raise HTTPException(status_code=404, detail="not enabled")
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")

    async def out(outcome: str, notice: str = ""):
        resp = await _render_conversation(user_id, request, manager, notice=notice)
        resp.headers["X-Action-Outcome"] = outcome
        return resp

    from app.core.bots import registry
    bot = registry.by_id(getattr(conv, "bot_id", "") or "")
    if (getattr(conv, "channel", "") or "") != "whatsapp" or bot is None or not bot.wappi_profile_id:
        return await out("denied", "Файл можно отправить только в WhatsApp с настроенным профилем.")
    limit = max(1, int(settings.panel_send_media_max_mb)) * 1024 * 1024
    data = await upload.read(limit + 1)
    if not data:
        return await out("denied", "Файл пустой.")
    if len(data) > limit:
        return await out("denied", f"Файл больше {settings.panel_send_media_max_mb} МБ.")
    filename = _safe_filename(upload.filename or "")
    mime = _sniff_upload(filename, data)
    if mime is None:
        return await out("denied", "Можно отправить PDF, JPG, PNG, WEBP, DOCX или XLSX.")
    allowed, deny_notice = await _ownership_guard(conv, manager, "send")
    if not allowed:
        return await out("denied", deny_notice)
    label = f"{FILE_MESSAGE_PREFIX}{filename}"
    # Тот же файл с той же подписью в течение ~2 минут (двойной клик, повтор после сбоя сети)
    # клиенту второй раз не уходит. Ключ — по СОДЕРЖИМОМУ, а не по имени: два разных скана
    # «image.jpg» подряд — это два документа. Захват атомарный (ревью B2a, major 1).
    import hashlib
    import time as _time
    digest = hashlib.sha256(data + b"\0" + caption.strip().encode("utf-8")).hexdigest()[:40]
    bucket = int(_time.time() // 120)
    key = f"file:{user_id}:{digest}"[:110]
    if await panel.idempotency_key_exists(f"{key}:{bucket - 1}"):
        return await out("duplicate", "Этот файл только что отправлен.")
    msg_id, created = await panel.add_message_once(user_id, "manager", label,
                                                   idempotency_key=f"{key}:{bucket}", status="pending")
    if not created:
        return await out("duplicate", "Этот файл только что отправлен.")
    await _set_intercept(user_id, True)  # отвечает человек → бот молчит
    await panel.update_meta(user_id, assigned_to=manager["login"])
    from app.channels.wappi import SendOutcomeUnknown, WappiAdapter
    provider = ""
    try:
        provider = await WappiAdapter(bot=bot).send_file(conv.chat_id or conv.phone, data, filename=filename,
                                                         mime=mime, caption=caption.strip()[:500])
        outcome = "sent" if provider else "failed"   # пусто = не настроен токен/профиль, до Wappi не дошло
    except Exception as exc:  # noqa: BLE001
        # «Неизвестно» = файл мог уйти: обрыв/таймаут после начала отправки, 5xx, ответ без id.
        # «Ошибка» = точно не ушло: отказ соединения, 4xx (ревью B2a, minor 3).
        definitely_not_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or (
            isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500)
        unknown = not definitely_not_sent and isinstance(
            exc, (httpx.TransportError, httpx.HTTPStatusError, SendOutcomeUnknown))
        outcome = "unknown" if unknown else "failed"
        log.warning("manager file send %s (%s)", outcome, type(exc).__name__)
    # Учёт исхода — ВНЕ вызова провайдера: сбой БД после реальной отправки не превращает
    # отправленный файл в «ошибку» (ревью B2a r2, minor 2).
    try:
        if outcome == "sent":
            mark_own(provider)
            await panel.mark_message_status(message_id=msg_id, status="sent", set_provider_msg_id=provider)
        else:
            await panel.mark_message_status(message_id=msg_id, status=outcome)
        if outcome == "failed":
            # Точно не ушло — ключ освобождаем, иначе менеджер 2–4 минуты не сможет приложить
            # тот же файл снова (ревью B2a r2, major 1).
            await panel.rekey_message(msg_id, f"{key}:{bucket}:failed:{msg_id}"[:128])
    except Exception:  # noqa: BLE001
        log.warning("manager file send: status bookkeeping failed (outcome=%s)", outcome, exc_info=True)
    await panel.add_audit(manager["login"], "send_file", user_id, f"{filename} {len(data)}B {outcome}")
    notice = {"unknown": "Неизвестно, дошёл ли файл — проверьте переписку в WhatsApp, прежде чем слать снова.",
              "failed": "Файл не отправлен. Проверьте переписку и приложите его ещё раз."}.get(outcome, "")
    return await out(outcome, notice)


_VIEW_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"}


@router.get("/conversation/{user_id}/media/{message_id}")
async def media_view(user_id: str, message_id: int, manager: dict = Depends(require_admin)):
    """Открыть файл клиента: берём у Wappi по id, у себя не храним (политика ПД не утверждена)."""
    if not await _media_flag("panel_media_view_enabled"):
        raise HTTPException(status_code=404, detail="not enabled")
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    target = next((m for m in conv.messages if m.id == message_id), None)
    if target is None or target.sender != "client" or not target.provider_msg_id:
        raise HTTPException(status_code=404, detail="file not found")
    from app.core.bots import registry
    bot = registry.by_id(getattr(conv, "bot_id", "") or "")
    if bot is None or not bot.wappi_profile_id:
        raise HTTPException(status_code=404, detail="file not found")
    from app.channels.wappi import WappiAdapter
    try:
        data, mime = await WappiAdapter(bot=bot).download_media(target.provider_msg_id)
    except Exception:  # noqa: BLE001
        log.warning("media download failed", exc_info=True)
        return PlainTextResponse("Файл недоступен: WhatsApp хранит файлы около 20 дней, или сервис не ответил.",
                                 status_code=502)
    if len(data) > 25 * 1024 * 1024:
        return PlainTextResponse("Файл слишком большой для просмотра в панели.", status_code=502)
    await panel.add_audit(manager["login"], "media_view", user_id, str(message_id))
    # Тип — по сигнатуре байт. Картинки показываем, остальное (в т.ч. PDF) скачиваем: PDF под
    # CSP sandbox в Chrome не открывается (ревью B2a, major 2), а снимать sandbox не будем.
    sniffed, ext = _media_signature(data)
    inline = sniffed in _VIEW_TYPES and sniffed.startswith("image/")
    disposition = "inline" if inline else f'attachment; filename="client-file.{ext}"'
    return Response(content=data, media_type=sniffed, headers={
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
    })


_resend_locks: dict[int, "asyncio.Lock"] = {}


@router.post("/conversation/{user_id}/resend/{message_id}", response_class=HTMLResponse)
async def resend(user_id: str, message_id: int, request: Request,
                 manager: dict = Depends(require_admin), confirm: str = Form(""),
                 seen: str = Form("")):
    """Повторить отправку СВОЕГО неотправленного сообщения менеджера.

    Раньше повтор брал любое сообщение диалога по id — через него клиенту можно было
    переслать его же текст или реплику бота, мимо проверки владельца (ревью 14.10).
    Сообщение со статусом «неизвестно» (флаг `panel_send_unknown_status_enabled`)
    повторяется только с `confirm=1` и отметкой `seen` того `unknown`, которое видел
    менеджер: оно могло уже дойти до клиента.
    """
    from app.admin import send_unknown
    panel = get_conversation_store()
    conv = await panel.get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    target = next((m for m in conv.messages if m.id == message_id), None)
    confirmed = confirm == "1"
    status = getattr(target, "status", "") if target is not None else ""
    stale = seen != send_unknown.seen_token(message_id)
    if (target is not None and status == "unknown" and (not confirmed or stale) and target.text
            and getattr(target, "sender", "") == "manager"
            and not target.text.startswith(FILE_MESSAGE_PREFIX) and await send_unknown.enabled()):
        resp = await _render_conversation(
            user_id, request, manager,
            notice="Клиент может получить сообщение дважды. Проверьте переписку в WhatsApp "
                   "и подтвердите повтор.")
        resp.headers["X-Action-Outcome"] = "confirm_required"
        return resp
    if (target is None or not target.text or getattr(target, "sender", "") != "manager"
            or not await send_unknown.retryable(status, confirmed=confirmed)
            or target.text.startswith(FILE_MESSAGE_PREFIX)):
        resp = await _render_conversation(user_id, request, manager,
                                          notice="Повторить можно только неотправленное сообщение менеджера.")
        resp.headers["X-Action-Outcome"] = "denied"
        return resp
    allowed, deny_notice = await _ownership_guard(conv, manager, "send")
    if not allowed:
        resp = await _render_conversation(user_id, request, manager, notice=deny_notice)
        resp.headers["X-Action-Outcome"] = "denied"
        return resp
    await _set_intercept(user_id, True)  # отвечает человек → бот молчит
    await panel.update_meta(user_id, assigned_to=manager["login"])
    # Блокировки не удаляем: освобождённая, но уже ожидаемая блокировка выглядит свободной,
    # и её удаление пускает второй запрос с новой блокировкой — дубль клиенту (аудит 14.10).
    # Словарь int→Lock копеечный и обнуляется при каждом деплое.
    lock = _resend_locks.setdefault(message_id, asyncio.Lock())
    async with lock:
        # Два клика или два менеджера: второй увидит уже не `failed` и ничего не отправит.
        fresh = await panel.get(user_id)
        current = next((m for m in (fresh.messages if fresh else []) if m.id == message_id), None)
        if (current is not None and getattr(current, "status", "") == "unknown"
                and seen != send_unknown.seen_token(message_id) and await send_unknown.enabled()):
            # Пока ждали блокировку, другой повтор этого сообщения завершился и снова дал
            # `unknown`: подтверждение относилось к прежнему исходу (ревью pdf, P1c).
            resp = await _render_conversation(
                user_id, request, manager,
                notice="Это сообщение только что отправляли ещё раз, и ответа снова нет. "
                       "Проверьте переписку в WhatsApp и подтвердите повтор заново.")
            resp.headers["X-Action-Outcome"] = "confirm_required"
            return resp
        if current is None or not await send_unknown.retryable(
                getattr(current, "status", ""), confirmed=confirmed):
            resp = await _render_conversation(user_id, request, manager)
            resp.headers["X-Action-Outcome"] = "duplicate"
            return resp
        await panel.mark_message_status(message_id=message_id, status="pending")
        try:
            provider = await outbound.send_to_client(
                conv.channel, conv.bot_id, conv.chat_id or user_id, target.text,
                **await send_unknown.send_kwargs(conv.channel))
            if not provider and _whatsapp_unconfigured(conv):
                raise RuntimeError("WhatsApp-канал бота не настроен — Wappi пропустил отправку")
            mark_own(provider)
            await panel.mark_message_status(message_id=message_id, status="sent",
                                            set_provider_msg_id=(provider or None))
            outcome = "sent"
        except asyncio.CancelledError as exc:
            # Запрос оборвали посреди отправки: исход неизвестен. Ставим `failed`, чтобы
            # менеджер видел сообщение и решал сам, а не «вечный pending».
            # С флагом MSG-02 — честное `unknown`.
            await panel.mark_message_status(message_id=message_id,
                                            status=await send_unknown.failure_status(exc))
            raise
        except Exception as exc:  # noqa: BLE001
            outcome = await send_unknown.failure_status(exc)
            await panel.mark_message_status(message_id=message_id, status=outcome)
            log.warning("resend %s (channel=%s)", outcome, conv.channel, exc_info=True)
        finally:
            send_unknown.attempt_finished(message_id)
    if status == "unknown":
        await panel.add_audit(manager["login"], "resend_confirmed", user_id, str(message_id))
    await panel.add_audit(manager["login"], "resend", user_id)
    resp = await _render_conversation(user_id, request, manager)
    resp.headers["X-Action-Outcome"] = outcome
    return resp


@router.post("/conversation/{user_id}/suggest", response_class=PlainTextResponse)
async def suggest_reply(user_id: str, request: Request, manager: dict = Depends(require_admin)):
    """Сгенерировать черновик ответа клиенту (Claude) из контекста — менеджер правит и шлёт."""
    conv = await get_conversation_store().get(user_id)
    if conv is None or not _can_view_conversation(conv, manager):
        raise HTTPException(status_code=404, detail="conversation not found")
    if not llm_enabled():
        return "ИИ недоступен (нет ключа OpenRouter) — ответьте вручную."
    # История диалога → формат чата (client=user, bot/manager=assistant).
    history = [{"role": "user" if m.sender == "client" else "assistant", "content": m.text}
               for m in conv.messages if m.text]
    if not history or history[-1]["role"] != "user":
        history.append({"role": "user", "content": "(Предложи уместный следующий шаг.)"})
    persona = "Frunze Travel (Медина, визовый эксперт)" if conv.funnel == "visa" else "Frunze Travel (Адеми)"
    system = (
        f"Ты — менеджер {persona}. Предложи ОДИН следующий ответ клиенту по контексту "
        f"переписки: тепло, кратко, по-русски, в стиле бренда, без выдуманных цен. "
        f"Контекст для тебя: {conv.ai_summary or '—'}. Следующий шаг: {conv.manager_next_step or '—'}. "
        f"Верни ТОЛЬКО текст ответа клиенту, без пояснений."
    )
    try:
        resp = await chat(
            system,
            history,
            model=settings.llm_model_cheap,
            bot_id=conv.bot_id,
            user_id=conv.user_id,
            tools=[],
            cacheable_system=False,
        )
        text = " ".join(b.get("text", "") for b in resp.get("content", [])
                        if b.get("type") == "text").strip()
        return text or "Не удалось сгенерировать черновик — попробуйте ещё раз."
    except Exception:  # noqa: BLE001
        log.warning("suggest failed", exc_info=True)
        return "Не удалось сгенерировать черновик — попробуйте ещё раз."


@router.post("/conversation/{user_id}/stage", response_class=PlainTextResponse)
async def set_stage(user_id: str, manager: dict = Depends(require_admin),
                    stage: str = Form(...)):
    """Ручной перенос карточки в другую колонку канбана (drag-and-drop менеджером)."""
    target = COLUMN_TO_STAGE.get(stage)
    if target is None:
        raise HTTPException(status_code=400, detail="unknown column")
    conv = await _require_visible_conversation(user_id, manager)
    if await _media_flag("board_stale_column_enabled"):
        # Из колонки «давние» карточка мышью не уезжает (в JS она заперта). Сервер
        # повторяет запрет: иначе стадия менялась бы, а карточка оставалась в давних —
        # «не сработало», и повтор менял стадию ещё раз (ревью 30.11).
        card = _card_model(conv, _now())
        stale_min = max(1, int(settings.board_stale_days or 30)) * 1440
        if (not card["needs_reply"] and card["last_min"] is not None
                and card["last_min"] >= stale_min):
            raise HTTPException(status_code=409, detail="stale card: stage is not changed by drag")
    await get_conversation_store().update_meta(user_id, stage=target)
    await get_conversation_store().add_audit(manager["login"], "stage", user_id, target)
    return PlainTextResponse("ok")


@router.post("/conversation/{user_id}/outcome", response_class=HTMLResponse)
async def set_outcome(user_id: str, request: Request, manager: dict = Depends(require_admin),
                      outcome: str = Form(...), reason: str = Form("")):
    """Менеджер отмечает исход диалога (оплатил / дошёл / слился).

    `reason` — причина закрытия из справочника Медины, и она имеет смысл ТОЛЬКО у
    отказа: у выигранной сделки причины отказа быть не может. При смене исхода с
    «слился» на любой другой прежняя причина стирается, иначе в карточке осталась бы
    «обратился в другую компанию» у оплатившего клиента.
    """
    await _require_visible_conversation(user_id, manager)
    valid = {key for key, _ in OUTCOMES}
    if outcome not in valid:
        return await _render_conversation(user_id, request, manager)
    reason = reason.strip() if outcome == "lost" else ""
    if reason and reason not in _LOST_REASON_LABELS:
        reason = ""                      # чужой код не пишем: справочник закрытый
    if outcome == "lost" and not reason:
        # Повторный клик «Слился» приходит без причины. Затирать уже выбранную —
        # значит наказывать менеджера за лишнее нажатие: он выбрал «Высокая
        # стоимость», случайно нажал «Слился» ещё раз и потерял её (ревью 12.11).
        # None означает «не трогать поле», пустая строка — «очистить».
        await get_conversation_store().update_meta(user_id, outcome=outcome)
    else:
        await get_conversation_store().update_meta(user_id, outcome=outcome,
                                                   outcome_reason=reason)
    note = f"{outcome}:{reason}" if reason else outcome
    await get_conversation_store().add_audit(manager["login"], "outcome", user_id, note)
    return await _render_conversation(user_id, request, manager)


def _visa_cost(raw: str) -> tuple[float | None, bool, str]:
    """Разобрать сумму из формы: (значение, стирать ли, текст ошибки).

    Пустое поле означает «стереть»: менеджер мог записать сумму по ошибке, и у него
    должен быть способ её убрать. Поэтому `clear` отдельным признаком — у числа `None`
    неотличимо от «не трогать».

    Запятая как разделитель — норма при вводе с телефона, поэтому принимаем. Отрицательную
    и нечисловую сумму отклоняем с ошибкой, а не тихо: «стоимость услуги −100» в отчёте
    по странам хуже, чем пустое поле.

    `nan` и `inf` отсекаются отдельной проверкой, а не порогами: `float("nan")` разбирается
    без ошибки, а `nan < 0` и `nan > 1_000_000` оба False — то есть пороги его пропускают,
    и в `DOUBLE PRECISION` уезжает NaN. Дальше любая SUM или AVG в её отчёте «клиенты по
    странам» становится NaN целиком (ревью 12.11.2026). Подчёркивания тоже отсекаем:
    `float("1_0")` это 10.0, а менеджер имел в виду другое.
    """
    raw = (raw or "").strip().replace(",", ".").replace(" ", "")
    if not raw:
        return None, True, ""
    bad_number = "Стоимость: введите число или оставьте поле пустым."
    if "_" in raw:
        return None, False, bad_number
    try:
        value = float(raw)
    except ValueError:
        return None, False, bad_number
    if not math.isfinite(value):
        return None, False, bad_number
    if value < 0:
        return None, False, "Стоимость не может быть отрицательной."
    if value > 1_000_000:
        return None, False, "Стоимость выглядит ошибочной — проверьте порядок цифр."
    return round(value, 2), False, ""


@router.post("/conversation/{user_id}/visa-fields", response_class=HTMLResponse)
async def set_visa_fields(user_id: str, request: Request,
                          manager: dict = Depends(require_admin),
                          citizenship: str = Form(""), country: str = Form(""),
                          visa_type: str = Form(""), travel_dates: str = Form(""),
                          cost: str = Form(""), cost_currency: str = Form("")):
    """Менеджер заполняет отдельные поля визовой карточки (ответ Медины 6).

    Справочники закрытые: чужой код гражданства или типа визы не пишем, иначе отчёт
    «клиенты по странам» (её вопрос 21) рассыпается на опечатки. Страна назначения и
    даты — свободный текст: стран много, а даты клиент называет как умеет («в конце
    августа»), и подсовывать ему календарь здесь не наше дело.

    Пустые значения ОЧИЩАЮТ поля, а не игнорируются: это форма целиком, а не отдельная
    кнопка на поле, и менеджер должен уметь стереть ошибку. Отличие от «Слился», где
    пустая причина означает «не трогать»: там приходит повторный клик кнопки, тут —
    осознанное сохранение формы.
    """
    conv = await _require_visible_conversation(user_id, manager)
    # Флаг и воронка проверяются ЗДЕСЬ, а не только в шаблоне. Без этого «флаг OFF —
    # поведение не меняется» было неправдой: блок в карточке не рисовался, а POST всё
    # равно писал колонки и запись в журнал, в том числе по туровому диалогу (ревью
    # 12.11.2026). Правило `CLAUDE.md` §2.3 — про выключенную функцию, а не про
    # спрятанную кнопку.
    if not await _media_flag("visa_card_fields_enabled") or conv.funnel != "visa":
        raise HTTPException(status_code=404, detail="visa fields are off")

    # Проверка владения — такая же, как у формы договора (`contracts._conversation`), и
    # НАМЕРЕННО не через `_ownership_guard`: тот знает три действия (release/send/claim),
    # а с любым другим на ничьём лиде доходит до `assign_locked` — то есть сохранение
    # полей молча закрепляло бы клиента за тем, кто просто заполнил карточку. Правка
    # данных карточки владельца не меняет.
    from app.core import live_authz
    from app.domain.service_authz import can_open_case
    actor = live_authz.actor_for(manager)
    # Право на направление — как у договора. Менеджер с доступом к боту, но без визового
    # направления, иначе мог бы править поля ничьего лида (ревью 12.11.2026).
    if not can_open_case(actor, direction="visa"):
        raise HTTPException(status_code=404, detail="no access to visa direction")
    owner = (getattr(conv, "assigned_to", "") or "").strip().lower()
    if not actor.is_full_admin and owner and owner != actor.manager_id:
        resp = await _render_conversation(
            user_id, request, manager,
            notice=f"Диалог ведёт {owner} — поля карточки заполняет владелец.")
        resp.headers["X-Action-Outcome"] = "denied"
        return resp

    # Неизвестный код справочника — ОТКАЗ, а не тихое пустое значение: пустое здесь
    # означает «очистить», то есть опечатка в коде (устаревшая вкладка после смены
    # справочника) стирала бы уже сохранённое, и менеджеру при этом писали «сохранено».
    citizenship = citizenship.strip()
    visa_type = visa_type.strip()
    cost_currency = cost_currency.strip().upper()
    for value, catalogue, what in ((citizenship, _VISA_CITIZENSHIP_LABELS, "Гражданство"),
                                   (visa_type, _VISA_TYPE_LABELS, "Тип визы"),
                                   (cost_currency, set(VISA_CURRENCIES), "Валюта")):
        if value and value not in catalogue:
            resp = await _render_conversation(
                user_id, request, manager,
                notice=f"{what}: такого значения нет в справочнике. Обновите страницу.")
            resp.headers["X-Action-Outcome"] = "denied"
            return resp

    amount, clear_cost, error = _visa_cost(cost)
    if error:
        # Сумму не приняли — не пишем НИЧЕГО. Иначе менеджер видит «сохранено», а
        # сохранились только четыре поля из пяти, и он об этом не узнает.
        resp = await _render_conversation(user_id, request, manager, notice=error)
        resp.headers["X-Action-Outcome"] = "denied"
        return resp

    await get_conversation_store().set_visa_fields(
        user_id, citizenship=citizenship, country=country.strip()[:64],
        visa_type=visa_type, travel_dates=travel_dates.strip()[:64],
        cost=amount, clear_cost=clear_cost,
        cost_currency=cost_currency if (amount is not None or clear_cost) else "")
    filled = [name for name, value in (("гражданство", citizenship),
                                       ("страна", country.strip()),
                                       ("тип", visa_type),
                                       ("даты", travel_dates.strip()),
                                       ("стоимость", "" if amount is None else str(amount)))
              if value]
    await get_conversation_store().add_audit(
        manager["login"], "visa_fields", user_id, ",".join(filled) or "очищено")
    return await _render_conversation(user_id, request, manager,
                                      notice="Поля карточки сохранены.")


# ==================== Sprint 1: calendar tasks ====================
# Manager calendar (day/week) + a Tasks block inside the client card. Tasks are a
# DOMAIN entity (see app/domain/calendar_tasks.py) linked to a Contact resolved from
# the conversation phone at CREATE time (explicit action). Reads by user_id (no Contact
# creation on render). All domain access is fail-safe: if the domain DB is absent
# (dev/memory or migration not applied), the panel shows an empty calendar, never 500s.

TASK_KIND_LABELS = [("call", "📞 Звонок"), ("meeting", "🤝 Встреча"),
                    ("office_visit", "🏢 Визит в офис"), ("followup", "🔁 Повторное касание"),
                    # Заводятся операциями по билетам и турам (E2-01, E2-02).
                    # Без подписи в календаре отображался сырой код вида.
                    ("checkin", "🛂 Регистрация на рейс"), ("departure", "✈️ Вылет"),
                    ("review_request", "⭐ Попросить отзыв"), ("complaint", "🔴 Жалоба"),
                    ("other", "📋 Другое")]
TASK_PRIORITY_LABELS = [("low", "Низкий"), ("normal", "Обычный"), ("high", "Высокий")]
_KIND_LABEL_MAP = dict(TASK_KIND_LABELS)
_WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
_WEEKDAYS_FULL_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница",
                     "Суббота", "Воскресенье"]
_MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _domain_sessionmaker():
    """Async sessionmaker for the domain DB. Isolated for test injection/monkeypatch."""
    from app.integrations.crm.db import get_sessionmaker
    return get_sessionmaker()


def _bishkek_today() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=6)).date()


def _fmt_phone(digits: str) -> str:
    """996555123456 → +996 555 12 34 56. Foreign/short numbers → '+<digits>' as-is."""
    d = "".join(ch for ch in (digits or "") if ch.isdigit())
    if len(d) == 12 and d.startswith("996"):
        return f"+{d[:3]} {d[3:6]} {d[6:8]} {d[8:10]} {d[10:]}"
    return f"+{d}" if d else ""


def _phone_human(value) -> str:
    """Фильтр шаблонов простого режима: номер читаемо, данные не трогаем.

    Только для строки из одних цифр (номер диалога); всё остальное — как есть, чтобы
    не превратить имя или служебный ключ в «+».
    """
    raw = str(value or "").strip()
    return _fmt_phone(raw) if raw.isdigit() and len(raw) >= 9 else raw


templates.env.filters["phone_h"] = _phone_human


def _as_utc(when: datetime | None) -> datetime:
    """Store rows may carry naive UTC timestamps — normalize before any comparison."""
    if when is None:
        return _EPOCH
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _ago_short(when: datetime | None) -> str:
    """'ждёт 3 ч' / 'ждёт 2 дн' — how long the client has been waiting. '' if unknown."""
    if when is None:
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    mins = int((datetime.now(timezone.utc) - when).total_seconds() // 60)
    if mins < 0:
        return ""
    if mins < 60:
        return f"{mins} мин"
    if mins < 60 * 36:
        return f"{mins // 60} ч"
    return f"{mins // 1440} дн"


def _task_ui(t, today: date, conv=None) -> dict:
    """One task as the calendar/card renders it. ``conv`` (optional live conversation)
    supplies the human bits a manager needs before dialling: name, waiting time, context."""
    at = t.scheduled_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    phone = (t.user_id or "").split(":")[-1]
    digits = "".join(ch for ch in phone if ch.isdigit())
    active = t.status in ("planned", "rescheduled")
    name, context, waiting, last_text = "", (t.ai_summary or ""), "", ""
    if conv is not None:
        name = (getattr(conv, "qualification", None) or {}).get("name") or ""
        digits = digits or "".join(ch for ch in (conv.phone or "") if ch.isdigit())
        context = context or (conv.ai_summary or "")
        last_text = (conv.last_text or "").strip().replace("\n", " ")[:120]
        if (conv.last_sender or "") == "client":
            waiting = _ago_short(conv.last_message_at)
    return {
        "id": t.id, "kind": t.kind, "kind_label": _KIND_LABEL_MAP.get(t.kind, t.kind),
        "priority": t.priority, "status": t.status,
        "time": (at + timedelta(hours=6)).strftime("%H:%M") if at else "",
        "has_time": at is not None, "date": t.scheduled_date,
        "date_iso": t.scheduled_date.isoformat(),
        "date_label": t.scheduled_date.strftime("%d.%m"),
        "user_id": t.user_id or "", "client": (phone[-4:] if phone else "—"),
        "name": name, "title": name or _fmt_phone(digits) or "Без номера",
        "digits": digits, "phone_display": _fmt_phone(digits),
        "tel": f"tel:+{digits}" if digits else "", "wa": f"https://wa.me/{digits}" if digits else "",
        "waiting": waiting, "last_text": last_text,
        "comment": t.comment or "", "context": context,
        "direction": t.direction, "manager_id": t.manager_id, "active": active,
        "done": t.status == "completed", "cancelled": t.status == "cancelled",
        "overdue": active and t.scheduled_date < today,
    }


async def _load_user_tasks(user_id: str) -> list[dict]:
    """Tasks for the client card, keyed by live user_id. Read-only, fail-safe."""
    today = _bishkek_today()
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        async with _domain_sessionmaker()() as s:
            rows = await CalendarTaskService.list_for_user(s, user_id)
        return [_task_ui(t, today) for t in rows]
    except Exception:  # noqa: BLE001 — domain DB may be absent; card must still render
        log.debug("calendar: load user tasks failed", exc_info=True)
        return []


def _parse_task_when(scheduled_date: str, scheduled_time: str) -> tuple[date, datetime | None]:
    """Bishkek wall-clock inputs → (Bishkek date, exact UTC instant | None)."""
    d = date.fromisoformat(scheduled_date.strip())
    at = None
    t = (scheduled_time or "").strip()
    if t:
        hh, mm = t.split(":")[:2]
        naive = datetime(d.year, d.month, d.day, int(hh), int(mm))   # Bishkek wall time
        at = (naive - timedelta(hours=6)).replace(tzinfo=timezone.utc)  # → UTC (Bishkek = UTC+6)
    return d, at


def _manager_can_touch_task(manager: dict, task) -> bool:
    if settings.crm_standalone_enabled:
        from app.core.live_authz import actor_for
        actor = actor_for(manager)
        return actor.is_full_admin or (task.manager_id == actor.manager_id and
                                       task.direction in actor.allowed_directions)
    if _manager_bot_scope(manager) is None:          # full-admin
        return True
    return (task.manager_id or "") == str(manager.get("login") or "").strip().lower()


# Команда, которая ведёт направление: билеты ведут туры (как в `_authz_direction`).
_TASK_TEAM = {"visa": "visa", "tours": "tours", "tickets": "tours"}


def _task_direction_for(conv, manager: dict, requested: str) -> str:
    """Направление задачи по диалогу; значение формы — только уточнение внутри команды.

    Пусто → воронка диалога. Не из списка направлений → 422 (раньше молча терялось:
    ответ 200, задачи нет). Чужая команда для этого клиента или для этого менеджера →
    403 — в том числе у полного админа: направление клиента определяет его диалог.
    """
    from app.core.live_authz import actor_for
    from app.domain.models import DIRECTIONS
    funnel = (getattr(conv, "funnel", "") or "").strip()
    team = _TASK_TEAM.get(funnel) or _authz_direction(conv)
    server = funnel if funnel in DIRECTIONS else (team if team in DIRECTIONS else "")
    if not server:
        raise HTTPException(status_code=409, detail="Не удалось определить направление клиента")
    if requested == "":
        return server
    if requested not in DIRECTIONS:
        raise HTTPException(status_code=422, detail="unknown direction")
    actor = actor_for(manager)
    if _TASK_TEAM.get(requested) != team or not (
            actor.is_full_admin or team in actor.allowed_directions):
        raise HTTPException(status_code=403, detail="direction outside your scope")
    return requested


@router.post("/conversation/{user_id}/task/create", response_class=HTMLResponse)
async def task_create(user_id: str, request: Request, manager: dict = Depends(require_admin),
                      kind: str = Form("call"), scheduled_date: str = Form(""),
                      scheduled_time: str = Form(""), priority: str = Form("normal"),
                      comment: str = Form(""), direction: str = Form("")):
    """Create a task for this client. Resolves/creates a domain Contact by phone (explicit
    action — does NOT enable shadow or touch Bitrix)."""
    conv = await _require_visible_conversation(user_id, manager)
    # Направление задачи задаёт сервер (CRITICAL, 30.10): раньше значение формы шло в
    # задачу как есть, и визовый клиент получал «туровую» задачу.
    direction = _task_direction_for(conv, manager, direction)
    phone_identity = conv.phone or conv.user_id
    if settings.crm_standalone_enabled:
        from app.admin.contracts import _identity
        from app.core.live_authz import actor_for
        actor = actor_for(manager)
        if direction != conv.funnel or (not actor.is_full_admin and direction not in actor.allowed_directions):
            raise HTTPException(403)
        identity_type, canonical = _identity(conv)
        if identity_type != 'phone':
            raise HTTPException(422)
        phone_identity = '+' + canonical
    try:
        d, at = _parse_task_when(scheduled_date, scheduled_time)
    except Exception:
        raise HTTPException(status_code=400, detail="bad date/time")
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        from app.domain.services import ContactService
        async with _domain_sessionmaker()() as s:
            contact = await ContactService.find_or_create_by_identity(
                s, "phone", phone_identity)
            await CalendarTaskService.create(
                s, manager_id=manager["login"], direction=direction, kind=kind,
                scheduled_date=d, scheduled_at=at, contact_id=contact.id, user_id=user_id,
                priority=priority, comment=comment, created_by=manager["login"])
            await s.commit()
        await get_conversation_store().add_audit(
            manager["login"], "task_create", user_id, f"{kind} {d.isoformat()}")
    except Exception:  # noqa: BLE001 — never break the card on a domain error
        if settings.crm_standalone_enabled:
            raise HTTPException(503, 'Задача не подтверждена. Проверьте календарь перед повтором.')
        log.warning("calendar: task create failed", exc_info=True)
    return await _render_conversation(user_id, request, manager)


async def _calendar_task_for_action(session, task_id: int):
    """Refresh under the same row lock used by deadline hooks before authorizing."""
    from sqlalchemy import select
    from app.domain.calendar_tasks import CalendarTaskService
    from app.domain.models import EntryDeadlineTask, EntryWorkReviewEvent
    task = await CalendarTaskService.get(session, task_id)
    if task is None:
        return None
    await session.refresh(task, with_for_update=True)
    if task.claimed_at or task.claimed_by:
        deadline_bound=await session.scalar(select(EntryDeadlineTask.id).where(EntryDeadlineTask.task_id==task.id).limit(1))
        review_bound=await session.scalar(select(EntryWorkReviewEvent.id).where(EntryWorkReviewEvent.task_id==task.id).limit(1))
        if deadline_bound or review_bound:return None
    return task


async def _apply_task_action(user_id: str, task_id: int, manager: dict, action: str, *,
                             new_date: date | None = None, new_at: datetime | None = None) -> None:
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        async with _domain_sessionmaker()() as s:
            task = await _calendar_task_for_action(s, task_id)
            if (task is None or (task.user_id or "") != user_id
                    or not _manager_can_touch_task(manager, task)):
                return
            if action == "complete":
                await CalendarTaskService.complete(s, task, actor=manager["login"])
            elif action == "cancel":
                await CalendarTaskService.cancel(s, task, actor=manager["login"])
            elif action == "reschedule" and new_date is not None:
                await CalendarTaskService.reschedule(
                    s, task, new_date=new_date, new_at=new_at, actor=manager["login"])
            await s.commit()
        await get_conversation_store().add_audit(
            manager["login"], f"task_{action}", user_id, str(task_id))
    except Exception:  # noqa: BLE001
        log.warning("calendar: task %s failed", action, exc_info=True)
        if settings.crm_standalone_enabled:
            raise HTTPException(503, 'Изменение задачи не подтверждено. Проверьте её состояние перед повтором.')


@router.post("/conversation/{user_id}/task/{task_id}/complete", response_class=HTMLResponse)
async def task_complete(user_id: str, task_id: int, request: Request,
                        manager: dict = Depends(require_admin)):
    await _require_visible_conversation(user_id, manager)
    await _apply_task_action(user_id, task_id, manager, "complete")
    return await _render_conversation(user_id, request, manager)


@router.post("/conversation/{user_id}/task/{task_id}/cancel", response_class=HTMLResponse)
async def task_cancel(user_id: str, task_id: int, request: Request,
                      manager: dict = Depends(require_admin)):
    await _require_visible_conversation(user_id, manager)
    await _apply_task_action(user_id, task_id, manager, "cancel")
    return await _render_conversation(user_id, request, manager)


@router.post("/conversation/{user_id}/task/{task_id}/reschedule", response_class=HTMLResponse)
async def task_reschedule(user_id: str, task_id: int, request: Request,
                          manager: dict = Depends(require_admin),
                          scheduled_date: str = Form(""), scheduled_time: str = Form("")):
    await _require_visible_conversation(user_id, manager)
    try:
        d, at = _parse_task_when(scheduled_date, scheduled_time)
    except Exception:
        raise HTTPException(status_code=400, detail="bad date/time")
    await _apply_task_action(user_id, task_id, manager, "reschedule", new_date=d, new_at=at)
    return await _render_conversation(user_id, request, manager)


async def _fetch_calendar_tasks(manager: dict, date_from: date, date_to: date, *,
                                include_terminal: bool = False,
                                load_state: dict | None = None) -> list:
    """Tasks in the range for the calendar. Full-admin → all; else own only.
    Active tasks use a wider lower bound so overdue ones surface; done/cancelled ones are
    never back-filled — only the visible range (that's the 'сделано' counter).
    Optional load_state lets the calendar distinguish a failed read from an empty day;
    callers outside the calendar retain the existing empty-list fallback.
    """
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        scoped = _manager_bot_scope(manager) is not None
        login = str(manager.get("login") or "").strip().lower()
        async with _domain_sessionmaker()() as s:
            async def _q(low: date, terminal: bool) -> list:
                if scoped:
                    return await CalendarTaskService.list_for_manager(
                        s, login, date_from=low, date_to=date_to, include_terminal=terminal)
                return await CalendarTaskService.list_all(
                    s, date_from=low, date_to=date_to, include_terminal=terminal)

            rows = await _q(date_from - timedelta(days=60), False)
            if include_terminal:
                seen = {t.id for t in rows}
                rows = rows + [t for t in await _q(date_from, True) if t.id not in seen]
            if settings.crm_standalone_enabled:
                rows = [t for t in rows if _manager_can_touch_task(manager, t)]
            return rows
    except Exception:  # noqa: BLE001
        log.debug("calendar: fetch failed", exc_info=True)
        if load_state is not None:
            load_state["tasks_load_error"] = True
        return []


async def _conv_map(user_ids: set[str], manager: dict | None = None) -> dict:
    """user_id → live conversation, for the human bits on a task card (name, waiting, context).

    Скоуп применяется ЗДЕСЬ, а не только при выборке задач. Задачи фильтруются по
    владельцу (`manager_id`), и этого достаточно, пока владелец задачи и доступ к
    диалогу совпадают. Стоит им разойтись — и карточка показывает имя, телефон и
    последнюю реплику клиента из чужого направления, а ссылка «Переписка →» отдаёт 404.
    Ровно это и случилось 21.10, когда Гришу перевели из админов в визовый скоуп: в его
    календаре остались 25 задач турового клиента (находка независимого аудита).

    One light store read for the whole page. Fail-safe: empty map degrades to phone-only cards.
    """
    if not user_ids:
        return {}
    try:
        convs = await get_conversation_store().all_conversations_light()
        return {c.user_id: c for c in convs
                if c.user_id in user_ids and _can_view_conversation(c, manager)}
    except Exception:  # noqa: BLE001
        log.debug("calendar: conversation map failed", exc_info=True)
        return {}


@router.get("/calendar", response_class=HTMLResponse)
async def calendar_view(request: Request, manager: dict = Depends(require_admin),
                        view: str = "", day: str = ""):
    """Manager calendar. Day = the working call-list (overdue → now → later → done);
    week = a planning grid. Scoped manager sees only their tasks; full-admin all.

    Простой режим, менеджер (30.10): по умолчанию — список «Просрочено / Сегодня / Завтра»
    с «Сделано» и «Перенести на завтра»; неделя и день — по кнопке. Данные и права те же
    (`_fetch_calendar_tasks`), действия — те же эндпоинты complete/snooze/reschedule/cancel.
    """
    today = _bishkek_today()
    try:
        anchor = date.fromisoformat(day) if day else today
    except Exception:
        anchor = today
    is_admin = _manager_bot_scope(manager) is None
    simple_list = (bool(getattr(request.state, "simple_on", settings.panel_simple_mode_enabled))
                   and not is_admin)
    load_state = {"tasks_load_error": False}
    polish_on = await _media_flag("panel_polish_dec_enabled")
    if not view:
        view = "list" if simple_list else "day"
    if view == "list" and simple_list:
        tomorrow = today + timedelta(days=1)
        rows = await _fetch_calendar_tasks(manager, today, tomorrow, load_state=load_state)
        convs = await _conv_map({t.user_id for t in rows if t.user_id}, manager)
        cards = [c for c in (_task_ui(t, today, convs.get(t.user_id or "")) for t in rows)
                 if c["active"]]
        def _by_time(items):
            return sorted(items, key=lambda c: (not c["has_time"], c["time"] or "", c["id"]))
        overdue = sorted((c for c in cards if c["date"] < today),
                         key=lambda c: (c["date_iso"], c["time"] or "99:99"))
        return templates.TemplateResponse(request, "calendar.html", {
            **load_state, "polish_on": polish_on,
            "manager": manager, "is_admin": is_admin, "view": "list",
            "anchor_iso": today.isoformat(), "today_iso": today.isoformat(),
            "tomorrow_iso": tomorrow.isoformat(), "is_today": True,
            "overdue": overdue,
            "today_cards": _by_time(c for c in cards if c["date"] == today),
            "tomorrow_cards": _by_time(c for c in cards if c["date"] == tomorrow),
            "now_hhmm": (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%H:%M"),
            "day_title": f"{_WEEKDAYS_FULL_RU[today.weekday()]}, {today.day} {_MONTHS_RU[today.month - 1]}",
            "kind_labels": TASK_KIND_LABELS, "priority_labels": TASK_PRIORITY_LABELS,
            "simple_list": True,
        }, headers={"Cache-Control": "no-store"})
    if view == "week":
        d_from = anchor - timedelta(days=anchor.weekday())   # Monday
        d_to = d_from + timedelta(days=6)
    else:
        view, d_from, d_to = "day", anchor, anchor

    rows = await _fetch_calendar_tasks(manager, d_from, d_to, include_terminal=(view == "day"),
                                      load_state=load_state)
    convs = await _conv_map({t.user_id for t in rows if t.user_id}, manager)
    cards = [_task_ui(t, today, convs.get(t.user_id or "")) for t in rows]

    # Older-than-range tasks only ever surface as the overdue tail.
    overdue = sorted((c for c in cards if c["active"] and c["date"] < d_from),
                     key=lambda c: (c["date_iso"], c["time"] or "99:99"))
    in_range = [c for c in cards if d_from <= c["date"] <= d_to]

    days = [d_from + timedelta(days=i) for i in range((d_to - d_from).days + 1)]
    by_date: dict[date, list] = {d: [] for d in days}
    for c in in_range:
        if c["active"]:
            by_date[c["date"]].append(c)
    day_views = []
    for d in days:
        cards_d = by_date[d]
        day_views.append({
            "iso": d.isoformat(), "label": d.strftime("%d.%m"),
            "weekday": _WEEKDAYS_RU[d.weekday()], "is_today": d == today,
            "timed": sorted((c for c in cards_d if c["has_time"]), key=lambda c: c["time"]),
            "untimed": [c for c in cards_d if not c["has_time"]],
            "count": len(cards_d),
        })

    # Day screen: one list in the order the manager actually works it.
    todo = [c for c in in_range if c["active"] and c["date"] == anchor]
    timed = sorted((c for c in todo if c["has_time"]), key=lambda c: c["time"])
    untimed = [c for c in todo if not c["has_time"]]
    done = [c for c in in_range if c["done"] and c["date"] == anchor]
    now_hhmm = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%H:%M")
    next_id = 0
    if anchor == today:
        upcoming = [c for c in timed if c["time"] >= now_hhmm]
        nxt = (upcoming or untimed or timed)
        next_id = nxt[0]["id"] if nxt else 0
    elif timed or untimed:
        next_id = (timed or untimed)[0]["id"]
    planned_total = len(todo) + len(done)

    step = 7 if view == "week" else 1
    return templates.TemplateResponse(request, "calendar.html", {
        **load_state, "polish_on": polish_on,
        "manager": manager,
        "is_admin": _manager_bot_scope(manager) is None,
        "view": view,
        "anchor_iso": anchor.isoformat(),
        "prev_day": (anchor - timedelta(days=step)).isoformat(),
        "next_day": (anchor + timedelta(days=step)).isoformat(),
        "today_iso": today.isoformat(),
        "is_today": anchor == today,
        "day_title": (f"{_WEEKDAYS_FULL_RU[anchor.weekday()]}, "
                      f"{anchor.day} {_MONTHS_RU[anchor.month - 1]}"),
        "range_label": (f"{d_from.strftime('%d.%m')} – {d_to.strftime('%d.%m')}"
                        if view == "week" else anchor.strftime("%d.%m.%Y")),
        "days": day_views,
        "overdue": overdue,
        "timed": timed, "untimed": untimed, "done": done, "next_id": next_id,
        "n_left": len(todo), "n_done": len(done), "n_planned": planned_total,
        "progress": int(round(100 * len(done) / planned_total)) if planned_total else 0,
        "now_hhmm": now_hhmm,
        "task_total": sum(dv["count"] for dv in day_views),
        "kind_labels": TASK_KIND_LABELS,
        "priority_labels": TASK_PRIORITY_LABELS,
        "simple_list": simple_list,
    }, headers={"Cache-Control": "no-store"})


# ---- one-tap actions straight from the calendar (no client-card round-trip) ----------

def _calendar_redirect(view: str, day: str) -> RedirectResponse:
    v = view if view in ("week", "list") else "day"
    d = (day or "").strip()
    return RedirectResponse(f"/admin/calendar?view={v}" + (f"&day={d}" if d else ""),
                            status_code=303)


def _snoozed_when(task, mode: str, today: date) -> tuple[date, datetime | None]:
    """New (Bishkek date, exact UTC instant) for a one-tap snooze.
    h1/h2 — push from now (or from the task time if it is still ahead); tomorrow/today —
    keep the wall-clock time, move the day."""
    at = task.scheduled_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if mode in ("h1", "h2"):
        now = datetime.now(timezone.utc)
        base = at if (at is not None and at > now) else now
        new_at = base + timedelta(hours=1 if mode == "h1" else 2)
        return (new_at + timedelta(hours=6)).date(), new_at
    if mode in ("tomorrow", "today"):
        d = (max(task.scheduled_date, today) + timedelta(days=1)) if mode == "tomorrow" else today
        shift = (d - task.scheduled_date).days
        return d, (at + timedelta(days=shift)) if at is not None else None
    raise HTTPException(status_code=400, detail="bad snooze mode")


async def _apply_calendar_action(task_id: int, manager: dict, action: str, *, mode: str = "",
                                 new_date: date | None = None,
                                 new_at: datetime | None = None) -> None:
    """Task lifecycle from the calendar. Ownership is checked on the task itself — unlike the
    client card, user_id may be empty (quick-added task). Fail-safe: never 500s the page."""
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        async with _domain_sessionmaker()() as s:
            task = await _calendar_task_for_action(s, task_id)
            if task is None or not _manager_can_touch_task(manager, task):
                return
            uid = task.user_id or ""
            if action == "complete":
                await CalendarTaskService.complete(s, task, actor=manager["login"])
            elif action == "cancel":
                await CalendarTaskService.cancel(s, task, actor=manager["login"])
            elif action == "reschedule":
                if mode:
                    new_date, new_at = _snoozed_when(task, mode, _bishkek_today())
                if new_date is None:
                    return
                await CalendarTaskService.reschedule(
                    s, task, new_date=new_date, new_at=new_at, actor=manager["login"])
            await s.commit()
        await get_conversation_store().add_audit(
            manager["login"], f"task_{action}", uid, str(task_id))
    except Exception:  # noqa: BLE001
        log.warning("calendar: %s from calendar failed task=%s", action, task_id, exc_info=True)
        if settings.crm_standalone_enabled:
            raise HTTPException(503, 'Изменение задачи не подтверждено. Проверьте её состояние перед повтором.')


@router.post("/calendar/task/{task_id}/complete")
async def calendar_task_complete(task_id: int, manager: dict = Depends(require_admin),
                                 view: str = Form("day"), day: str = Form("")):
    await _apply_calendar_action(task_id, manager, "complete")
    return _calendar_redirect(view, day)


@router.post("/calendar/task/{task_id}/cancel")
async def calendar_task_cancel(task_id: int, manager: dict = Depends(require_admin),
                               view: str = Form("day"), day: str = Form("")):
    await _apply_calendar_action(task_id, manager, "cancel")
    return _calendar_redirect(view, day)


@router.post("/calendar/task/{task_id}/snooze")
async def calendar_task_snooze(task_id: int, manager: dict = Depends(require_admin),
                               mode: str = Form("h2"), view: str = Form("day"),
                               day: str = Form("")):
    await _apply_calendar_action(task_id, manager, "reschedule", mode=mode)
    return _calendar_redirect(view, day)


@router.post("/calendar/task/{task_id}/reschedule")
async def calendar_task_reschedule(task_id: int, manager: dict = Depends(require_admin),
                                   scheduled_date: str = Form(""), scheduled_time: str = Form(""),
                                   view: str = Form("day"), day: str = Form("")):
    try:
        d, at = _parse_task_when(scheduled_date, scheduled_time)
    except Exception:
        raise HTTPException(status_code=400, detail="bad date/time")
    await _apply_calendar_action(task_id, manager, "reschedule", new_date=d, new_at=at)
    return _calendar_redirect(view, day)


def _default_direction(manager: dict) -> str:
    if settings.crm_standalone_enabled:
        return 'visa'
    scope = _manager_bot_scope(manager) or set()
    return "visa" if any("getvisa" in b for b in scope) else "tours"


async def _find_conv_by_phone(digits: str, manager: dict):
    """Newest visible conversation whose number ends with the same 9 digits. '' → None."""
    tail = (digits or "")[-9:]
    if not tail:
        return None
    try:
        convs = await get_conversation_store().all_conversations_light()
    except Exception:  # noqa: BLE001
        return None
    best = None
    for c in convs:
        cd = "".join(ch for ch in (c.phone or c.user_id or "") if ch.isdigit())
        if not cd.endswith(tail) or not _can_view_conversation(c, manager):
            continue
        if best is None or _as_utc(c.last_message_at) > _as_utc(best.last_message_at):
            best = c
    return best


@router.post("/calendar/task/create")
async def calendar_task_quick_create(manager: dict = Depends(require_admin),
                                     phone: str = Form(""), kind: str = Form("call"),
                                     scheduled_date: str = Form(""), scheduled_time: str = Form(""),
                                     priority: str = Form("normal"), comment: str = Form(""),
                                     view: str = Form("day"), day: str = Form("")):
    """Add a task from the calendar itself, by phone — the manager does not have to hunt for
    the dialog first. Links the live conversation when one exists for that number."""
    try:
        d, at = _parse_task_when(scheduled_date, scheduled_time)
    except Exception:
        raise HTTPException(status_code=400, detail="bad date/time")
    if settings.crm_standalone_enabled:
        import re
        from app.core.live_authz import actor_for
        from app.domain.phones import normalize_phone
        from app.domain.models import DomainError
        from app.integrations.crm.db import Conversation, get_sessionmaker
        from sqlalchemy import select
        actor = actor_for(manager)
        if not actor.is_full_admin and 'visa' not in actor.allowed_directions:
            raise HTTPException(403)
        try:
            if not re.fullmatch(r'\+[1-9][0-9 ()-]{7,30}', phone.strip()):
                raise DomainError('explicit international phone required')
            digits = normalize_phone(phone)
        except DomainError:
            raise HTTPException(422, 'Укажите международный номер с кодом страны.')
        async with get_sessionmaker()() as session:
            conv = await session.scalar(select(Conversation).where(Conversation.user_id == 'manual_visa:'+digits))
        if conv is not None:
            from app.admin.contracts import _identity
            if not _can_view_conversation(conv, manager):
                raise HTTPException(404)
            if _identity(conv) != ('phone', digits):
                raise HTTPException(409)
        phone_identity = '+' + digits
    else:
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())
        if not digits:
            return _calendar_redirect(view, day)
        conv = await _find_conv_by_phone(digits, manager)
        phone_identity = digits
    try:
        from app.domain.calendar_tasks import CalendarTaskService
        from app.domain.models import DIRECTIONS
        from app.domain.services import ContactService
        direction = (getattr(conv, "funnel", "") or "") if conv is not None else ""
        if direction not in DIRECTIONS:
            direction = _default_direction(manager)
        async with _domain_sessionmaker()() as s:
            contact = await ContactService.find_or_create_by_identity(s, "phone", phone_identity)
            await CalendarTaskService.create(
                s, manager_id=manager["login"], direction=direction, kind=kind,
                scheduled_date=d, scheduled_at=at, contact_id=contact.id,
                user_id=(conv.user_id if conv is not None else ""),
                priority=priority, comment=comment, created_by=manager["login"])
            await s.commit()
        await get_conversation_store().add_audit(
            manager["login"], "task_create", (conv.user_id if conv is not None else ""),
            f"{kind} {d.isoformat()} {digits}")
    except Exception:  # noqa: BLE001 — bad number / domain down must not break the page
        if settings.crm_standalone_enabled:
            raise HTTPException(503, 'Задача не подтверждена. Проверьте календарь перед повтором.')
        log.warning("calendar: quick task create failed", exc_info=True)
    return _calendar_redirect(view, day)


async def _set_intercept(user_id: str, value: bool) -> None:
    await set_intercept(user_id, value)

# Маршруты «Рабочего дня» и карточки услуги (E2-06) живут в своём модуле, но
# регистрируются на ЭТОМ роутере — так им достаются зависимость `_load_new_look`
# и context_processor `_chrome`. Импорт внизу файла: модуль обращается к
# помощникам отсюда, и раньше этой строки они ещё не объявлены.
from app.admin import workday  # noqa: E402,F401 — side-effect: регистрация маршрутов
from app.admin import contracts  # noqa: E402,F401 — договор из переписки, за флагами E2-06
from app.admin import clients  # noqa: E402,F401 — новый клиент вручную, заметки, карточка; флаги OFF
from app.admin import bitrix_archive  # noqa: E402,F401 — архив Битрикса, только чтение; флаг OFF
from app.admin import pilot_summary  # noqa: E402,F401 — сводка пилота руководителю; флаг OFF
from app.admin import precontract  # noqa: E402,F401 — предварительная визовая карточка и договор в ней
from app.admin import kg_entry  # noqa: E402,F401 — пилот анкеты въезда, default OFF
from app.admin import kg_knowledge  # noqa: E402,F401 — поиск источника за тем же пилотным флагом
from app.admin import kg_history  # noqa: E402,F401 — версии фактических поездок, тот же full-admin gate
from app.admin import kg_applications  # noqa: E402,F401 — заявители и подачи, тот же full-admin gate
from app.admin import kg_processes  # noqa: E402,F401 — проверка черновых переходов, без записи
from app.admin import kg_process_journal  # noqa: E402,F401 — этапы с подтверждениями, политика default OFF
from app.admin import kg_portal  # noqa: E402,F401 — входящие сведения и проверка оператором, default OFF
from app.admin import kg_interviews  # noqa: E402,F401 — полная анкета и принятие карточки специалистом
from app.admin import kg_quotes  # noqa: E402,F401 — внутренние версии расчёта стоимости
from app.admin import kg_specialist  # noqa: E402,F401 — явное решение специалиста и связанный расчёт
from app.admin import kg_work_review  # noqa: E402,F401 — отдельная условная проверка срока ЕР
from app.admin import kg_actual_dates  # noqa: E402,F401 — фактические даты и условные напоминания
from app.admin import kg_sop_reviews  # noqa: E402,F401
from app.admin import kg_notifications  # noqa: E402,F401 — внутренние черновики без отправки
from app.admin import kg_channel_stops  # noqa: E402,F401 — постоянная остановка выбранного WhatsApp-диалога
from app.admin import kg_documents  # noqa: E402,F401 — черновая матрица документов, без записи
from app.admin import kg_document_inventory  # noqa: E402,F401 — версии документов отдельных заявок
from app.admin import kg_document_packages  # noqa: E402,F401 — полные комплекты и их приёмка
from app.admin import kg_document_quarantine  # noqa: E402,F401 — файлы только в карантин

from app.admin import kg_templates  # noqa: E402,F401

from app.admin import kg_issued  # noqa: E402,F401 — проверки после выдачи
from app.admin import kg_applicant_profiles  # noqa: E402,F401 — отдельные анкеты заявителей
from app.admin import kg_applicant_history  # noqa: E402,F401 — личная история пребывания
from app.admin import kg_deadlines  # noqa: E402,F401 — сроки конкретной заявки
from app.admin import kg_deadline_tasks  # noqa: E402,F401 — задачи контроля срока
from app.admin import kg_knowledge_decisions  # noqa: E402,F401 — журнал проверки знаний
from app.admin import kg_knowledge_publication  # noqa: E402,F401 — публикация проверенных правил
from app.admin import kg_answers  # noqa: E402,F401 — ответы по действующим утверждённым источникам
from app.admin import kg_approved_qualification  # noqa: E402,F401 — возможный маршрут конкретного заявителя
from app.admin import kg_assessment  # noqa: E402,F401 — полная проверка личной поездки
