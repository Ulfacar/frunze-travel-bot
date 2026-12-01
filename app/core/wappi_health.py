"""Детерминированный сторож каналов: спрашиваем Wappi, а не гадаем по тишине.

Сторож тишины (`channel_heartbeat.py`) неустраним по природе: молчащий живой канал и
мёртвый канал по длительности молчания неразличимы. Честная симуляция на 21 сутках
показала 2.5 ложных инцидента в сутки даже на смягчённых порогах 180/420.

А Wappi отвечает точно: `GET /api/sync/get/status` отдаёт `authorized` и `app_status`.
В поле `logouted_at` визового профиля стоит 03.08 09:06 — ровно та авария, которую мы
тогда 12 часов не замечали. Вопрос «авторизован ли профиль» надо задавать, а не выводить.

Два повода для тревоги:
  A. разлогин — `authorized != true` или `app_status != "open"`;
  B. подписка Wappi кончается — `payment_expired_at` ближе порога. Отвалившаяся подписка
     убивает канал молча, это уже было с TourVisor 06.07.

Сторож тишины остаётся предохранителем на 12 часов: статус Wappi не покрывает случай
«профиль жив, но вебхук до нас не доходит».

ТЗ и гейт: `docs/task-wappi-health-v3.md`, `tests/test_wappi_health.py`.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from app.config import settings
from app.core import flags

log = logging.getLogger("wappi_health")

_state: dict[str, float] = {}
_memory_counters: dict[str, tuple] = {}
_STATE_KEY = "wh:alert_state"
_STATE_TTL = 14 * 24 * 3600


def parse_wappi_time(value) -> float | None:
    """Разобрать время из ответа Wappi. Мусор и пустота → None, без исключений.

    Форматы с прода различаются в одном ответе: `payment_expired_at` приходит с `Z`,
    остальные поля — со смещением `+03:00`.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _name(bot_id: str) -> str:
    try:
        from app.core.bots import registry
        bot = next((b for b in registry.all() if b.id == bot_id), None)
        if bot and (bot.manager_name or bot.title):
            return f" ({bot.manager_name or bot.title})"
    except Exception:  # noqa: BLE001 — алерт важнее красивого имени
        pass
    return ""


def classify_gap(counter_now, counter_prev, our_inbound_moved: bool, *,
                 service_event_moved: bool = False,
                 incoming_subscribed: bool = True) -> str:
    """Почему по каналу тихо: «webhook» | «no_traffic» | «» (не знаем).

    Различие видно из того же ответа Wappi, что мы и так читаем. 08.08 уведомление по
    каналу Айсины советовало «проверь QR и вебхук», хотя и авторизация, и вебхук были
    в порядке: на номер просто перестали писать. Счётчик Wappi вырос за 19 часов на 9 —
    значит сообщения не терялись по дороге, их не было. Совет уводил в сторону.

    26.09 тот же вывод оказался ложным уже на выросшем счётчике: `message_count` в ответе
    Wappi ОДИН на всё — разбивки по направлению в этом ответе нет ни в каком поле, —
    а в подписке профиля стоят `outgoing_message_phone` и `outgoing_message_api`
    (`webhook_types`, проверено на всех трёх живых профилях). Менеджер дописал в диалог —
    счётчик вырос, клиентских входящих нет, и сторож обвинил наш вебхук по живому каналу
    (getvisa, тишина 21 ч, через три минуты после тревоги прошло клиентское входящее).

    `service_event_moved` — доказательство обратного, и прямое: после последнего
    клиентского входящего до нашего `/webhook/wappi` дошло служебное событие по этому же
    профилю (статус доставки, эхо ответа менеджера). Труба жива, адрес верен — значит
    повод тот же, что у `no_traffic`: клиентов нет.

    `incoming_subscribed` закрывает дыру, которую доказательство открывает: если из
    подписки профиля пропал сам тип `incoming_message`, Wappi клиентские сообщения нам и
    не пошлёт — это настоящая поломка, и статусы доставки её маскировать не имеют права.
    """
    if our_inbound_moved:
        return ""                       # до нас доходит — диагностировать нечего
    if counter_now is None or counter_prev is None:
        return ""                       # нет данных — молчим о причине, а не выдумываем
    if counter_now <= counter_prev:
        return "no_traffic"
    if service_event_moved and incoming_subscribed:
        return "no_traffic"
    return "webhook"


