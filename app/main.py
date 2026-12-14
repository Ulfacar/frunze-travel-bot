"""Точка входа FastAPI: вебхуки каналов + healthcheck."""
from __future__ import annotations

import html
import logging
import secrets
from contextlib import asynccontextmanager

from collections import OrderedDict

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware

from app.channels.bitrix_openlines import BitrixOpenLinesAdapter, bot_id_from_event, nest_form
from app.channels.telegram import TelegramAdapter
from app.channels.wappi import (
    WappiAdapter,
    is_delivery_status,
    is_incoming_user_message,
    is_outgoing_echo,
    outgoing_echo_phone,
    outgoing_echo_text,
    parse_delivery_status,
)
from app.config import BotConfig, settings
from app.core import observ
from app.core.bots import registry
from app.core.intercept import set_intercept
from app.core.orchestrator import Orchestrator
from app.core.own_outbound import is_own
from app.integrations.panel.store import get_conversation_store

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
observ.install_request_id_logging()  # WP0: text logs with a request_id field
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Явно сообщаем на старте: заполненный fallback пока не даёт ложной гарантии резерва.
    from app.integrations.stt.registry import warn_fallback_configuration
    warn_fallback_configuration()
    # Создаём схему БД (идемпотентно), если используется Postgres под CRM или панель.
    if settings.crm_backend == "postgres" or settings.panel_backend == "postgres":
        from app.integrations.crm.db import init_db
        await init_db()
        log.info("Postgres: схема (сделки/диалоги) готова")
    try:
        from app.core.faq import seed_defaults
        await seed_defaults()
    except Exception:  # noqa: BLE001
        log.warning("FAQ defaults seed failed", exc_info=True)
    # Фоновые джобы: watchdog-алерты + автодожим. Автодожим регистрируем всегда —
    # джоба сама сверяется с рантайм-флагом (переключается кнопкой в админке без рестарта).
    from app.core import (awaiting, balance_guard, bitrix_pipeline_job, calendar_brief,
                          channel_heartbeat, followup, instant_handoff, manager_sync,
                          morning_brief, outcome_infer, rescore, scheduler, touches, tours_health,
                          tours_summary, usage_report, wappi_health, watchdog)
    scheduler.register("watchdog", watchdog.run)
    # Основной сторож каналов: спрашивает у Wappi, авторизован ли профиль. Точный факт
    # вместо догадки по тишине — 03.08 Wappi знал о разлогине, а мы 12 часов не знали.
    scheduler.register("wappi_health", wappi_health.run)
    # Предохранитель к нему: ловит «профиль жив, но вебхук до нас не доходит», чего
    # статус Wappi не покажет. Порог 12 часов — более чувствительные дают ложные тревоги.
    scheduler.register("channel_heartbeat", channel_heartbeat.run)
    # Деньги и живость чужих систем: 21.08 бот замолчал на исходе баланса OpenRouter, и
    # узнали об этом от клиента. Порог считается в днях остатка, а не в долларах (gated OFF).
    scheduler.register("balance_guard", balance_guard.run)
    scheduler.register("awaiting", awaiting.run)
    scheduler.register("awaiting_telegram", awaiting.run_telegram)
    scheduler.register("followup", followup.run)
    scheduler.register("touches", touches.run_all)  # касания + автозакрытие (оба gated OFF)
    from app.core import task_autoclose
    scheduler.register("task_autoclose", task_autoclose.run)  # закрыть автозадачу после ответа (gated OFF)
    scheduler.register("rescore", rescore.run)          # ghost-ре-скоринг тира готовности
    scheduler.register("outcome_infer", outcome_infer.run)  # LLM-исход (gated OFF)
    scheduler.register("morning_brief", morning_brief.run)  # утренний горячий лист (gated OFF)
    scheduler.register("usage_report", usage_report.run)  # использование CRM владельцу (OFF)
    scheduler.register("calendar_brief", calendar_brief.run)  # персональный план дня (gated OFF)
    scheduler.register("tours_summary", tours_summary.run)  # еженедельная тур-сводка владельцу (gated OFF)
    # Дайджест готовых заявок для каналов, переведённых с мгновенных пушей (gated OFF).
    # Мгновенный пуш идёт не отсюда, а из orchestrator по факту собранной заявки.
    scheduler.register("handoff_digest", instant_handoff.run_digest)
    # Догоняющая отправка: пуш из orchestrator уходит только в момент ответа бота, и
    # заявка без владельца в ту секунду не получала второй попытки НИКОГДА (12 из 17
    # потерянных за июль). Джоба досылает готовые заявки, до которых пуш не дошёл.
    scheduler.register("handoff_catchup", instant_handoff.run_catchup)
    # Квота TourVisor: предупредить владельца ДО того, как поиск туров умрёт молча.
    from app.integrations.tourvisor import quota as tv_quota
    scheduler.register("tourvisor_quota", tv_quota.run)
    # Здоровье подбора: кричать, когда бот массово отвечает «ничего не нашлось».
    # Прежде мерили расход API, а не результат — поэтому поломка жила месяц незамеченной.
    scheduler.register("tours_health", tours_health.run)
    # Ответы менеджеров с телефона: Wappi не шлёт эхо исходящих, поэтому перехваченные
    # диалоги вечно висят «ждёт ответа». Подтягиваем их сами, пока тип вебхука не включён.
    scheduler.register("manager_sync", manager_sync.run)
    scheduler.register("bitrix_pipeline_read_back", bitrix_pipeline_job.run)
    # Сторож самого контроллера карточек: очередь стоит, джоба встала, портал сыплет
    # ошибками. 07.09 проход сутки отдавал moved=0, и это не заметил никто (gated OFF).
    from app.core import pipeline_metrics
    scheduler.register("pipeline_controller", pipeline_metrics.run)
    # Вечерний вопрос менеджеру «клиент оплатил?»: без него продажи не доезжают до
    # отчёта, и владелец пятую неделю видит «Продано: 0» (gated OFF).
    from app.core import sale_check
    scheduler.register("sale_check", sale_check.run)
    scheduler.start()
    # Сторож входящих Wappi: свой цикл раз в 2 мин (общий планировщик — раз в 5 мин и
    # последовательно). Сам сверяется с тумблером `wappi_inbox_enabled`; при OFF — no-op.
    from app.core import wappi_inbox
    wappi_inbox.start()
    try:
        yield
    finally:
        await wappi_inbox.stop()
        await scheduler.stop()


