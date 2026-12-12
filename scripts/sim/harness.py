"""Стенд симуляции рабочего месяца. НЕ ПРОД: своя база, своя сеть, синтетические клиенты.

Импортировать ДО любого `app.*`: модуль правит настройки и ставит предохранители.

Предохранители (проверяются `self_check()` в начале каждого прогона):
* сеть наружу — только белый список (openrouter.ai, tourvisor.ru, если разрешены);
  Wappi, Bitrix, Telegram, OpenAI-STT — закрыты на уровне сокета;
* все токены, кроме OpenRouter/TourVisor, обнулены; Bitrix-тумблеры OFF, crm=stub/pg стенда;
* отправка клиенту — в журнал (`OUTBOX`), наружу ничего не уходит;
* деньги на LLM — жёсткий потолок `SIM_BUDGET_USD`, сверх него модель не вызывается;
* TourVisor — не больше `SIM_LIVE_TOURVISOR` живых поисков, дальше записанные ответы.

Переменные окружения:
  SIM_DATABASE_URL   postgresql+asyncpg://... (сервер) или пусто → SQLite + панель в памяти
  SIM_LLM            stub | live      (live — только при заданном OPENROUTER_API_KEY)
  SIM_BUDGET_USD     потолок денег на LLM (по умолчанию 0)
  SIM_LIVE_TOURVISOR сколько живых поисков TourVisor (по умолчанию 0)
"""
from __future__ import annotations

import contextvars
import ipaddress
import os
import socket
import sys
import tempfile
from collections import defaultdict

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, REPO)
os.chdir(REPO)

LLM_MODE = os.environ.get("SIM_LLM", "stub")
BUDGET_USD = float(os.environ.get("SIM_BUDGET_USD", "0") or 0)
LIVE_TOURVISOR = int(os.environ.get("SIM_LIVE_TOURVISOR", "0") or 0)
DB_URL = os.environ.get("SIM_DATABASE_URL", "")

# --- 1. Сеть: белый список --------------------------------------------------------------
ALLOWED_HOSTS: set[str] = set()
if LLM_MODE == "live":
    ALLOWED_HOSTS.add("openrouter.ai")
if LIVE_TOURVISOR > 0:
    ALLOWED_HOSTS.add("tourvisor.ru")
_resolved_ok: set[str] = set()          # IP, полученные резолвом разрешённых имён
_db_hosts = {"db", "sim-db", "localhost", "127.0.0.1"}
BLOCKED: list[str] = []                 # что пыталось выйти наружу (для отчёта)

_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