def incoming_subscribed(status) -> bool:
    """Подписан ли профиль на клиентские входящие — по `webhook_types` из ответа Wappi.

    Поле живое: 26.09 у всех трёх профилей в нём лежит
    `[delivery_status, incoming_message, authorization_status, outgoing_message_phone,
    outgoing_message_api]`.

    Нет поля или Wappi не ответил → **False**, то есть fail-closed. Это не «профиль
    отписан», это «подтвердить не смогли», и такой ответ не должен работать пропуском для
    глушилки: цена ошибки здесь несимметрична. Лишнее уведомление по живому каналу читают
    и морщатся, а промолчавший сторож стоил нам 12 часов 03.08 и шести дней 17-22.09.
    """
    if not isinstance(status, dict):
        return False
    types = status.get("webhook_types")
    if not isinstance(types, (list, tuple)) or not types:
        return False
    return "incoming_message" in {str(item) for item in types}


# Типы вебхуков, без которых канал работает наполовину. Новый профиль Wappi по умолчанию
# подписан только на первые три: 01.12.2026 у всех четырёх профилей нового аккаунта не было
# `outgoing_message_*` — ответы менеджеров с телефона до нас не доходили, перехват не
# срабатывал, бот отвечал поверх менеджера, а сторож молчал: он смотрел только на входящие.
REQUIRED_WH_TYPES = ("authorization_status", "incoming_message", "delivery_status",
                     "outgoing_message_phone", "outgoing_message_api")
_WH_CONSEQUENCE = {
    "incoming_message": "сообщения клиентов до бота не доходят",
    "outgoing_message_phone": "ответы менеджера с телефона не видны — бот не замолкает",
    "outgoing_message_api": "ответы менеджера через Битрикс не видны — бот не замолкает",
    "delivery_status": "не видно, доставлены ли ответы",
    "authorization_status": "о разлогине узнаём только опросом сторожа, не событием",
}


def missing_webhook_types(status) -> list[str] | None:
    """Каких нужных типов нет в `webhook_types`. None — поля нет, судить не о чем."""
    if not isinstance(status, dict):
        return None
    types = status.get("webhook_types")
    if not isinstance(types, (list, tuple)):
        return None
    have = {str(item) for item in types}
    return [t for t in REQUIRED_WH_TYPES if t not in have]


def _webhooks_text(bot_id: str, missing: list[str]) -> str:
    lines = "\n".join(f"• {t} — {_WH_CONSEQUENCE[t]}" for t in missing)
    return (f"🟠 Канал {bot_id}{_name(bot_id)}: в Wappi не включены типы вебхуков:\n{lines}\n"
            f"Включить в профиле Wappi (раздел вебхуков) или через API "
            f"`/api/webhook/types/set` — все пять.")


def _logout_text(bot_id: str, status: dict, *, reminder: bool = False) -> str:
    """Совет обязан соответствовать причине.

    07.08 на `app_status: connecting` бот написал «отвалился, нужно заново отсканировать
    QR», хотя профиль был АВТОРИЗОВАН и просто переподключался. Сканировать было незачем.
    QR помогает ровно в одном случае — когда профиль не авторизован.
    """
    channel = f"{bot_id}{_name(bot_id)}"
    if not status.get("authorized"):
        if reminder:
            return (f"🔁 Напоминаю: канал {channel} так и не авторизован.\n"
                    f"Сообщения клиентов до нас не доходят.")
        return (f"🔴 Канал {channel} не авторизован — сообщения клиентов до нас не доходят.\n"
                f"Нужно заново отсканировать QR в профиле Wappi.")

    state = status.get("app_status")
    if reminder:
        return (f"🔁 Напоминаю: канал {channel} так и не поднялся — приложение всё ещё "
                f"в состоянии «{state}».")
    return (f"🔴 Канал {channel}: приложение в состоянии «{state}» — связь с WhatsApp "
            f"не восстановилась за 15 минут.\nПрофиль при этом авторизован, QR сканировать "
            f"НЕ нужно: он сам переподключается. Если состояние не уйдёт, пишем в Wappi.")