app = FastAPI(title="Frunze Travel Bot", lifespan=lifespan)
# Сессии менеджеров (подписанная cookie) — для логина в админ-панель.
# https_only=True ставит Secure-флаг (TLS терминирует nginx, ходим по https);
# same_site=lax — базовая защита от CSRF.
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                   max_age=14 * 24 * 3600, https_only=settings.session_https_only,
                   same_site="lax")
# WP0: correlation id per request (X-Request-ID). Added last → outermost middleware,
# so it binds the id before everything and echoes the header on the way out.
app.add_middleware(observ.RequestIdMiddleware)


def _verify_webhook(request: Request, *, telegram: bool = False) -> bool:
    """Проверка секрета входящего вебхука. Пустой settings.webhook_secret → пропускаем
    (обратная совместимость, чтобы не уронить прод до обновления URL у провайдера)."""
    expected = settings.webhook_secret
    if not expected:
        return True
    if telegram:
        got = request.headers.get("x-telegram-bot-api-secret-token", "")
    else:
        got = request.query_params.get("s", "") or request.headers.get("x-webhook-secret", "")
    return bool(got) and secrets.compare_digest(got, expected)

# Наблюдаемость «тишины» вебхуков живёт в app.core.observ (общий доступ с watchdog).
# Дедуп входящих Wappi по id события (повторная доставка вебхука не плодит ответы).
_seen_wappi_ids: "OrderedDict[str, None]" = OrderedDict()
_SEEN_MAX = 2000


def _skip_reason(raw: dict) -> str:
    """Почему событие Wappi не клиентское входящее — для счётчика `wappi_events`."""
    if is_delivery_status(raw):
        return "service"
    if is_outgoing_echo(raw) or (raw.get("wh_type") == "incoming_message"
                                 and raw.get("is_me", False)):
        return "echo"         # ответ менеджера с телефона / из Битрикса, наша же реплика
    if raw.get("wh_type") == "incoming_message":
        if raw.get("type") == "reaction":
            return "reaction"
        if raw.get("chat_type", "dialog") == "group":
            return "group"
    return "service"          # авторизация и прочие служебные события