def _is_local(host: str) -> bool:
    if host in _db_hosts:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def _allowed_name(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def _guard_getaddrinfo(host, *a, **k):
    # httpcore отдаёт имя байтами: str(b"x") == "b'x'" не совпадёт с белым списком
    h = host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else (
        str(host) if host is not None else "")
    if host is None or _is_local(h):
        return _real_getaddrinfo(host, *a, **k)
    if not _allowed_name(h):
        BLOCKED.append(h)
        raise OSError(f"sim: внешняя сеть закрыта ({h})")
    res = _real_getaddrinfo(host, *a, **k)
    for r in res:
        _resolved_ok.add(r[4][0])
    return res


def _guard_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        h = str(address[0])
        if not (_is_local(h) or h in _resolved_ok):
            BLOCKED.append(h)
            raise OSError(f"sim: внешняя сеть закрыта ({h})")
    return _real_connect(self, address)


socket.getaddrinfo = _guard_getaddrinfo
socket.socket.connect = _guard_connect

# --- 2. Настройки -------------------------------------------------------------------------
import app.config  # noqa: E402
from app.config import ManagerConfig  # noqa: E402

s = app.config.settings
_keep = {"openrouter_api_key"} if LLM_MODE == "live" else set()
if LIVE_TOURVISOR > 0:
    _keep |= {"tourvisor_login", "tourvisor_pass"}
for secret in ("openrouter_api_key", "anthropic_api_key", "telegram_bot_token", "wappi_token",
               "stt_api_key", "bitrix24_webhook_url", "managers_telegram_bot_token",
               "tourvisor_login", "tourvisor_pass", "webhook_secret"):
    if hasattr(s, secret) and secret not in _keep:
        setattr(s, secret, "")
if LLM_MODE == "live" and not s.openrouter_api_key:
    raise SystemExit("SIM_LLM=live, но OPENROUTER_API_KEY не задан")
if LLM_MODE == "live" and not os.environ.get("SIM_BUDGET_USD"):
    raise SystemExit("SIM_LLM=live: потолок SIM_BUDGET_USD задаётся явно (дефолта нет)")
MAX_LIVE_CALLS = int(os.environ.get("SIM_MAX_LIVE_CALLS", "800"))   # второй предел: если usage не пришёл
s.wappi_base_url = "http://127.0.0.1:9"
WEBHOOK_SECRET = "sim-secret"           # как на проде: секрет задан (sale_check без него молчит)
s.webhook_secret = WEBHOOK_SECRET
if hasattr(s, "telegram_bots"):
    s.telegram_bots = []
s.session_https_only = True
s.debounce_seconds = 0.0
s.demo_login = False
s.crm_standalone_enabled = False
s.llm_daily_budget_usd = 0.0           # свой потолок ниже; суточный сбрасывался бы каждый день
s.llm_model_main = os.environ.get("SIM_MODEL_MAIN", "anthropic/claude-sonnet-4.6")   # как на проде
s.llm_model_cheap = os.environ.get("SIM_MODEL_CHEAP", "anthropic/claude-haiku-4.5")
if DB_URL:
    # Защита от чужой базы (ревью 30.11): только стендовая база sim на sim-db/localhost.
    from urllib.parse import urlparse as _up
    _u = _up(DB_URL.replace("+asyncpg", ""))
    if _u.hostname not in ("sim-db", "localhost", "127.0.0.1") or (_u.path or "").strip("/") != "sim":
        raise SystemExit(f"ПРЕДОХРАНИТЕЛЬ: SIM_DATABASE_URL не стендовая база (host={_u.hostname}, db={_u.path})")
    s.database_url = DB_URL
    s.panel_backend = "postgres"
    s.crm_backend = "postgres"
else:
    _f = os.path.join(tempfile.gettempdir(), "frunze-sim.db")
    if os.path.exists(_f):
        os.remove(_f)
    s.database_url = "sqlite+aiosqlite:///" + _f.replace("\\", "/")
    s.panel_backend = "memory"
    s.crm_backend = "stub"
s.state_backend = "memory"

PASSWORD = "sim"
MANAGERS = {  # логин → направление; как на проде, без админа «admin»
    "medina": "visa", "eliza": "visa", "grisha": "visa",
    "ademi": "tours", "aisina": "tours", "daulet": "tours",
}
s.managers = [ManagerConfig(login=l, name=l.capitalize(), password=PASSWORD) for l in MANAGERS] + [
    ManagerConfig(login="grisha-admin", name="Гриша (админ)", password=PASSWORD, admin=True)]
s.admin_enabled = True
if hasattr(s, "outcome_infer_enabled"):
    s.outcome_infer_enabled = True

# Тумблеры — копия прода (app_flags, снято 30.11.2026), без Bitrix/STT/алертов наружу.
PROD_FLAGS_ON = [
    "admin_chat_redesign_enabled", "admin_focus_enabled", "admin_inbox_limit_enabled",
    "admin_new_look_enabled", "admin_workday_enabled", "assistant_enabled", "assistant_enabled:medina",
    "authz_enforce_enabled", "auto_stage_on_manager_reply_enabled", "board_columns_by_direction_enabled",
    "bots_enabled:frunze_tours", "bots_enabled:frunze_tours_sezim", "bots_enabled:getvisa",
    "calendar_autotask_enabled", "calendar_brief_enabled", "dossier_refresh_enabled",
    "dossier_shared_cards_enabled", "dossier_when_intercepted_enabled",
    "facts_when_silent_enabled:frunze_tours", "facts_when_silent_enabled:frunze_tours_sezim",
    "instant_handoff_enabled", "kg_entry_enabled:getvisa", "kg_entry_knowledge_enabled:getvisa",
    "kg_entry_say_confirmed_enabled:getvisa", "lost_reason_enabled",
    "manager_can_take_colleague_dialog_enabled", "manager_sees_direction_cases_enabled",
    "night_mode_enabled", "offer_change_notice_enabled", "outcome_infer_enabled",
    "outcome_infer_skip_unchanged_enabled", "panel_board_column_cap_enabled",
    "panel_fresh_first_enabled", "panel_pilot_summary_enabled", "panel_reports_enabled",
    "panel_send_media_enabled", "panel_simple_mode_enabled", "pilot_reply_queue_enabled",
    "reassign_moves_tasks_enabled", "sale_check_enabled", "service_cases_enabled",
    "service_notes_shield_enabled:frunze_tours", "silence_alert_only_on_gap",
    "task_autoclose_on_reply_enabled", "tour_facts_enabled:frunze_tours",
    "tour_facts_enabled:frunze_tours_sezim", "tours_cards_enabled", "tours_pilot_assign_enabled",
    "tours_summary_enabled", "visa_autoassign_enabled", "visa_card_fields_enabled",
    "visa_touch_tasks_enabled",
]
PROD_FLAGS_OFF = [
    "bots_enabled", "followup_enabled", "night_mode_enabled:frunze_tours",
    "night_mode_enabled:frunze_tours_sezim", "auto_close_after_touches_enabled",
    # закрыто в стенде намеренно (наружу не ходим):
    "bitrix_mirror_enabled", "bitrix_autodeal_enabled", "bitrix_pipeline_enabled",
    "bitrix_prefer_openline_lead", "bitrix_lead_fields_enabled", "bitrix_deal_contact_enabled",
    "bitrix_health_enabled", "bitrix_stage_catchup_enabled", "stt_enabled", "stt_public_enabled",
    "watchdog_telegram_enabled", "openrouter_balance_check_enabled", "awaiting_telegram_enabled",
    "pipeline_controller_alert_enabled",
]
for _k in PROD_FLAGS_ON:
    if ":" not in _k and hasattr(s, _k):
        setattr(s, _k, True)
for _k in PROD_FLAGS_OFF:
    if ":" not in _k and hasattr(s, _k):
        setattr(s, _k, False)
# Проверка правки, которой на проде ещё нет: SIM_EXTRA_FLAGS=a,b включает тумблеры поверх прода.
EXTRA_FLAGS = [k.strip() for k in os.environ.get("SIM_EXTRA_FLAGS", "").split(",") if k.strip()]
for _k in EXTRA_FLAGS:
    if hasattr(s, _k):
        setattr(s, _k, True)

# --- 3. Планировщик сам не стартует: джобы зовёт прогон по модельным часам --------------------
from app.core import scheduler  # noqa: E402

scheduler.start = lambda: None

# --- 4. Отправка клиенту — в журнал ------------------------------------------------------------
from app.channels import outbound, wappi  # noqa: E402

OUTBOX: list[dict] = []                 # {"id","chat","text","kind"}
CURRENT_CHAT = contextvars.ContextVar("sim_chat", default="")
_n = [0]


def _record(chat, text, kind) -> str:
    _n[0] += 1
    mid = f"sim-{_n[0]}"
    OUTBOX.append({"id": mid, "chat": str(chat or ""), "text": str(text or ""), "kind": kind})
    return mid


def _chat_of(args, kwargs):
    for key in ("chat_id", "to", "phone", "recipient"):
        if kwargs.get(key):
            return kwargs[key]
    for a in args:
        if isinstance(a, str) and a[:3].isdigit():
            return a
    return CURRENT_CHAT.get()


def _text_of(args, kwargs):
    if kwargs.get("text"):
        return kwargs["text"]
    strs = [a for a in args if isinstance(a, str)]
    return strs[-1] if strs else ""


async def _fake_wappi_send(self, *a, **k):
    return _record(_chat_of(a, k), _text_of(a, k), "wappi")


async def _fake_wappi_file(self, *a, **k):
    return _record(_chat_of(a, k), "[файл]", "wappi_file")


_real_send_to_client = outbound.send_to_client
wappi.WappiAdapter.send = _fake_wappi_send
wappi.WappiAdapter.send_file = _fake_wappi_file
# Токен Wappi обнулён ради безопасности, но для панели канал «настроен», как на проде:
# иначе отправка из панели (panel_send_once ON) отказывает «WhatsApp не настроен» (12.12).
# Сама отправка всё равно идёт в OUTBOX подменённым WappiAdapter.send.
import app.admin.router as _ar  # noqa: E402
_ar._whatsapp_unconfigured = lambda conv: False
try:
    from app.channels import telegram as _tg

    async def _fake_tg_send(self, *a, **k):
        return _record(_chat_of(a, k), _text_of(a, k), "telegram")
    _tg.TelegramAdapter.send = _fake_tg_send
except Exception:  # noqa: BLE001
    pass

# --- 5. LLM: потолок денег, заглушка ---------------------------------------------------------------
from app.agent import llm as _llm  # noqa: E402

LIVE = contextvars.ContextVar("sim_live", default=False)   # этот клиент — на живой модели?
SPEND = {"usd": 0.0, "calls_live": 0, "calls_stub": 0, "refused_budget": 0}
SPEND_BY_MODEL: dict[str, float] = defaultdict(float)
_real_create = _llm.OpenRouterMessages.create


def _stub_text(system: str, messages: list[dict]) -> str:
    sys_l = (system or "").lower()
    last = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            c = m.get("content")
            last = c if isinstance(c, str) else " ".join(
                str(b.get("text", "")) for b in (c or []) if isinstance(b, dict))
            break
    if "помощник менеджера" in sys_l and "crm-панели" in sys_l:
        return "Заглушка помощника: смотрите [список](/admin/inbox)."
    if "виз" in sys_l:
        return ("Здравствуйте! Подскажу по визе. Консультация и подготовка документов — по прайсу. "
                "Как вас зовут и в какую страну планируете поездку?")
    if "тур" in sys_l:
        return "Здравствуйте! Подберу тур. Подскажите даты, сколько взрослых и детей и бюджет?"
    return "Здравствуйте! Чем могу помочь?" if not last else "Понял вас, уточню и вернусь."


async def _sim_create(self, *, model, max_tokens, temperature=None, system, tools, messages,
                      cacheable_system=True):
    if LLM_MODE == "live" and LIVE.get():
        if SPEND["usd"] >= BUDGET_USD or SPEND["calls_live"] >= MAX_LIVE_CALLS:
            SPEND["refused_budget"] += 1
            raise RuntimeError("sim: потолок денег на LLM исчерпан")
        resp = await _real_create(self, model=model, max_tokens=max_tokens, temperature=temperature,
                                  system=system, tools=tools, messages=messages,
                                  cacheable_system=cacheable_system)
        cost = float((resp.usage or {}).get("cost") or 0.0)
        if not cost:
            from app.core import budget
            cost = float(budget.cost_from_usage(model, resp.usage or {}) or 0.0)
        SPEND["usd"] += cost
        SPEND["calls_live"] += 1
        SPEND_BY_MODEL[model] += cost
        return resp
    SPEND["calls_stub"] += 1
    return _llm.LLMResponse(stop_reason="end_turn",
                            content=[_llm.LLMBlock(type="text", text=_stub_text(system, messages))],
                            usage={"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0})


_llm.OpenRouterMessages.create = _sim_create
_llm.llm_enabled = lambda: True      # заглушка тоже «модель»: иначе бот уходит в отписку


# --- 6. TourVisor: N живых поисков, дальше — записанные ответы ------------------------------------
from app.integrations.tourvisor import client as _tv  # noqa: E402

TV = {"live": 0, "replayed": 0, "empty": 0}
_TV_RECORDED: dict[str, list[dict]] = {}
_real_search_once = _tv.TourVisorClient._search_once


async def _sim_search_once(self, client, query):
    key = str(query.get("country", ""))
    if TV["live"] < LIVE_TOURVISOR and self.configured:
        TV["live"] += 1
        res = await _real_search_once(self, client, query)
        if res or key not in _TV_RECORDED:
            _TV_RECORDED[key] = res
        return res
    if key in _TV_RECORDED:
        TV["replayed"] += 1
        return _TV_RECORDED[key]
    TV["empty"] += 1
    return []


_tv.TourVisorClient._search_once = _sim_search_once


# --- 7. Проверка предохранителей -----------------------------------------------------------------
def self_check() -> list[str]:
    """Вернуть список нарушений. Пустой — стенд изолирован."""
    bad = []
    for host in ("wappi.pro", "getvisakg.bitrix24.kz", "api.telegram.org", "api.openai.com"):
        try:
            socket.getaddrinfo(host, 443)
            bad.append(f"сеть до {host} открыта")
        except OSError:
            pass
    BLOCKED.clear()
    if s.bitrix24_webhook_url:
        bad.append("bitrix24_webhook_url не пуст")
    if s.wappi_token:
        bad.append("wappi_token не пуст")
    return bad


# --- 8. Модельные часы и для базы ------------------------------------------------------------------
# time-machine подменяет часы только в Python. Колонки с server_default=now() Postgres заполнял бы
# НАСТОЯЩИМ временем, и всё, что зависит от даты создания карточки/сообщения, считалось бы криво
# (первый серверный прогон: «новых лидов за день» 0 на каждый день). Для стенда даты ставит Python.
def python_side_timestamps() -> int:
    from datetime import datetime as _dt, timezone as _tz
    from sqlalchemy import ColumnDefault
    from app.domain.models import DomainBase
    from app.integrations.crm import db as crm_db

    def _now():
        return _dt.now(_tz.utc)

    n = 0
    for md in (crm_db.Base.metadata, DomainBase.metadata):
        for table in md.tables.values():
            for col in table.columns:
                sd = getattr(col.server_default, "arg", None)
                if sd is not None and "now" in str(sd).lower():
                    if col.default is None:
                        col.default = ColumnDefault(_now)
                        col.default._set_parent_with_dispatch(col)
                        n += 1
                    if col.onupdate is not None and "now" in str(getattr(col.onupdate, "arg", "")).lower():
                        col.onupdate = ColumnDefault(_now, for_update=True)
                        col.onupdate._set_parent_with_dispatch(col)
    return n


# --- 9. Подложенная поломка (проверка, что прогон не слеп) -----------------------------------------
# SIM_MUTANT=scope — менеджер видит все направления. Прогон обязан дать FAIL по authz.
if os.environ.get("SIM_MUTANT") == "scope":
    from app.core import manager_scope as _ms
    _ms.conversation_in_scope = lambda bot_id, user_id, scope: True
    import app.admin.router as _ar
    _ar._can_view_conversation = lambda conv, manager: True     # главный сторож видимости