def _payment_text(bot_id: str, expires_at: float, now: float) -> str:
    when = datetime.fromtimestamp(expires_at, timezone.utc).strftime("%d.%m")
    days = int((expires_at - now) // 86400)
    tail = f"через {days} дн. ({when})" if days > 0 else f"уже истекла ({when})"
    return (f"🟡 Подписка Wappi по каналу {bot_id}{_name(bot_id)} {tail}.\n"
            f"Когда она кончится, канал умрёт молча — продлить заранее.")


class Alert(tuple):
    """`(bot_id, текст)` плюс повод, по которому тревога поднята.

    Кортеж из двух элементов намеренно: старые распаковки `for bot_id, text in alerts`
    и гейт 07.08 продолжают работать дословно. Повод нужен снаружи, чтобы уведомление
    заказчику шло по щадящему ритму отдельно для разлогина и отдельно для подписки —
    без него все поводы делили бы одну защёлку.
    """

    def __new__(cls, bot_id: str, text: str, reason: str = ""):
        obj = super().__new__(cls, (bot_id, text))
        obj._reason = reason                        # noqa: SLF001 — своё же поле
        return obj

    @property
    def reason(self) -> str:
        return getattr(self, "_reason", "")

    @property
    def key(self) -> str:
        """Идентификатор повода для щадящего ритма: `logout:frunze_tours`."""
        return f"{self.reason}:{self[0]}" if self.reason else ""


def decide(now: float, statuses: dict[str, dict | None], state: dict, cfg, *,
           webhooks_check: bool | None = None) -> list[tuple[str, str]]:
    """Чистое решение: по каким каналам бить тревогу. Мутирует state.

    `statuses`: bot_id → ответ Wappi, либо None, если запрос не удался. None — молчим:
    тревога, вызванная нашей же сетевой ошибкой, обесценила бы все остальные.
    """
    if not getattr(cfg, "wappi_health_enabled", True):
        return []

    cooldown = getattr(cfg, "wappi_health_cooldown_minutes", 360) * 60
    warn_ahead = getattr(cfg, "wappi_payment_warn_days", 5) * 86400
    # Сколько нездоровых проб ПОДРЯД считаем аварией. 07.08 профиль getvisa провалился
    # на одной пробе и переавторизовался сам через 34 секунды; `authorized_at` у всех
    # профилей меняется по нескольку раз в сутки, то есть короткие провалы — штатное
    # поведение Wappi. Настоящий разлогин держится часами (03.08 — двенадцать).
    confirm = max(1, int(getattr(cfg, "wappi_health_confirm_ticks", 1)))
    # Грация на переподключение. Wappi отвечает `authorized=true`, но `app_status` моргает
    # `connecting`/`close` — это состояние СОЕДИНЕНИЯ приложения, а не потеря авторизации,
    # и QR в этом случае советовать нельзя. Флаг OFF → поведение прежнее.
    grace_on = bool(getattr(cfg, "wappi_connecting_grace_enabled", False))
    grace = float(getattr(cfg, "wappi_connecting_grace_minutes", 0)) * 60
    if webhooks_check is None:
        webhooks_check = bool(getattr(cfg, "wappi_webhook_types_check_enabled", False))
    alerts: list[tuple[str, str]] = []

    for bot_id, status in sorted(statuses.items()):
        if not isinstance(status, dict):
            continue

        reasons: dict[str, str] = {}
        # Поводы, о которых в этом ответе судить нельзя: защёлку по ним не снимаем, иначе
        # ответ без `webhook_types` между двумя неполными дал бы повтор в обход кулдауна.
        undecided: set[str] = set()
        streak_key = f"streak:{bot_id}"
        since_key = f"since:{bot_id}"
        ok_key = f"ok:{bot_id}"
        if not status.get("authorized") or str(status.get("app_status") or "") != "open":
            streak = state.get(streak_key, 0) + 1
            state[streak_key] = streak
            state.pop(ok_key, None)         # серия здоровых проб прервалась
            since = float(state.setdefault(since_key, now))
            # Авторизация жива → это переподключение: ждём грацию, прежде чем будить людей.
            # Слетевшая авторизация (`authorized=false`) грации не получает: вот это и есть
            # разлогин, ради которого сторож существует.
            reconnecting = (grace_on and bool(status.get("authorized"))
                            and now - since < grace)
            if streak >= confirm and not reconnecting:
                reasons["logout"] = _logout_text(
                    bot_id, status, reminder=state.get(f"logout:{bot_id}") is not None)
        else:
            state.pop(streak_key, None)     # одна здоровая проба обнуляет счётчик
            # А вот окно грации одна проба НЕ снимает, и это не симметрия ради симметрии.
            # 27.09 в середине 64-минутной серии у frunze_tours одна проба вышла здоровой
            # (12:47), а в 12:55 канал упал снова. Снимай окно по одной пробе — и канал,
            # моргающий чаще раза в грацию, не дождётся тревоги НИКОГДА: отсчёт каждый раз
            # начинался бы заново. Поэтому «вернулся» = `confirm` здоровых проб подряд,
            # той же мерой, какой мы признаём аварию.
            if since_key in state:          # счётчик ведём только внутри инцидента
                healthy_streak = int(state.get(ok_key, 0)) + 1
                state[ok_key] = healthy_streak
                if healthy_streak >= confirm:
                    state.pop(since_key, None)
                    state.pop(ok_key, None)
        expires_at = parse_wappi_time(status.get("payment_expired_at"))
        if expires_at is not None and expires_at - now <= warn_ahead:
            reasons["payment"] = _payment_text(bot_id, expires_at, now)
        if webhooks_check:
            missing = missing_webhook_types(status)
            if missing:
                reasons["webhooks"] = _webhooks_text(bot_id, missing)
            elif missing is None:
                undecided.add("webhooks")

        # Поводы независимы: защёлка на разлогин не смеет заглушить подписку, иначе
        # про второй повод мы узнаем постфактум.
        for reason in ("logout", "payment", "webhooks"):
            key = f"{reason}:{bot_id}"
            if reason not in reasons:
                if reason not in undecided:
                    state.pop(key, None)      # повода нет → защёлка снимается
                continue
            last_alert = state.get(key)
            if last_alert and now - last_alert < cooldown:
                continue
            state[key] = now
            alerts.append(Alert(bot_id, reasons[reason], reason))

    return alerts


def open_incidents_from_state(state: dict) -> set[str]:
    """Каналы с открытой защёлкой разлогина — про них уже сказано.

    Счётчики проб (`streak:`) и предупреждения о подписке (`payment:`) сюда не входят:
    первое ещё не тревога, второе — не повод глушить сторожа тишины.
    """
    return {key.split(":", 1)[1] for key in state
            if key.startswith("logout:") and key.split(":", 1)[1]}


def profile_health(status) -> bool | None:
    """Здоров ли профиль по мнению самого Wappi. `None` — статус не прочитан.

    Тот же критерий, по которому `decide` поднимает повод «logout»: авторизован и
    приложение в состоянии `open`. Отдельной функцией — чтобы сторож тишины советовал
    QR только тогда, когда QR действительно при чём (01.09 он посоветовал его по живому
    каналу, потому что этого факта в тексте алерта не было).
    """
    if not isinstance(status, dict):
        return None
    return bool(status.get("authorized")) and str(status.get("app_status") or "") == "open"


RECONNECTING = "reconnecting"


def profile_condition(status) -> str | None:
    """Состояние профиля словом: `ok` / `reconnecting` / `logged_out`, либо None.

    Отличается от `profile_health` тем, что различает ДВЕ разные беды вместо одной.
    27.09.2026 серия `app_status=connecting` держалась 64 минуты при `authorized=true`, и
    канал `frunze_tours_sezim` в эти же минуты принимал от клиентов голосовые и документы —
    то есть переподключение приложения и потеря авторизации выглядят одинаково «нездорово»,
    а лечатся по-разному: QR нужен только во втором случае.
    """
    if not isinstance(status, dict):
        return None
    authorized = status.get("authorized")
    if not isinstance(authorized, bool):
        # Строка "false" истинна в Python, и на ней разлогин превратился бы в
        # «переподключается», а совет — в «QR не нужен» (находка финального аудита 29.09).
        # Чужой формат — повод молчать, а не делать вывод о чужом канале.
        return None
    if not authorized:
        return "logged_out"
    app_status = str(status.get("app_status") or "")
    if not app_status:
        return None          # поля нет — это мусорный ответ, а не «переподключается»
    return "ok" if app_status == "open" else RECONNECTING


async def diagnoses() -> dict[str, str]:
    """Почему по каждому каналу тихо — для текста алерта сторожа тишины."""
    return (await diagnoses_and_health())[0]


async def diagnoses_and_health() -> tuple[dict[str, str], dict[str, bool | str]]:
    """Диагноз тишины и здоровье профиля — из ОДНОГО ответа Wappi, за один проход.

    Снимок счётчика Wappi храним между тиками и сравниваем заодно с нашей отметкой
    последнего входящего: выросло у них, но не у нас — теряется по дороге; не выросло
    нигде — на номер просто не пишут.

    Здоровье возвращаем отдельным словарём: канала в нём нет, если статус не прочитан, —
    «не знаю» и «нездоров» это разные вещи, и путать их в совете нельзя.
    """
    out: dict[str, str] = {}
    health: dict[str, bool] = {}
    try:
        from app.core import bots, channel_heartbeat
        registry = bots.registry
        last_seen = await channel_heartbeat._load_last_seen()
        # Доказательство живости вебхука. Пока флаг OFF, вердикт остаётся прежним, но
        # расхождение пишется в лог: так видно на настоящем трафике, сколько ложных
        # «webhook» снимет тумблер, — не подменяя поведение до решения.
        proof_on = await flags.get_flag("silence_webhook_proof_enabled",
                                        settings.silence_webhook_proof_enabled)
        advice_on = await flags.get_flag("wappi_reconnecting_advice_enabled",
                                         settings.wappi_reconnecting_advice_enabled)
        service_seen = await channel_heartbeat.last_service_events()
        for bot in registry.all():
            if not bot.wappi_profile_id:
                continue
            status = await fetch_status(bot.wappi_profile_id)
            verdict_health = profile_health(status)
            if verdict_health is not None:
                health[bot.id] = verdict_health
                # «Переподключается» — это не «разлогинен»: советовать QR тут не за что.
                # Отдаём третьим значением, а не False, чтобы совет мог сказать правду.
                if advice_on and profile_condition(status) == RECONNECTING:
                    health[bot.id] = RECONNECTING
            counter = status.get("message_count") if isinstance(status, dict) else None
            base_counter, base_seen = await _counter_snapshot(bot.id)
            our_seen = last_seen.get(bot.id)

            # Точка отсчёта привязана к МОМЕНТУ ПОСЛЕДНЕГО ВХОДЯЩЕГО, а не к прошлому тику.
            # Иначе на 12-часовом простое мы сравнивали бы счётчик за последние 5 минут и
            # почти всегда видели «ноль прироста» — то есть диагноз был бы ни о чём.
            moved = bool(our_seen and (base_seen is None or our_seen > base_seen))
            if moved or base_counter is None:
                await _remember_counter(bot.id, counter, our_seen)

            # Точка отсчёта для доказательства — та же, что и у счётчика: последнее
            # клиентское входящее. Служебное событие ПОСЛЕ него и есть свидетельство,
            # что от Wappi до нас всё доезжает.
            reference = our_seen or base_seen
            service_at = service_seen.get(bot.id)
            service_moved = bool(service_at and reference and service_at > reference)

            verdict = classify_gap(counter, base_counter, moved)
            honest = classify_gap(counter, base_counter, moved,
                                  service_event_moved=service_moved,
                                  incoming_subscribed=incoming_subscribed(status))
            if honest != verdict:
                log.warning("диагноз %s: %s → %s (служебное событие дошло, вебхук жив); "
                            "тумблер silence_webhook_proof_enabled=%s",
                            bot.id, verdict or "неизвестен", honest or "неизвестен", proof_on)
            if proof_on:
                verdict = honest
            if verdict:
                out[bot.id] = verdict
    except Exception:  # noqa: BLE001 — без диагноза алерт уйдёт с нейтральным текстом
        log.warning("диагноз каналов не собран", exc_info=True)
    return out, health


async def _counter_snapshot(bot_id: str) -> tuple[int | None, float | None]:
    if settings.state_backend != "redis":
        return _memory_counters.get(bot_id, (None, None))
    try:
        from app.core.stt_metrics import _redis
        raw = await _redis().get(f"wh:msgcount:{bot_id}")
        if raw:
            counter, seen = json.loads(raw)
            return (int(counter) if counter is not None else None,
                    float(seen) if seen else None)
    except Exception:  # noqa: BLE001
        pass
    return (None, None)


async def _remember_counter(bot_id: str, counter, last_seen) -> None:
    _memory_counters[bot_id] = (counter, last_seen)
    if settings.state_backend != "redis":
        return
    try:
        from app.core.stt_metrics import _redis
        await _redis().set(f"wh:msgcount:{bot_id}",
                           json.dumps([counter, last_seen]), ex=_STATE_TTL)
    except Exception:  # noqa: BLE001
        return


async def open_incidents() -> set[str]:
    """То же, но из хранилища — чтобы сторож тишины не дублировал уже сказанное."""
    try:
        return open_incidents_from_state(await _state_load())
    except Exception:  # noqa: BLE001 — в худшем случае получим лишнее сообщение, не тишину
        return set()


async def fetch_status(profile_id: str) -> dict | None:
    """Статус профиля у Wappi. Любой сбой → None (сторож молчит, а не выдумывает)."""
    if not profile_id or not settings.wappi_token or not settings.wappi_base_url:
        return None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=settings.wappi_health_timeout_seconds) as client:
            resp = await client.get(
                f"{settings.wappi_base_url}/api/sync/get/status",
                params={"profile_id": profile_id},
                # Токен только в заголовке и никогда в лог.
                headers={"Authorization": settings.wappi_token},
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception:  # noqa: BLE001 — недоступность Wappi не повод для тревоги
        log.warning("статус профиля не прочитан (profile=%s)", profile_id)
        return None
    return payload if isinstance(payload, dict) else None


async def _state_load() -> dict:
    if settings.state_backend != "redis":
        return dict(_state)
    try:
        from app.core.stt_metrics import _redis
        raw = await _redis().get(_STATE_KEY)
        if raw:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return {str(k): float(v) for k, v in loaded.items()}
    except Exception:  # noqa: BLE001
        log.warning("защёлка не прочитана, беру из памяти", exc_info=True)
    return dict(_state)


async def _state_save(state: dict) -> None:
    _state.clear()
    _state.update(state)
    if settings.state_backend != "redis":
        return
    try:
        from app.core.stt_metrics import _redis
        await _redis().set(_STATE_KEY, json.dumps(state), ex=_STATE_TTL)
    except Exception:  # noqa: BLE001
        return


async def run() -> None:
    """Джоба планировщика: спросить статус каждого профиля и позвать владельца."""
    if not await flags.get_flag("wappi_health_enabled", settings.wappi_health_enabled):
        return

    from app.core.bots import registry
    profiles = {bot.id: bot.wappi_profile_id for bot in registry.all() if bot.wappi_profile_id}
    if not profiles:
        return

    statuses: dict[str, dict | None] = {}
    for bot_id, profile_id in profiles.items():
        status = await fetch_status(profile_id)
        statuses[bot_id] = status
        # Пишем КАЖДУЮ нездоровую пробу, даже ту, что не дошла до тревоги: иначе разбирать
        # короткие провалы можно только по скриншоту из Telegram. Токена и телефона тут нет.
        if isinstance(status, dict) and (not status.get("authorized")
                                         or str(status.get("app_status") or "") != "open"):
            log.warning("проба нездорова: %s authorized=%s app_status=%s authorized_at=%s",
                        bot_id, status.get("authorized"), status.get("app_status"),
                        status.get("authorized_at"))

    state = await _state_load()
    webhooks_check = await flags.get_flag("wappi_webhook_types_check_enabled",
                                          settings.wappi_webhook_types_check_enabled)
    alerts = decide(time.time(), statuses, state, settings, webhooks_check=webhooks_check)
    await _state_save(state)
    if not alerts:
        return

    from app.core import ops_alert
    for alert in alerts:
        bot_id, text = alert
        log.error("WAPPI UNHEALTHY: %s", bot_id)
        # Ключ повода — чтобы заказчик получал повторы по щадящему ритму, а не наравне
        # с владельцем: разлогин держится сутками, и без ключа это 16 сообщений на событие.
        await ops_alert.send(text, key=getattr(alert, "key", ""))