def _seen_before(event_id: str) -> bool:
    """True, если событие с таким id уже обрабатывали (защита от дублей доставки)."""
    if not event_id:
        return False
    if event_id in _seen_wappi_ids:
        return True
    _seen_wappi_ids[event_id] = None
    if len(_seen_wappi_ids) > _SEEN_MAX:
        _seen_wappi_ids.popitem(last=False)
    return False

# Админ-панель (канбан диалогов + чат + перехват).
if settings.admin_enabled:
    from app.admin.router import router as admin_router
    app.include_router(admin_router)
    # Новая CRM продаж, шаг 1: свой роутер без зависимостей панели, тумблер crm_sales_enabled OFF.
    from app.admin.sales import api as sales_api
    from app.admin.sales import page as sales_page
    app.include_router(sales_api)
    app.include_router(sales_page)

# Витрина подборки туров `/t/<slug>` — её открывает КЛИЕНТ из WhatsApp, поэтому она
# публична и живёт отдельно от админки: логина у клиента нет и быть не может.
from app.web.offers import router as offers_router  # noqa: E402

app.include_router(offers_router)

# Дев-демо: одиночный бот в Telegram (keyword-детект воронки). Поднимается только
# при заданном токене — прод работает через Bitrix и Telegram-токена не требует.
_telegram = TelegramAdapter() if settings.telegram_bot_token else None
_telegram_orchestrator = Orchestrator(channel=_telegram) if _telegram else None

# Тестовые Telegram-боты (песочница): по оркестратору на каждого, со своим токеном и
# ЖЁСТКИМ сценарием (как WhatsApp-боты). Маршрут — /webhook/telegram/<id>. Ключ диалога
# bot_id:user_id, поэтому туры и визы в Telegram не пересекаются.
_telegram_test: dict[str, tuple[TelegramAdapter, Orchestrator]] = {}
for _tb in settings.telegram_bots:
    _tg_bot = BotConfig(id=_tb.id, scenario=_tb.scenario, title=_tb.title)
    _tg_adapter = TelegramAdapter(token=_tb.token)
    _telegram_test[_tb.id] = (_tg_adapter, Orchestrator(channel=_tg_adapter, bot=_tg_bot))

# Прод: по оркестратору на каждого настроенного бота (свой канал + сценарий).
_bot_orchestrators: dict[str, Orchestrator] = {
    bot.id: Orchestrator(channel=BitrixOpenLinesAdapter(bot=bot), bot=bot)
    for bot in registry.all()
}

# Прямой WhatsApp через Wappi (Схема B, тест/MVP) — оркестратор на профиль с заданным id.
_wappi_orchestrators: dict[str, Orchestrator] = {
    bot.wappi_profile_id: Orchestrator(channel=WappiAdapter(bot=bot), bot=bot)
    for bot in registry.all()
    if bot.wappi_profile_id
}


_ECHO_LOOKBACK = 6


async def _is_bot_echo(panel, key: str, text: str) -> bool:
    """Не наша ли это собственная реплика, вернувшаяся эхом от провайдера.

    Второй рубеж после `is_own`. Первый живёт 15 минут в памяти процесса, и после рестарта
    или задержки эха бот принял бы свой же текст за ответ менеджера — а это автоперехват,
    то есть бот замолчал бы на этом клиенте до вмешательства человека.

    Сравниваем с последними репликами бота в диалоге по нормализованному тексту. Ошибиться
    можно только если менеджер слово в слово повторил недавнюю фразу бота — тогда мы
    потеряем одно сообщение в панели; цена несопоставима с молчанием бота.
    """
    needle = " ".join((text or "").split())
    if not needle:
        return False
    try:
        conv = await panel.get(key)
    except Exception:  # noqa: BLE001 — сомнение трактуем в пользу записи
        return False
    for message in reversed(list(getattr(conv, "messages", None) or [])[-_ECHO_LOOKBACK:]):
        if getattr(message, "sender", "") != "bot":
            continue
        if " ".join((getattr(message, "text", "") or "").split()) == needle:
            return True
    return False


async def _handle_manager_echo(raw: dict) -> None:
    event_id = str(raw.get("id", ""))
    if _seen_before(event_id):
        return
    if is_own(event_id):
        return

    profile_id = str(raw.get("profile_id", ""))
    orchestrator = _wappi_orchestrators.get(profile_id)
    if orchestrator is None or orchestrator.bot is None:
        log.warning("Wappi manager echo without mapped bot (profile_id=%s)", profile_id)
        return

    phone = outgoing_echo_phone(raw)
    text = outgoing_echo_text(raw)
    if not phone or not text:
        return

    bot = orchestrator.bot
    key = f"{bot.id}:{phone}"
    panel = get_conversation_store()
    if await _is_bot_echo(panel, key, text):
        return
    await panel.add_message(
        key,
        "manager",
        text,
        channel="whatsapp",
        bot_id=bot.id,
        chat_id=str(raw.get("chatId") or raw.get("to") or ""),
        status="sent",
        provider_msg_id=event_id,
        phone=phone,
    )
    # Echo не сообщает логин менеджера: существующего владельца сохраняем, а ничей
    # диалог оставляем честно нераспределённым.
    await panel.update_meta(key, funnel=bot.scenario)
    await set_intercept(key, True, automatic=True)
    # Зеркало реплики менеджера в Bitrix (best-effort, фоном).
    from app.integrations.crm import bitrix_mirror
    bitrix_mirror.fire(key, sender="manager", text=text, phone=phone,
                       funnel=bot.scenario, bot_id=bot.id)


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "last_inbound_seconds_ago": observ.last_inbound_ago(),
    }


_SALE_TITLES = {
    "won": ("Клиент оплатил", "Продажа попадёт в отчёт по турам, а карточка уедет в «Подписан»."),
    "lost": ("Сделка не состоялась", "Отметим, что клиент не купил. Карточку в Битриксе не трогаем."),
    "thinking": ("Клиент ещё думает", "Отложим вопрос и вернёмся к нему через несколько дней."),
}


def _sale_saved_text(outcome: str, conv, panel: bool = False) -> str:
    """Что ответить менеджеру. Названную сумму повторяем: человек должен увидеть, что
    записалось именно то, что он набрал, — иначе опечатку в 10 раз никто не заметит.

    `panel` (B3): учёт продаж в панели — про Битрикс не говорим, зовём внести оплаты
    в договор, потому что продажей считается полная оплата по нему."""
    if outcome != "won":
        return "Спасибо! Отметили, что сделка не состоялась."
    try:
        amount = float(getattr(conv, "sale_amount", None) or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount > 0:
        code = str(getattr(conv, "sale_currency", "") or "KGS").upper()
        label = {"KGS": "сом", "USD": "$"}.get(code, code)
        tail = ("Оплаты по договору внесите в панели — продажа считается по полной "
                "оплате." if panel else "она попадёт в отчёт по турам.")
        return f"Спасибо! Записали оплату {amount:,.0f} {label} — {tail}".replace(",", " ")
    if panel:
        return ("Спасибо! Отметку сохранили. Продажа считается по полной оплате — "
                "внесите договор и оплаты в панели.")
    return ("Спасибо! Продажа учтена — она попадёт в отчёт по турам. "
            "Сумму проставьте в карточке Битрикса.")


@app.get("/sale/{token}", response_class=HTMLResponse)
async def sale_confirm(token: str) -> HTMLResponse:
    """Страница подтверждения. НИЧЕГО не записывает — записывает только POST с кнопки.

    Открытие ссылки обязано быть безопасным: Telegram сам ходит GET-ом по первой ссылке
    в сообщении, чтобы построить превью, и записал бы продажу за менеджера в первый же
    вечер. То же делают антивирус на телефоне и предзагрузка браузера.
    """
    from app.core import sale_check

    parsed = sale_check.verify_token(token, settings)
    if parsed is None:
        return HTMLResponse(_sale_page("Ссылка недействительна",
                                       "Похоже, адрес повреждён. Отметьте исход в панели."),
                            status_code=400)
    cid, outcome, _login = parsed
    conv = await sale_check._find_by_cid(cid, settings)
    if conv is None:
        return HTMLResponse(_sale_page("Ссылка устарела",
                                       "Такого диалога больше нет. Отметьте исход в панели."),
                            status_code=404)
    title, body = _SALE_TITLES.get(outcome, ("Отметить исход", ""))
    panel = await sale_check.panel_contract_mode(settings)
    if panel and outcome == "won":
        body = "Отметим диалог. Продажа считается по полной оплате — оплаты вносят в договоре в панели."
    who = html.escape(sale_check.describe(conv))
    current = str(getattr(conv, "outcome", "") or "")
    if outcome != "thinking" and current in sale_check.FINAL_OUTCOMES:
        already = "оплатил" if current == "won" else "не купил"
        return HTMLResponse(_sale_page(
            "Уже отмечено",
            f"По диалогу {who} уже стоит «{already}». Если это ошибка — поправьте в панели."))
    # Что записал бот — прямо здесь: менеджер сверяет то, что видит, а не то, ради чего
    # надо открыть Битрикс и найти клиента руками.
    facts = sale_check.recorded_facts(conv)
    rows = "".join(f"<tr><td>{html.escape(k)}</td><td>{html.escape(v)}</td></tr>"
                   for k, v in facts)
    check = (f'<div class=facts><div class=facts-head>Бот записал так — проверьте:</div>'
             f'<table>{rows}</table></div>') if rows else ""
    if panel:
        link = sale_check.panel_contract_link(conv, settings)
        label = "Открыть договор в панели"
    else:
        link = sale_check.card_link(conv, settings)
        label = "Открыть карточку в Битриксе"
    edit = (f'<a class=card-link href="{html.escape(link)}" target="_blank" '
            f'rel="noopener">{label}</a>') if link else ""
    # Сумма спрашивается только у продажи и только одним полем: менеджер отвечает с
    # телефона за секунды, и любое лишнее поле здесь стоит нам ответа целиком. Без суммы
    # подтверждение всё равно принимается — пустая сумма это вопрос, неверная это
    # испорченный отчёт.
    money = ""
    if outcome == "won":
        options = "".join(
            f'<option value="{code}">{label}</option>'
            for code, label in (("KGS", "сом"), ("USD", "$")))
        money = ('<div class=money><label for=amount>Сколько оплатил</label>'
                 '<div class=money-row>'
                 '<input id=amount name=amount type=text inputmode=decimal '
                 'autocomplete=off placeholder="например 120 000">'
                 f'<select name=currency aria-label=Валюта>{options}</select></div>'
                 '<div class=money-hint>Можно оставить пустым — тогда сумму '
                 + ('проставите в договоре в панели.' if panel else 'проставите в Битриксе.')
                 + '</div></div>')
    form = (f'<form method="post" action="/sale/{html.escape(token)}">'
            f'{money}<button type="submit">Подтвердить</button></form>')
    return HTMLResponse(_sale_page(title, f"{who}<br><br>{body}", extra=check + form + edit))


@app.post("/sale/{token}", response_class=HTMLResponse)
async def sale_apply(token: str, amount: str = Form(default=""),
                     currency: str = Form(default="KGS")) -> HTMLResponse:
    """Менеджер нажал кнопку на странице — только здесь что-то меняется."""
    from app.core import sale_check

    parsed = sale_check.verify_token(token, settings)
    if parsed is None:
        return HTMLResponse(_sale_page("Ссылка недействительна",
                                       "Похоже, адрес повреждён. Отметьте исход в панели."),
                            status_code=400)
    cid, outcome, login = parsed
    result, conv = await sale_check.mark(cid, outcome, settings, login,
                                         amount=amount, currency=currency)
    who = html.escape(sale_check.describe(conv)) if conv is not None else ""
    panel = await sale_check.panel_contract_mode(settings)
    pages = {
        "saved": ("Записано ✅", _sale_saved_text(outcome, conv, panel)),
        "saved_no_crm": ("Записано ✅",
                         "Ответ сохранён. Карточку в Битриксе обновить не удалось — "
                         "проверьте её вручную."),
        "snoozed": ("Отложили ⏳", "Хорошо, спросим про этот диалог ещё раз через пару дней."),
        "repeat": ("Уже отмечено", "Этот диалог отметили раньше. Ничего менять не нужно."),
        "unknown": ("Ссылка устарела", "Такого диалога больше нет. Отметьте исход в панели."),
    }
    title, body = pages.get(result, pages["unknown"])
    status = 404 if result == "unknown" else 200
    return HTMLResponse(_sale_page(title, f"{who}<br><br>{body}" if who else body),
                        status_code=status)


def _sale_page(title: str, body: str, extra: str = "") -> str:
    """Простая страница: менеджер открывает её с телефона на секунду."""
    return (
        "<!doctype html><html lang=ru><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width, initial-scale=1'>"
        "<meta name=robots content='noindex'>"
        f"<title>{title}</title><style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#F1F5F9;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;color:#0F172A}"
        ".card{background:#fff;border-radius:16px;padding:32px 28px;max-width:420px;margin:20px;"
        "box-shadow:0 6px 24px rgba(15,23,42,.08);text-align:center}"
        "h1{font-size:22px;margin:0 0 10px}p{color:#475569;font-size:15px;line-height:1.5;margin:0}"
        "button{margin-top:22px;width:100%;padding:15px 20px;font-size:17px;font-weight:600;"
        "color:#fff;background:#0E5C57;border:0;border-radius:12px;cursor:pointer}"
        ".facts{margin-top:20px;padding:14px 16px;background:#F8FAFC;border:1px solid #E2E8F0;"
        "border-radius:12px;text-align:left}"
        ".facts-head{font-size:13px;font-weight:600;color:#0E5C57;margin-bottom:8px}"
        ".facts table{width:100%;border-collapse:collapse;font-size:14px}"
        ".facts td{padding:4px 0;vertical-align:top;color:#0F172A}"
        ".facts td:first-child{color:#64748B;width:44%;padding-right:10px}"
        ".card-link{display:inline-block;margin-top:16px;font-size:14px;color:#0E5C57}"
        ".money{margin-top:20px;text-align:left}"
        ".money label{display:block;font-size:13px;font-weight:600;color:#0E5C57;"
        "margin-bottom:6px}"
        ".money-row{display:flex;gap:8px}"
        ".money input{flex:1;min-width:0;padding:13px 14px;font-size:17px;"
        "border:1px solid #CBD5E1;border-radius:10px;color:#0F172A;background:#fff}"
        ".money select{padding:13px 10px;font-size:16px;border:1px solid #CBD5E1;"
        "border-radius:10px;background:#fff;color:#0F172A}"
        ".money-hint{margin-top:6px;font-size:12px;color:#94A3B8}"
        "</style></head><body><div class=card>"
        f"<h1>{title}</h1><p>{body}</p>{extra}</div></body></html>"
    )


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    if not _verify_webhook(request, telegram=True):
        return JSONResponse({"ok": False, "reason": "forbidden"}, status_code=403)
    if _telegram_orchestrator is None:
        return {"ok": False, "reason": "telegram_disabled"}
    raw = await request.json()
    msg = await _telegram.parse(raw)
    await _telegram_orchestrator.handle(msg)  # не-текст/перехват — внутри оркестратора
    return {"ok": True}


@app.post("/webhook/telegram/{bot_id}")
async def telegram_test_webhook(bot_id: str, request: Request):
    """Тестовый Telegram-бот (песочница): свой токен + жёсткий сценарий (туры/визы)."""
    if not _verify_webhook(request, telegram=True):
        return JSONResponse({"ok": False, "reason": "forbidden"}, status_code=403)
    entry = _telegram_test.get(bot_id)
    if entry is None:
        return JSONResponse({"ok": False, "reason": "unknown_bot"}, status_code=404)
    adapter, orchestrator = entry
    raw = await request.json()
    msg = await adapter.parse(raw)
    await orchestrator.handle(msg)
    return {"ok": True}


@app.post("/webhook/bitrix")
async def bitrix_webhook(request: Request) -> dict:
    """Единый эндпоинт Открытых линий: маршрут к нужному боту по BOT_ID события imbot.

    Bitrix шлёт событие form-urlencoded (`data[PARAMS][...]`); JSON принимаем тоже
    (тесты/ручная отладка). `nest_form` приводит оба к вложенному dict.
    """
    if not _verify_webhook(request):
        return JSONResponse({"ok": False, "reason": "forbidden"}, status_code=403)
    ctype = request.headers.get("content-type", "")
    if "application/json" in ctype:
        flat: object = await request.json()
    else:
        flat = list((await request.form()).multi_items())
    event = nest_form(flat)

    bitrix_bot_id = bot_id_from_event(event)
    bot = registry.by_bitrix_bot_id(bitrix_bot_id) if bitrix_bot_id else None
    if bot is None:
        log.warning("Bitrix-событие без сопоставленного бота (BOT_ID=%s)", bitrix_bot_id)
        return {"ok": False, "reason": "unknown_bot"}

    orchestrator = _bot_orchestrators[bot.id]
    msg = await orchestrator.channel.parse(event)
    await orchestrator.handle(msg)
    return {"ok": True, "bot": bot.id}


@app.post("/webhook/wappi")
async def wappi_webhook(request: Request) -> dict:
    """Прямой WhatsApp-канал (Wappi). Маршрут к боту по profile_id события.

    Wappi оборачивает события в `{"messages": [ {...}, ... ]}`; обрабатываем каждое.
    Игнорируем не-входящие, наши эхо (`is_me`), реакции и групповые чаты — отвечаем
    только в личных диалогах, иначе бот ответит сам себе или зафлудит группу.
    """
    if not _verify_webhook(request):
        return JSONResponse({"ok": False, "reason": "forbidden"}, status_code=403)
    payload = await request.json()
    # Wappi: события в payload["messages"]; на всякий случай поддерживаем и плоский формат.
    events = payload.get("messages") if isinstance(payload, dict) else None
    if not events:
        events = [payload]

    # Надёжный приём (тумблер `wappi_inbox_enabled`, дефолт OFF): вся пачка клиентских
    # событий пишется в inbox_events ДО разбора/STT/LLM. Не записалось — 503 и ничего не
    # обрабатываем. При OFF этот блок пуст и путь ниже прежний.
    from app.core import wappi_inbox
    inbox_rows: dict[int, object] | None = None
    if await wappi_inbox.enabled():
        from app.core.kg_dialogue import declared as _declared
        candidates: list[tuple[int, str, dict]] = []
        for idx, raw in enumerate(events):
            if not isinstance(raw, dict) or not is_incoming_user_message(raw):
                continue
            if is_delivery_status(raw) or (settings.capture_manager_echo and is_outgoing_echo(raw)):
                continue
            _orch = _wappi_orchestrators.get(str(raw.get("profile_id", "")))
            if _orch is None:
                continue
            if _declared(_orch.channel, raw.get('chatId') or raw.get('from') or ''):
                continue  # managed-маршрут: своё хранилище и свой дедуп
            candidates.append((idx, getattr(_orch.bot, "id", "") or "", raw))
        try:
            ids = await wappi_inbox.intake([(bot_id, raw) for _, bot_id, raw in candidates])
        except wappi_inbox.IntakeError:
            observ.note_wappi_event("inbox_unavailable")
            return JSONResponse({"ok": False, "reason": "inbox_unavailable"}, status_code=503)
        inbox_rows = {idx: row for (idx, _, _), row in zip(candidates, ids)}

    handled = 0
    for idx, raw in enumerate(events):
        if not isinstance(raw, dict):
            continue

        # Диагностика захвата ответов менеджера (31.07.2026). В базе за неделю НОЛЬ сообщений
        # с sender='manager': перехваченные диалоги навсегда висят в «ждёт ответа», потому что
        # ответ менеджера с телефона до нас не долетает. Нам нужно увидеть, какие события Wappi
        # шлёт на самом деле — ждём wh_type=incoming_message + is_me=true. Только форма события,
        # без телефона и текста: в логах не должно быть персональных данных.
        log.info("wappi event: wh_type=%s is_me=%s type=%s chat_type=%s",
                 raw.get("wh_type"), raw.get("is_me"), raw.get("type"), raw.get("chat_type"))
        if not is_incoming_user_message(raw):
            observ.note_wappi_event(_skip_reason(raw))

        # Чужое НЕклиентское событие по каналу — доказательство, что труба от Wappi до нас
        # работает, и адрес вебхука ни при чём. Нужно сторожу тишины: собственный счётчик
        # Wappi не делится по направлению, и ответ менеджера в старый чат выглядел в нём
        # как «сообщения приходят, а до вас не доходят» (ложная тревога 26.09).
        #
        # Два исключения, без которых доказательство подтверждало бы само себя:
        #   - клиентское входящее — у него своя отметка `note_inbound` ниже;
        #   - всё, что вызвали МЫ САМИ (`is_own`): эхо нашей же реплики под
        #     `outgoing_message_api` и статусы доставки наших сообщений. Иначе ночной дожим
        #     по старым лидам вечно освежал бы «доказательство» на канале, который в это
        #     время не принимает входящие вообще.
        if not is_incoming_user_message(raw) and not is_own(str(raw.get("id", ""))):
            from app.core import channel_heartbeat as _hb
            _service_orch = _wappi_orchestrators.get(str(raw.get("profile_id", "")))
            await _hb.note_service_event(getattr(getattr(_service_orch, "bot", None), "id", ""))

        # Статус доставки/прочтения нашего исходящего → обновляем галочку в панели.
        if is_delivery_status(raw):
            provider_msg_id, status = parse_delivery_status(raw)
            if provider_msg_id and status:
                try:
                    await get_conversation_store().mark_message_status(
                        provider_msg_id=provider_msg_id, status=status)
                except Exception:  # noqa: BLE001
                    log.warning("delivery-status update failed", exc_info=True)
            continue

        if settings.capture_manager_echo and is_outgoing_echo(raw):
            try:
                await _handle_manager_echo(raw)
            except Exception:  # noqa: BLE001
                log.warning("manager echo capture failed", exc_info=True)
            continue

        if not is_incoming_user_message(raw):
            continue

        profile_id = str(raw.get("profile_id", ""))
        orchestrator = _wappi_orchestrators.get(profile_id)
        if orchestrator is None:
            observ.note_wappi_event("unknown_profile")
            log.warning("Wappi-событие без сопоставленного бота (profile_id=%s)", profile_id)
            continue

        from app.core.kg_dialogue import declared
        managed = declared(orchestrator.channel, raw.get('chatId') or raw.get('from') or '')
        inbox_row = inbox_rows.get(idx) if inbox_rows is not None else None
        if inbox_rows is not None and not managed:
            # Дедуп при ON — только уникальный индекс inbox; `_seen_before` не участвует.
            if inbox_row is wappi_inbox.DUPLICATE:
                observ.note_wappi_event("duplicate")
                continue
            if not wappi_inbox.event_id(raw):
                observ.note_wappi_event("no_id")
        elif not managed and _seen_before(str(raw.get("id", ""))):
            observ.note_wappi_event("duplicate")
            continue  # Managed routes use durable per-route identity and body conflict detection.

        observ.note_inbound()
        # Отметка живости КОНКРЕТНОГО канала: агрегат выше не показывает смерть части.
        from app.core import channel_heartbeat
        await channel_heartbeat.note_inbound(getattr(orchestrator.bot, "id", "") or "")
        try:
            msg = await orchestrator.channel.parse(raw)
            await orchestrator.handle(msg)
        except BaseException as exc:
            observ.note_wappi_event("error")   # ответ вебхука и проброс — как раньше
            if inbox_row is not None:
                await wappi_inbox.finish(inbox_row, "error", type(exc).__name__)
            raise
        if inbox_row is not None:
            await wappi_inbox.finish(inbox_row, "dispatched")
        # Managed-маршрут (kg) дедуплицирует сам и в своём хранилище: «handled» тут соврал бы
        # про повторы, поэтому он учитывается отдельно.
        observ.note_wappi_event("managed" if managed else "handled")
        handled += 1

    return {"ok": True, "handled": handled}
