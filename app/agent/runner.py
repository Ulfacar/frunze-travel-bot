"""Агентный цикл: LLM ведёт диалог и вызывает инструменты воронки.

Универсальный `run_turn(state, user_text, spec)` переиспользуется всеми воронками —
без копирования цикла. Конкретика воронки (промпт, набор инструментов, исполнитель
инструментов) живёт в `FunnelSpec`. История диалога — в `DialogState.history`
(внутренний формат сообщений совместим с прежним агентным циклом).
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import httpx

from app.agent.llm import client
from app.agent.prompts.common import DOZHIM_AND_PRICE_FORK
from app.agent.prompts.tickets import SYSTEM as TICKETS_SYSTEM
from app.agent.prompts.tours import SYSTEM as TOURS_SYSTEM, system_for_manager as tours_system_for_manager
from app.agent.prompts.visa import SYSTEM as VISA_SYSTEM
from app.agent.prompts.kg_entry import SYSTEM as KG_ENTRY_SYSTEM
from app.agent.routing import choose_model, should_escalate_tours_input
from app.agent.tools import tools_for
from app.agent.validator import validate_reply
from app.config import settings
from app.core import budget, flags, observ, tours_health
from app.core.branding import GETVISA_OFFICE_ADDRESS, PRICE_DISCLAIMER
from app.core.state import DialogState
from app.core.visa_pricing import mentions_usa, self_visa_reply, visa_price_reply
from app.funnels.visa import score_visa, visa_category
from app.integrations.crm import get_crm
from app.integrations.tourvisor.client import (
    MAX_ADULTS, TourVisorClient, TourVisorError, _parse_tourists)
from app.core.lang import looks_english

logger = logging.getLogger("agent.runner")

MAX_TOOL_ITERATIONS = 6
_tourvisor = TourVisorClient()

ToolExec = Callable[[str, dict, DialogState, object], Awaitable[str]]


def _windowed_history(history: list[dict], max_n: int) -> list[dict]:
    """Return a safe history tail that starts at a user text boundary."""
    if max_n <= 0 or len(history) <= max_n:
        return history

    bounds = [
        i for i, message in enumerate(history)
        if message.get("role") == "user" and isinstance(message.get("content"), str)
    ]
    if not bounds:
        return history

    target = len(history) - max_n
    later = [i for i in bounds if i >= target]
    start = later[0] if later else bounds[-1]
    return history[start:]


def _qual_context_message(qual: dict) -> dict | None:
    """Compact known qualification facts as a separate user message."""
    parts = [f"{key}={value}" for key, value in (qual or {}).items() if value]
    if not parts:
        return None
    return {
        "role": "user",
        "content": "[Уже известно от клиента: " + ", ".join(parts) + "]",
    }


def _ad_context_message(referral: dict) -> dict | None:
    """Рекламный контекст (Click-to-WhatsApp Ads) отдельным user-сообщением.

    Клиент пришёл по объявлению — не спрашиваем с нуля «что вас интересует», а
    подтверждаем оффер. Подмешивается на каждый ход (в state.history не пишется)."""
    if not referral:
        return None
    offer = " — ".join(p for p in (referral.get("headline"), referral.get("body")) if p).strip()
    if not offer:
        return None
    return {
        "role": "user",
        "content": (f"[Клиент пришёл по рекламе: «{offer[:300]}». Учитывай это: не спрашивай "
                    f"с нуля, что его интересует — подтверди контекст объявления и веди к деталям.]"),
    }


# Кыргызстан UTC+6, без перехода на летнее время (как в followup.py / budget.py).
_BISHKEK_OFFSET = timedelta(hours=6)
_RU_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def _date_context_message(now: datetime | None = None) -> dict:
    """Текущая дата (Бишкек) отдельным user-сообщением на каждый ход.

    Без неё модель не знает «какое сегодня» и угадывает месяц/год — на живых
    диалогах угадывала февраль/январь вместо июля (слив доверия клиента).
    В state.history не пишется — только подмешивается в prefix."""
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    local = base.astimezone(timezone.utc) + _BISHKEK_OFFSET
    stamp = f"{local:%d.%m.%Y}, {_RU_WEEKDAYS[local.weekday()]}"
    return {
        "role": "user",
        "content": (f"[Служебная заметка: сегодня {stamp} (время Бишкека). Отсчитывай все "
                    f"относительные даты («этот месяц», «через неделю», «в начале месяца») "
                    f"от сегодняшней. НИКОГДА не угадывай текущий месяц или год.]"),
    }


def _language_context_message(history: list[dict]) -> dict | None:
    """Заметка «клиент пишет по-английски» на конкретный ход — или None.

    Правило языка есть в системном промпте с 06.07, но сам промпт и персона написаны
    по-русски, и модель уезжала в русский: замер 19.08.2026 — 18 русских ответов на 21
    английское сообщение за месяц. Лекарство то же, что от угаданной даты и воскресной
    записи: не строка в общем промпте, а служебная заметка рядом с текущим ходом.

    Смотрим ТОЛЬКО на последнюю реплику клиента: перешёл на русский — заметка исчезает,
    и бот не залипает на английском.
    """
    last_client = next((h.get("content") for h in reversed(history)
                        if h.get("role") == "user" and isinstance(h.get("content"), str)), "")
    if not looks_english(last_client):
        return None
    return {
        "role": "user",
        "content": ("[Служебная заметка: клиент пишет по-английски (English). Ответь на этот "
                    "ход ПО-АНГЛИЙСКИ, сохраняя ту же персону и правила. Вернётся к русскому "
                    "или кыргызскому — снова отвечай на его языке.]"),
    }


def _schedule_context_message(bot_id: str, now: datetime | None = None) -> dict | None:
    """График приёма отдельным служебным сообщением — рядом с датой, на каждый ход.

    06.08 бот записал клиента на консультацию в воскресенье вечером, хотя по визам
    пн–сб до 19:00. График лежал в знаниях строкой, и что из неё следует, решала модель:
    в ночь на 07.08 она отвечала правильно, а сутками раньше — нет. С датой была ровно
    та же болезнь и то же лекарство (см. `_date_context_message`).
    """
    if not bot_id:
        return None
    try:
        from app.core.schedule import schedule_note
        base = now or datetime.now(timezone.utc)
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        local = base.astimezone(timezone.utc) + _BISHKEK_OFFSET
        return {"role": "user", "content": schedule_note(bot_id, local)}
    except Exception:  # noqa: BLE001 — без заметки ответим как раньше, но ответим
        return None


# --- экран служебных заметок ---------------------------------------------------------
# Заметки (дата, график, язык, реклама, квалификация) идут в ход с ролью `user` — модель
# видит их как реплики клиента. Пока клиент пишет по делу, это безвредно: его сообщение
# содержательнее. Но на пустом ходе («Спасибо», «Хорошо», картинка) самым осмысленным
# текстом в окне оказывается заметка — и модель отвечает НА НЕЁ, вслух пересказывая
# служебную кухню. Замер по проду: 9 таких реплик с 11.07.2026, 6 из них на канале Сезим.
#
# Лечим не переносом в system (там стоит кэш `cache_control: ephemeral`, а заметки меняются
# каждый ход — кэш ломался бы на каждом запросе и счёт за LLM вырос бы), а двумя дешёвыми
# приёмами прямо в ленте сообщений:
#   1. все заметки схлопываются в ОДНО сообщение с явной рамкой «это не речь клиента»;
#   2. сразу за ним ставится ответ ассистента — заметки оказываются «уже отвеченными»,
#      и ожидающей реакции остаётся только настоящая реплика клиента.
_SHIELD_HEADER = (
    "[СЛУЖЕБНЫЙ КОНТЕКСТ — НЕ СООБЩЕНИЕ КЛИЕНТА. Клиент этого текста не видел и не писал. "
    "Никогда не отвечай на него, не пересказывай его, не подтверждай его получение и не "
    "упоминай в разговоре сам факт заметок. Просто используй как справку:]"
)
_SHIELD_ACK = "Понял, это служебная справка. Отвечаю только клиенту и вслух её не упоминаю."


USA_BUSINESS_NOTE = (
    "[Прайс, уточнение к США: сопровождение туристической визы 250$, деловой поездки "
    "600$; консульский сбор 185$ с человека отдельно. Называй только если клиент "
    "спрашивает цену по США.]"
)


def _shielded_prefix(notes: list[dict]) -> list[dict]:
    """Схлопнуть служебные заметки в один ход и закрыть их ответом ассистента."""
    if not notes:
        return []
    body = "\n".join(str(n.get("content") or "") for n in notes)
    return [
        {"role": "user", "content": f"{_SHIELD_HEADER}\n{body}"},
        {"role": "assistant", "content": _SHIELD_ACK},
    ]


@dataclass
class FunnelSpec:
    """Описание воронки для агентного цикла."""
    name: str
    system: str
    tools: list[dict]
    exec_tool: ToolExec
    # Свой компактный рендер известных фактов вместо тотального дампа анкеты. Нужен
    # воронкам с большим числом слотов: `_qual_context_message` кладёт в промпт КАЖДОЕ
    # непустое поле на каждом ходу, и на шестидесяти слотах это и дорого, и шумно.
    qual_context: object | None = None
    # Дополнительный профиль валидатора сверх имени воронки (см. validate_reply).
    validator_profile: str | None = None


async def _kb_context_message(state: DialogState, user_text: str) -> dict | None:
    """Положить куски базы в ход, не дожидаясь, пока модель сама позовёт инструмент.

    На боевой конфигурации 23.10 модель не позвала поиск ни на одном из четырёх
    проверочных вопросов: инструмент зарегистрирован, схема верна, флаг включён, а
    _kb_calls оставался пустым — ей удобнее записать факты и ответить из системного
    промпта. Для нас это худший исход: клиент получает сочинение вместо подписанного
    человеком факта, что владелец прямо запретил. Поэтому решение идти в базу
    принимает код, а инструмент остаётся для уточняющих поисков внутри хода.

    Кладём в messages, а не в system: system кэшируется, и меняющийся кусок ломал бы
    кэш на каждом ходу (та же причина записана выше про контекст анкеты).
    """
    from app.agent.entry_guards import looks_like_base_question

    if not looks_like_base_question(user_text):
        return None
    kg = _kg(state)
    found = await _kg_entry_knowledge(kg, state, user_text)
    if not found or found == HANDOVER_INSTRUCTION:
        return None
    return {"role": "user", "content": found}


async def run_turn(state: DialogState, user_text: str, spec: FunnelSpec) -> str | None:
    """Обработать один ход клиента через LLM-агента (общий цикл для всех воронок)."""
    if state.intercepted:
        return None  # менеджер перехватил диалог — бот молчит
    state.history.append({"role": "user", "content": user_text})
    crm = get_crm()
    escalated = spec.name == "tours" and should_escalate_tours_input(user_text)
    system_prompt = spec.system
    if await flags.get_flag("dozhim_enabled", settings.dozhim_enabled):
        system_prompt = spec.system + "\n\n" + DOZHIM_AND_PRICE_FORK
    # Флаг читаем один раз на ход, а не на каждой итерации инструментов.
    # Per-bot ключ `service_notes_shield_enabled:<bot_id>` поверх общего. До 01.12.2026
    # читался только общий ключ, и ключ `:frunze_tours`, выставленный на проде, не
    # действовал. Остальным ботам экран включает общий ключ или их собственный.
    shield_notes = await flags.get_bot_flag("service_notes_shield_enabled", state.bot_id,
                                            settings.service_notes_shield_enabled)
    kb_note_done = False
    # Прайс в системном промпте знает по США только 250$. Правим заметкой, а не
    # промптом: system кэшируется, и текст, зависящий от флага, ломал бы кэш.
    # Только когда США уже звучали в разговоре: иначе заметка ехала бы в каждый
    # визовый ход и оплачивалась токенами впустую.
    usa_business_note = (
        spec.name == "visa" and spec.validator_profile is None
        and mentions_usa(" ".join(str(m.get("content")) for m in state.history[-8:]
                                  if isinstance(m.get("content"), str)))
        and await flags.get_flag("visa_usa_business_price_enabled",
                                 settings.visa_usa_business_price_enabled))

    for _ in range(MAX_TOOL_ITERATIONS):
        model = choose_model(spec.name, escalated)
        if await budget.soft_capped():
            model = settings.llm_model_cheap
        window = _windowed_history(state.history, settings.llm_history_max_messages)
        notes = [m for m in (_date_context_message(),
                             _schedule_context_message(state.bot_id),
                             _language_context_message(state.history),
                             _ad_context_message(state.ad_referral),
                             (spec.qual_context or _qual_context_message)(
                                 state.qualification)) if m]
        # База подкладывается только на первой итерации: дальше модель уже видит её в
        # истории, а повтор жёг бы бюджет поиска и токены на каждом круге инструментов.
        if spec.validator_profile == "kg_entry" and not kb_note_done:
            kb_note_done = True
            kb_note = await _kb_context_message(state, user_text)
            if kb_note:
                state.history.insert(len(state.history) - 1, kb_note)
                window = _windowed_history(state.history,
                                          settings.llm_history_max_messages)
        if usa_business_note:
            notes.append({"role": "user", "content": USA_BUSINESS_NOTE})
        prefix = _shielded_prefix(notes) if shield_notes else notes
        messages = prefix + window
        resp = await client().messages.create(
            model=model,
            max_tokens=settings.llm_max_tokens,
            temperature=settings.llm_temperature,
            system=system_prompt,
            tools=spec.tools,
            messages=messages,
        )
        await _record_llm_usage(model, resp, state)

        if resp.stop_reason == "tool_use":
            state.history.append({"role": "assistant", "content": [b.model_dump() for b in resp.content]})
            results = []
            for block in resp.content:
                if block.type == "tool_use":
                    if spec.name == "tours" and block.name == "search_tours":
                        escalated = True
                    out = await spec.exec_tool(block.name, dict(block.input or {}), state, crm)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
            state.history.append({"role": "user", "content": results})
            continue

        text = "".join(b.text for b in resp.content if b.type == "text")
        # Валидатор: чиним безопасное (markdown, дисклеймер цен туров), мягко логируем риски.
        allowed, consent, quoted = await _entry_claim_permissions(state, spec)
        text, violations = validate_reply(text, spec.name,
                                          shield_service_notes=shield_notes,
                                          profile=spec.validator_profile,
                                          allowed_claims=allowed,
                                          consent_given=consent,
                                          quoted_periods=quoted,
                                          outbound_isolated=await _entry_isolated(
                                              state, spec))
        if violations:
            logger.info("validator (%s): %s", spec.name, ", ".join(violations))
            for v in violations:
                observ.note_validation(v)
        if spec.validator_profile == "kg_entry":
            text = await _enforce_work_stop_factor(state, user_text, text)
        text = _attach_tour_cards(state, text)
        state.history.append({"role": "assistant", "content": text})
        return text or "Расскажите, пожалуйста, подробнее."

    # Цикл инструментов исчерпан: модель шесть раз вернула вызов вместо ответа. Стоп-
    # фактор обязан сработать и здесь — иначе клиент, прямо попросивший туристическую
    # визу для работы, получает очередное уточнение, и ни запрета, ни заявки нет.
    # Найдено независимым ревью 28.10: исправление зависело от поведения модели.
    stuck = "Давайте уточню детали ещё раз, чтобы подобрать лучший вариант."
    if spec.validator_profile == "kg_entry":
        return await _enforce_work_stop_factor(state, user_text, stuck)
    return stuck


async def _record_llm_usage(model: str, resp: object, state: DialogState) -> None:
    usage = getattr(resp, "usage", None)
    if not usage:
        return
    cost = budget.cost_from_usage(model, usage)
    usage = {**usage, "cost": cost}
    observ.record_usage(
        model,
        usage.get("prompt_tokens"),
        usage.get("completion_tokens"),
        cost,
        state.bot_id,
        state.user_id,
        usage=usage,
    )
    await budget.add_spend(cost)


# ---------------- Туры ----------------
def _render_cards_for_state(found, state: DialogState) -> list[str]:
    """Карточки подборки из сырых отелей. Любой сбой рендера гасим: ход важнее формата.

    Рейсы берём из `state.pending_tour_flights`, а не параметром: сигнатура этой функции
    — контракт для подмены в тестах, и расширять его ради необязательных данных значит
    ломать все существующие моки.
    """
    try:
        from app.integrations.tourvisor.cards import render_cards
        return render_cards(found.hotels, departure=found.departure,
                            flights=state.pending_tour_flights)
    except Exception:  # noqa: BLE001
        logger.warning("tour cards render failed (key=%s)", state.user_id, exc_info=True)
        return []


async def _flights_for_state(found, state: DialogState) -> dict[str, dict]:
    """Перелёты по турам подборки — только при включённом тумблере.

    Стоит дорого: замер на проде 02.10.2026 — пять туров 18–22 с против 4 с на весь
    нынешний подбор. Владелец выбрал полную карточку, зная цену ожидания. Сбой или
    таймаут не авария: карточки уйдут без рейсов.
    """
    try:
        if not await flags.get_flag("tour_flights_enabled", settings.tour_flights_enabled):
            return {}
        from app.integrations.tourvisor.cards import picked_tour_ids
        from app.integrations.tourvisor.client import TourVisorClient
        tour_ids = picked_tour_ids(found.hotels)
        if not tour_ids:
            return {}
        return await TourVisorClient().flights_for(tour_ids)
    except Exception:  # noqa: BLE001
        logger.warning("tour flights failed (key=%s)", state.user_id, exc_info=True)
        return {}


def _cards_places_for(found) -> list[str]:
    """Курорты из реально отобранных карточек. Сбой рендера не должен ронять ход."""
    try:
        from app.integrations.tourvisor.cards import picked_places
        return picked_places(found.hotels)
    except Exception:  # noqa: BLE001
        return []


async def _offer_url(found, state: DialogState) -> str:
    """Ссылка на страницу подборки. Пусто — карточки уйдут без неё, это не авария."""
    try:
        from app.web.offers import create_offer
        # Повторный поиск в том же ходу переписывает УЖЕ выданную страницу, а не заводит
        # новую: клиенту всё равно уйдёт одна ссылка, остальные остались бы сиротами.
        return await create_offer(found, state, reuse=state.pending_offer_url)
    except Exception:  # noqa: BLE001
        logger.warning("tour offer page failed (key=%s)", state.user_id, exc_info=True)
        return ""


def _attach_tour_cards(state: DialogState, text: str) -> str:
    """Дописать подборку к ответу модели — ПОСЛЕ валидатора.

    Валидатор нужен диалогу: он режет выдуманные моделью URL и markdown. Но карточки собрал
    код, их разметка — WhatsApp (`*жирный*`), и `strip_markdown` уничтожил бы её вместе со
    ссылкой на нашу же страницу. Поэтому валидируется только текст модели, а блок карточек
    приклеивается после и в неизменном виде.
    """
    cards, url = state.pending_tour_cards, state.pending_offer_url
    state.pending_tour_cards, state.pending_offer_url = [], ""
    state.pending_tour_flights = {}
    if not cards:
        return text
    from app.integrations.tourvisor.cards import render_block
    block = render_block(cards, offer_url=url)
    from app.integrations.crm import bitrix_pipeline
    bitrix_pipeline.fire(state.user_id, "offer_sent", dict(state.qualification))
    return f"{text.rstrip()}\n\n{block}" if text.strip() else block


def _is_qualified(state: DialogState) -> bool:
    """Whether the minimum manager-ready facts have been collected."""
    q = state.qualification or {}
    present = lambda key: bool(str(q.get(key) or "").strip())
    if state.funnel == "visa":
        return (present("country") or present("visa_country")) and (
            present("trip_purpose") or present("purpose"))
    if state.funnel == "tours":
        return (present("destination") or present("country")) and present("dates") and (
            present("tourists") or present("adults"))
    return False


def _sync_qualified_if_ready(state: DialogState) -> None:
    if _is_qualified(state):
        from app.integrations.crm import bitrix_pipeline
        bitrix_pipeline.fire(state.user_id, "qualified", dict(state.qualification))


def _tours_search_report(found, *, cards_mode: bool = False,
                         cards_places: list[str] | None = None) -> str:
    """Результат подбора для агента — С ПРИЧИНОЙ, а не голым списком.

    Раньше на пустой выдаче наверх уходило «Подходящих туров не нашлось», агент причины не
    знал и придумывал её сам («август дорогой, поднимите бюджет»). Клиент поднимал бюджет
    впустую и уходил. Теперь причина машинная и агент обязан назвать именно её.
    """
    if found.reason == "no_destination":
        return ("НАПРАВЛЕНИЕ НЕ РАСПОЗНАНО. Поиск НЕ выполнялся. Переспроси у клиента страну "
                "или курорт (например «Турция», «Анталья», «Дубай») и вызови поиск заново. "
                "Не показывай варианты и не называй причину «нет туров» — их просто не искали.")

    if found.reason == "nothing_found":
        where = f" (вылет {found.departure})" if found.departure else ""
        return (f"НИЧЕГО НЕ НАЙДЕНО{where} — проверены оба города вылета, Бишкек и Алматы. "
                "Скажи клиенту ЧЕСТНО: на эти даты по этому направлению туров у операторов "
                "нет. НЕ ссылайся на бюджет и не проси его поднять — дело не в деньгах. "
                "Предложи сменить даты или направление, либо передай менеджеру.")

    head = [f"Найдено вариантов: {found.found}. Вылет из: {found.departure}."]
    if found.min_price:
        head.append(f"Минимальная цена: {found.min_price}.")
    if found.fallback_departure:
        head.append(
            f"ВАЖНО: по запросу клиента туров не нашлось, это варианты с вылетом "
            f"ИЗ ДРУГОГО ГОРОДА ({found.departure}). Обязательно предупреди клиента — "
            "не выдавай их за вылет из того города, который он называл."
        )
    if getattr(found, "group_adults", 0):
        kids = (f" Дети ({found.group_children}) в поиск НЕ включены — скажи и об этом."
                if getattr(found, "group_children", 0) else "")
        head.append(
            f"ВАЖНО: группа — около {found.group_adults} взрослых, а поиск считает максимум "
            f"{MAX_ADULTS}. Цены ниже — за ДВОИХ взрослых в одном номере, не за группу; "
            "бюджет клиента с ними не сравнивался. Скажи об этом клиенту прямо, покажи "
            "варианты как ориентир и передай менеджеру: групповую цену и расселение "
            f"считает он. Не умножай цену сам.{kids}"
        )
    if found.relaxed:
        # Выдать чужие условия за условия клиента — тот же обман, что и выдуманная
        # причина отказа. Замер 11.09: клиент просил неделю, чартер летит на 5 ночей —
        # показать их молча значит подставить и клиента, и менеджера.
        head.append(
            f"ВАЖНО: ровно по запросу клиента пусто, поэтому поиск шёл БЕЗ учёта "
            f"«{found.relaxed}». Скажи об этом прямо одной фразой и предложи "
            "посмотреть эти варианты — не выдавай их за точное совпадение."
        )
    if found.budget_fit_count is not None:
        head.append(f"В бюджет клиента вписалось вариантов: {found.budget_fit_count}.")
        if found.budget_fit_count == 0:
            head.append(
                "НИ ОДИН вариант не вписался в бюджет клиента. Назови честно минимальную "
                "реальную цену и СРАЗУ предложи три конкретных хода на выбор, коротко, одним "
                "сообщением: 1) сдвинуть даты — конец августа или сентябрь обычно дешевле пика; "
                "2) сократить ночи — 7 вместо 10; 3) сменить курорт или звёздность на более "
                "доступные. Спроси, какой вариант попробовать, и после ответа вызови поиск заново "
                "с новыми параметрами. НЕ заканчивай сообщение на отказе и НЕ проси клиента "
                "поднять бюджет."
            )
    if cards_mode:
        # Карточки уже собраны кодом и уйдут клиенту сразу под репликой модели. Если модель
        # ещё раз перечислит те же отели словами, клиент получит одно и то же дважды.
        head.append(
            "Карточки вариантов клиенту отправит КОД — сразу под твоим сообщением, в том же "
            "виде, в каком их шлют менеджеры. Твоя часть: короткая подводка и ОДИН следующий "
            "шаг. Сам отели не перечисляй, цены и даты не называй — они уже будут в карточках. "
            "Список ниже дан тебе, чтобы отвечать на уточняющие вопросы (порядок совпадает)."
        )
        if cards_places:
            # Подводка обязана совпасть с содержимым: в карточки идут пять самых дешёвых, а
            # найдено бывает больше и по другим курортам. 14.08 модель пообещала «Кемер и
            # Аланью», а во всех пяти карточках была Аланья.
            head.append(
                "В КАРТОЧКИ ПОПАЛИ ТОЛЬКО: " + "; ".join(cards_places) + ". Называй в подводке "
                "исключительно эти курорты — другие найденные направления клиенту не обещай, "
                "иначе он не найдёт их в карточках и перестанет верить всему сообщению."
            )
    else:
        head.append(
            "Цены называй ровно как в строках, вместе с валютой (USD/EUR) — не переводи в другую "
            "валюту и не меняй знак. Дату вылета озвучивай: она может отличаться от запрошенной."
        )
    return " ".join(head) + "\n" + "\n".join(found.lines)


async def _tours_exec_tool(name: str, args: dict, state: DialogState, crm) -> str:
    logger.info("tours tool %s args=%s", name, args)

    if name == "search_tours":
        # Прежнее направление читаем ДО обновления досье: ниже по нему решаем, пережил ли
        # смену страны названный ранее курорт.
        prev_destination = str(state.qualification.get("destination") or "").strip().lower()
        state.qualification.update({k: v for k, v in args.items() if v})
        _sync_qualified_if_ready(state)
        if not state.deal_id:
            state.deal_id = await crm.create_lead({"user_id": state.user_id}, "tours", state.qualification)
        # Пустое поле из повторного tool-вызова не должно стирать уже названную клиентом дату.
        # Иначе модель могла передать dates="" и снова включить опасный дефолт длительности.
        merged = {**state.qualification, **{k: v for k, v in args.items() if v}}
        # ...но курорт живёт ВНУТРИ страны. Клиент передумал «Турция, Белек» → «Египет», модель
        # прислала только destination — и в запрос уходил Белек в Египте, то есть гарантированно
        # пустая выдача с честным «ничего не нашлось». Меняется страна — забываем прежний курорт,
        # если новый не назвали. Остальное досье (бюджет, состав, звёзды) переживает смену страны.
        new_destination = str(args.get("destination") or "").strip().lower()
        if (new_destination and prev_destination and new_destination != prev_destination
                and not str(args.get("region") or "").strip()):
            merged.pop("region", None)
            state.qualification.pop("region", None)
        if not str(merged.get("dates") or "").strip() and not str(merged.get("nights") or "").strip():
            # В августовский пик случайные 7–10 ночей меняют чек на сотни евро. Такой вызов
            # не является пустой выдачей: клиенту сначала нужно задать один точный вопрос.
            await tours_health.note("no_duration")
            return (
                "ДЛИТЕЛЬНОСТЬ НЕ ИЗВЕСТНА. Поиск не выполнялся. Спроси у клиента, на сколько "
                "ночей или на какие даты он планирует, и вызови поиск заново. Не показывай "
                "варианты и не придумывай сроки сам: в пик сезона разница между 7 и 10 ночами — "
                "сотни евро."
            )
        group_adults = group_children = 0
        search_params = merged
        if await flags.get_flag("tours_group_search_enabled", settings.tours_group_search_enabled):
            # TourVisor принимает не больше MAX_ADULTS взрослых: на «10-12 человек» он
            # отвечал «adults - bad format», и клиент слышал «поиск временно недоступен»
            # (01.12.2026, Фукуок/Гоа/Хайнань). Группу ищем как один номер на двоих и
            # честно говорим, что цена за двоих, а групповую считает менеджер.
            adults, _ages = _parse_tourists(str(merged.get("tourists", "")),
                                            str(merged.get("children_ages", "")))
            if adults > MAX_ADULTS:
                group_adults = adults
                group_children = len(_ages)
                # Бюджет группа называет на всех — сравнивать его с номером на двоих
                # значит пометить «в бюджет» всё подряд (ревью 01.12).
                search_params = {**merged, "tourists": "2 взрослых", "children_ages": "",
                                 "budget": ""}
        try:
            # Текущий непустой аргумент уточняет накопленное досье, а пропущенный сохраняет
            # уже известное: модель часто повторно вызывает поиск только с изменённым полем.
            found = await _tourvisor.search_detailed(search_params)
            if group_adults:
                found = replace(found, group_adults=group_adults,
                                group_children=group_children)
        except (TourVisorError, httpx.HTTPError):
            return ("Поиск туров сейчас временно недоступен. Я записал ваш запрос — "
                    "менеджер подберёт варианты и свяжется с вами.")
        # Считаем ИСХОД подбора: сломанный поиск месяц жил незамеченным ровно потому, что
        # мерили расход API, а не результат.
        await tours_health.note(
            found.reason,
            fallback=found.fallback_departure,
            has_dates=bool((found.query or {}).get("datefrom")),
        )
        # Подборку клиенту собирает КОД, а не модель: в «1–2 фразы, ~300 знаков» из общего
        # промпта влезает ровно один отель, и клиент получал именно его. Флаг читаем здесь,
        # в одном месте: тогда текст для модели и текст для клиента не могут разъехаться.
        cards_on = await flags.get_flag("tours_cards_enabled", settings.tours_cards_enabled)
        # Группе карточки и страницу подборки не шлём: там цена за двоих без оговорки,
        # а ссылку пересылают по всей группе (ревью 01.12). Варианты называет модель —
        # с обязательной фразой «цена за двоих».
        if group_adults:
            cards_on = False
        if cards_on:
            # Рейсы спрашиваем ДО рендера и только по тем турам, что попадут в карточки.
            state.pending_tour_flights = await _flights_for_state(found, state)
            cards = _render_cards_for_state(found, state)
            # Повторный поиск в том же ходу перетирает прежние карточки — клиенту уходит
            # подборка по последнему запросу, а не склейка двух.
            state.pending_tour_cards = cards
            state.pending_offer_url = await _offer_url(found, state) if cards else ""
        has_cards = cards_on and bool(state.pending_tour_cards)
        return _tours_search_report(
            found,
            cards_mode=has_cards,
            cards_places=_cards_places_for(found) if has_cards else None,
        )

    if name == "handoff_to_manager":
        if state.deal_id:
            await crm.update_stage(state.deal_id, "manager_handoff")
        state.stage = "manager"
        return ("Передано менеджеру. Скажи клиенту КОРОТКО и честно: запрос передал(а) "
                "менеджеру, он ответит в этом чате; НЕ утверждай, что менеджер уже онлайн.")

    if name == "escalate_to_office":
        state.qualification.update({
            k: v for k, v in args.items()
            if k in {"name", "visit_time", "office_visit", "selected_option"} and v
        })
        client_name = args.get("name") or state.qualification.get("name")
        visit_time = (
            args.get("visit_time")
            or state.qualification.get("visit_time")
            or state.qualification.get("office_visit")
        )
        if not client_name:
            return (
                "Клиент хочет в офис, но имя ещё не собрано. НЕ вызывай офис как записанный "
                "визит и НЕ говори «менеджер уже ждёт». Сначала ответь на текущий вопрос клиента "
                "по туру, затем спроси: «Как могу к вам обращаться, чтобы менеджер понимал, "
                "по какой заявке вы придёте?»"
            )
        if not visit_time:
            return (
                "Имя клиента уже есть, но время визита не подтверждено. НЕ говори «менеджер уже "
                "ждёт». Спроси, на какое время завтра/в выбранный день клиенту удобно подойти."
            )
        if state.deal_id:
            await crm.update_stage(state.deal_id, "office_consultation")
        state.stage = "office"
        return (
            "Визит можно подтверждать. Коротко зафиксируй имя, время и выбранный вариант; "
            "дай адрес офиса, если клиент его ещё не получил. Паспорт упомяни мягко: для брони "
            "лучше взять загранпаспорта. Не утверждай, что менеджер уже ждёт."
        )

    return "ok"


TOURS_SPEC = FunnelSpec(
    name="tours",
    system=TOURS_SYSTEM,
    tools=tools_for(["search_tours", "handoff_to_manager", "escalate_to_office"]),
    exec_tool=_tours_exec_tool,
)


async def _absorb_client_facts(state: DialogState, user_text: str) -> None:
    """Записать названное клиентом ДО хода модели.

    Замер 18.08: факты доезжали до карточки только через аргументы `search_tours`. Бот не
    вызвал поиск — карточка пустая (лид 186243) или, хуже, противоречит разговору
    (лид 186247: клиент вернулся в Анталью, в карточке остался Дубай).

    До модели, а не после: собранное попадает в контекст того же хода, и бот перестаёт
    переспрашивать уже названное. Приоритет всё равно у аргументов инструмента — они
    отрабатывают позже в этом же ходу и перетирают своим, потому что модель видит весь
    диалог, а разбор — одну реплику.
    """
    # Per-bot ключ поверх глобального — как у `bots_enabled`: обкатать на тест-боте,
    # не трогая боевые каналы, где каждый лид оплачен рекламой.
    globally = await flags.get_flag("tour_facts_enabled", settings.tour_facts_enabled)
    if not await flags.get_flag(f"tour_facts_enabled:{state.bot_id}", globally):
        return
    from app.agent import facts
    found = await facts.allowed(facts.extract(user_text), bot_id=state.bot_id)
    if not found:
        return
    state.qualification = facts.merge(state.qualification, found)
    logger.info("facts absorbed fields=%s", ",".join(sorted(found)))
    _sync_qualified_if_ready(state)


async def run_tours_turn(state: DialogState, user_text: str) -> str | None:
    """Один ход клиента в воронке «Туры»."""
    # Ход мог упасть после поиска — тогда карточки остались в сохранённом состоянии. Без
    # этой чистки они приклеились бы к следующей, совсем другой реплике.
    state.pending_tour_cards, state.pending_offer_url = [], ""
    state.pending_tour_flights = {}
    await _absorb_client_facts(state, user_text)
    spec = TOURS_SPEC
    if state.manager_name:
        spec = replace(TOURS_SPEC, system=tours_system_for_manager(state.manager_name))
    return await run_turn(state, user_text, spec)


# ---------------- Визы ----------------
async def _visa_exec_tool(name: str, args: dict, state: DialogState, crm) -> str:
    logger.info("visa tool %s args=%s", name, args)

    if name == "score_visa":
        state.qualification.update({k: v for k, v in args.items() if v})
        _sync_qualified_if_ready(state)
        if not state.deal_id:
            state.deal_id = await crm.create_lead({"user_id": state.user_id}, "visa", state.qualification)
        await crm.update_stage(state.deal_id, "visa_scoring")
        category = visa_category(score_visa(state.qualification))
        # Категория — ВНУТРЕННИЙ ориентир для тона. Клиенту НЕ обещаем визу/процент,
        # всегда ведём на консультацию (escalate_to_office).
        return (f"[внутренний сигнал силы кейса: {category}] Не называй клиенту процент и не "
                f"обещай визу. Подай мягко и честно (грамотная анкета и подготовка к интервью "
                f"решают многое) и пригласи на консультацию в офис или онлайн. Цену услуги "
                f"называй по официальному прайсу только если клиент спросил; депозиты/итоговую "
                f"сумму — не называй.")

    if name == "handoff_to_manager":
        if state.deal_id:
            await crm.update_stage(state.deal_id, "manager_handoff")
        state.stage = "manager"
        return ("Передано менеджеру. Скажи клиенту КОРОТКО и честно: запрос передал(а) "
                "менеджеру, он ответит в этом чате; НЕ утверждай, что менеджер уже онлайн.")

    if name == "escalate_to_office":
        if state.deal_id:
            await crm.update_stage(state.deal_id, "office_consultation")
        state.stage = "office"
        return (f"Пригласи клиента на консультацию. Адрес офиса: {GETVISA_OFFICE_ADDRESS}. "
                f"Можно начать и онлайн. Документы и детали уточнит менеджер. Цену услуги "
                f"называй по официальному прайсу только если клиент спросил; депозиты/итоговую "
                f"сумму — не называй.")

    return "ok"


VISA_SPEC = FunnelSpec(
    name="visa",
    system=VISA_SYSTEM,
    tools=tools_for(["score_visa", "escalate_to_office", "handoff_to_manager"]),
    exec_tool=_visa_exec_tool,
)


async def run_visa_turn(state: DialogState, user_text: str) -> str | None:
    """Один ход клиента в воронке «Визы»."""
    usa_business = await flags.get_flag("visa_usa_business_price_enabled",
                                        settings.visa_usa_business_price_enabled)
    price_reply = visa_price_reply(user_text, usa_business=usa_business)
    if price_reply:
        state.history.append({"role": "user", "content": user_text})
        state.history.append({"role": "assistant", "content": price_reply})
        return price_reply

    retention = self_visa_reply(
        user_text,
        already_sent=bool(state.qualification.get("self_visa_retention_sent")),
    )
    if retention:
        state.history.append({"role": "user", "content": user_text})
        state.history.append({"role": "assistant", "content": retention})
        if state.qualification.get("self_visa_retention_sent"):
            state.stage = "manager"
            state.intercepted = True
        else:
            state.qualification["self_visa_retention_sent"] = True
        return retention

    return await run_turn(state, user_text, VISA_SPEC)


# ---------------- Билеты ----------------
async def _tickets_exec_tool(name: str, args: dict, state: DialogState, crm) -> str:
    logger.info("tickets tool %s args=%s", name, args)

    if name == "submit_request":
        state.qualification.update({k: v for k, v in args.items() if v})
        if not state.deal_id:
            state.deal_id = await crm.create_lead({"user_id": state.user_id}, "tickets", state.qualification)
        await crm.update_stage(state.deal_id, "manager_handoff")
        state.stage = "manager"
        return (f"Заявка передана менеджеру на подбор рейса и оплату. Скажи клиенту, что "
                f"менеджер пришлёт варианты и цену. {PRICE_DISCLAIMER} Цену сам не называй.")

    return "ok"


TICKETS_SPEC = FunnelSpec(
    name="tickets",
    system=TICKETS_SYSTEM,
    tools=tools_for(["submit_request"]),
    exec_tool=_tickets_exec_tool,
)


async def run_tickets_turn(state: DialogState, user_text: str) -> str | None:
    """Один ход клиента в воронке «Билеты»."""
    return await run_turn(state, user_text, TICKETS_SPEC)

# ---------------------------------------------------------------- въездные визы в КР
# ТЗ Гриши v1.1. Режим въезда считает КОД (`app/knowledge/entry_regime.py`), модель
# только пересказывает вычисленное и только то, что разрешено произносить.

def _kg(state: DialogState) -> dict:
    """Подсловарь анкеты под въездные факты. Два ключа в анкете, остальное внутри."""
    state.qualification.setdefault("kg_entry", {})
    return state.qualification["kg_entry"]


def _entry_verdict(state: DialogState):
    """Вывод движка по тому, что уже известно. None — гражданство ещё не названо."""
    try:
        from app.knowledge import entry_regime as er
    except Exception:  # noqa: BLE001
        return None
    kg = state.qualification.get("kg_entry") or {}
    iso = kg.get("citizenship_iso3")
    if not iso:
        return None
    history = tuple(tuple(x) for x in (kg.get("history") or ()))
    try:
        return er.evaluate(er.EntryQuery(
            citizenship_iso3=iso,
            document_type=kg.get("document_type") or "ordinary",
            purpose=kg.get("purpose"), entry_on=kg.get("entry_on"),
            exit_on=kg.get("exit_on"), location=kg.get("location"), history=history))
    except Exception:  # noqa: BLE001 — молчим и отдаём менеджеру
        logger.warning("kg entry verdict failed", exc_info=True)
        return None


# Бюджет поиска по базе на один ход. Витков LLM до шести, а ограничения на число
# вызовов инструментов за ход в цикле нет вовсе — без счётчика один ход мог бы
# обойтись в десяток поисков и утроить цену.
KB_MAX_CALLS = 2
KB_MAX_PIECES = 4
KB_MAX_CHARS = 1500

HANDOVER_INSTRUCTION = (
    "В базе знаний ответа нет. Отвечать из общих знаний НЕЛЬЗЯ. Скажи клиенту, что "
    "этот вопрос уточнит специалист, и передай заявку через kg_entry_handoff."
)


async def _kg_entry_knowledge(kg: dict, state: DialogState, question: str) -> str:
    """Поиск по базе знаний ТЗ. Возвращает инструкцию модели, не текст клиенту.

    Три правила, заданные владельцем 22.10 и зашитые здесь, а не в промпте:

    1. **Не нашёл — передай человеку.** Никаких ответов из общих знаний модели.
    2. **Только одобренное.** Право произнести даёт оверлей, подписанный человеком;
       пока он пуст, выдача пуста, и это штатное состояние.
    3. **Провенанс в модель не уходит.** Клиент видит человеческий язык без ссылок на
       раздел и страницу, значит и модели они не нужны: что попало в контекст, то рано
       или поздно будет произнесено. Основание уходит менеджеру в карточку и в снимок.
    """
    from app.core import flags

    if not await flags.get_bot_flag("kg_entry_knowledge_enabled", state.bot_id,
                                    settings.kg_entry_knowledge_enabled):
        return HANDOVER_INSTRUCTION

    used = int(kg.get("_kb_calls") or 0)
    if used >= KB_MAX_CALLS:
        return ("Больше не ищи в этой реплике — бюджет поиска на ход исчерпан. "
                "Скажи, что уточнит специалист, и передай через kg_entry_handoff.")
    kg["_kb_calls"] = used + 1

    from app.knowledge import answers_index
    index = answers_index.load()
    if index is None:
        return HANDOVER_INSTRUCTION
    try:
        found = index.search(question, limit=KB_MAX_PIECES)
    except Exception:  # noqa: BLE001 — поиск не имеет права ронять диалог
        logger.warning("kg entry knowledge search failed", exc_info=True)
        return HANDOVER_INSTRUCTION
    if not found:
        return HANDOVER_INSTRUCTION

    taken: list[dict] = []
    budget = 0
    for piece in found:
        text = str(piece.get("text") or "")
        if taken and budget + len(text) > KB_MAX_CHARS:
            break                      # кусок не режем: обрезанная норма меняет смысл
        taken.append(piece)
        budget += len(text)

    # Для карточки менеджеру и снимка заявки — с провенансом. Модель этого не видит.
    cited = kg.setdefault("_knowledge", [])
    for piece in taken:
        row = {"piece_id": piece["piece_id"], "block": piece["block"],
               "section": piece["section"], "pdf_pages": piece["pdf_pages"],
               "labels": piece["labels"], "text_sha256": piece["text_sha256"]}
        if row not in cited:
            cited.append(row)

    # Буквальные числа отданных кусков — на ЭТОТ ход. Из них валидатор разрешит
    # произнести срок, который реально стоит в источнике, и только его.
    from app.agent.entry_guards import period_literals
    periods = set(kg.get("_kb_periods") or ())
    for piece in taken:
        periods |= {(number, unit) for number, unit in period_literals(piece["text"])}
    kg["_kb_periods"] = sorted(periods)

    lines = ["Из базы знаний (отвечай ТОЛЬКО по этому, своими словами, без ссылок на "
             "разделы и страницы):"]
    for piece in taken:
        note = ""
        if "ПРОВЕРИТЬ" in piece["labels"]:
            note = " [не называй как точный факт — скажи, что подтвердит специалист]"
        elif "ПРАКТИКА" in piece["labels"]:
            note = " [это наше внутреннее правило, не требование закона]"
        lines.append(f"- {piece['text']}{note}")
    lines.append("Чего здесь нет — не придумывай: передай специалисту. Сумм не называй.")
    return "\n".join(lines)


async def _entry_speech_allowed(bot_id: str) -> bool:
    """Разрешено ли произносить подтверждённые правила — этому боту.

    Рантайм-флаг, а не только настройка: иначе кнопка в панели ничего не делает, а
    включение и ОТКАТ речи требуют правки env и рестарта. Персональный ключ
    `kg_entry_say_confirmed_enabled:<bot_id>` позволяет обкатать знания в песочнице,
    пока боевой номер GetVisa молчит про правила.
    """
    from app.core import flags
    return await flags.get_bot_flag("kg_entry_say_confirmed_enabled", bot_id,
                                    settings.kg_entry_say_confirmed_enabled)


async def _entry_isolated(state: DialogState, spec: "FunnelSpec") -> bool:
    """Флаг `kg_entry_outbound_isolation_enabled` — только для въездного профиля."""
    if spec.validator_profile != "kg_entry":
        return False
    from app.core import flags
    return await flags.get_bot_flag("kg_entry_outbound_isolation_enabled", state.bot_id,
                                    settings.kg_entry_outbound_isolation_enabled)


async def _entry_claim_permissions(state: DialogState, spec: "FunnelSpec"):
    """Что боту разрешено утверждать и получено ли согласие на обработку данных.

    Отдельный флаг РЕЧИ: даже при подтверждённых единицах знаний бот молчит, пока
    `kg_entry_say_confirmed_enabled` выключен. Это нужно, чтобы выкатить движок и
    карточку, не разрешая произносить правила до приёмки источников Гришей.
    """
    if spec.validator_profile != "kg_entry":
        return frozenset(), False, frozenset()
    kg = state.qualification.get("kg_entry") or {}
    consent = bool(kg.get("consent_given"))
    quoted = frozenset(
        (int(pair[0]), str(pair[1])) for pair in (kg.get("_kb_periods") or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2)
    if not await _entry_speech_allowed(state.bot_id):
        return frozenset(), consent, quoted
    verdict = _entry_verdict(state)
    return ((getattr(verdict, "sayable", frozenset()) or frozenset()), consent, quoted)


async def _entry_register_handoff(state: DialogState, kg: dict, reason: str,
                                  *, extra_flags=()) -> frozenset:
    """Зафиксировать передачу специалисту: причина, стадия, машинный снимок заявки.

    Вынесено из `kg_entry_handoff`, потому что передачу теперь инициирует не только
    модель. Возвращает то, что боту разрешено произнести, — вызывающему это нужно,
    чтобы не выбросить уже разрешённый вывод.
    """
    from app.core import entry_intake

    kg["handoff_reason"] = reason
    if extra_flags:
        kg["flags"] = list(extra_flags)
    state.stage = "manager"
    verdict = _entry_verdict(state)
    allowed = (verdict.sayable if verdict is not None
               and await _entry_speech_allowed(state.bot_id) else frozenset())
    entry_intake.store(kg, entry_intake.snapshot(
        kg, verdict, said_to_client=allowed,
        handoff_reason=kg.get("handoff_reason") or "", flags=kg.get("flags") or ()))
    return allowed


async def _enforce_work_stop_factor(state: DialogState, user_text: str,
                                    text: str) -> str:
    """Стоп-фактор 4.1: клиент просит туристическую визу, чтобы по ней работать.

    Делает ровно две вещи, которых от модели добиться не удалось: произносит запрет и
    создаёт настоящую заявку специалисту. По записи `ai/STATE.md` от 23.10 на живой
    модели бот на эту реплику задавал уточняющий вопрос вместо ответа — слова «нельзя»
    клиент не слышал. Заявку создаём сами, потому что «передаю специалисту» в тексте
    ответа заявкой не является: её создаёт только вызов инструмента.

    Стоит ПОСЛЕ валидатора сознательно. Последний ремень вырезает предложения с
    утверждениями о законе, на которые нет разрешения, и запрет попал бы под него,
    если бы содержал правило. Поэтому формулировка выбрана без таких утверждений —
    проверяется тестом, а не на слово.

    За флагом `kg_entry_stop_factors_enabled`, дефолт OFF: это поведение, которое
    клиент увидит, а въездная ветка уже на боевом номере GetVisa.
    """
    from app.agent import entry_guards as g

    if not g.declares_work_on_visitor_visa(user_text):
        return text
    if not await flags.get_bot_flag("kg_entry_stop_factors_enabled", state.bot_id,
                                    settings.kg_entry_stop_factors_enabled):
        return text

    kg = _kg(state)
    if not kg.get("handoff_reason"):
        await _entry_register_handoff(state, kg, g.WORK_STOP_HANDOFF_REASON)
    if g.states_the_prohibition(text):
        return text                       # модель уже сказала это сама — не повторяем
    statement = g.work_stop_reply(user_text)
    return f"{statement}\n\n{text}".strip() if text.strip() else statement


def _entry_qual_context(qual: dict) -> dict | None:
    """Компактный контекст: шесть строк, без сырого JSON и без дампа всех полей."""
    kg = (qual or {}).get("kg_entry") or {}
    rows = []
    for key, label in (("citizenship", "гражданство"), ("document_type", "паспорт"),
                       ("purpose", "цель"), ("location", "где сейчас"),
                       ("entry_on", "въезд"), ("exit_on", "выезд"),
                       ("applicants_count", "человек"), ("inviter", "приглашающая сторона")):
        if kg.get(key):
            rows.append(f"{label}: {kg[key]}")
    verdict = kg.get("_verdict_line")
    if verdict:
        rows.append(f"вывод по правилам: {verdict}")
    if not rows:
        return None
    return {"role": "user", "content": "[Уже известно: " + "; ".join(rows) + "]"}


async def _kg_entry_exec_tool(name: str, args: dict, state: DialogState, crm=None) -> str:
    """Исполнитель въездных инструментов. Возвращает инструкцию модели, не текст клиенту."""
    kg = _kg(state)

    if name == "kg_entry_facts":
        for key in ("document_type", "purpose", "purpose_details", "location",
                    "in_kg_since", "entry_on", "exit_on", "applicants_count",
                    "inviter", "family", "language"):
            if args.get(key):
                kg[key] = args[key]
        if args.get("citizenship"):
            kg["citizenship"] = args["citizenship"]
            from app.knowledge.entry_regime import resolve_citizenship
            iso = resolve_citizenship(str(args["citizenship"]))
            if iso:
                kg["citizenship_iso3"] = iso
            else:
                kg.pop("citizenship_iso3", None)

        verdict = _entry_verdict(state)
        if verdict is None:
            return ("Факты записаны. Правило по гражданству пока не определено — "
                    "продолжай выяснять и не утверждай ничего про режим въезда.")
        from app.core.entry_card import sayable_regime_line
        speaking = await _entry_speech_allowed(state.bot_id)
        allowed = sorted(verdict.sayable) if speaking else []
        # В контекст модели кладём только разрешённое. Полный вывод с лимитами и
        # согласованием ГКНБ уходит менеджеру в карточку, а не в промпт: то, что модель
        # видит, она рано или поздно произнесёт.
        kg["_verdict_line"] = sayable_regime_line(verdict, allowed)
        if not allowed:
            return ("Факты записаны. Вывод по правилам получен, но произносить его "
                    "НЕЛЬЗЯ: правила ещё не прошли приёмку. Скажи клиенту, что условия "
                    "уточнит специалист, и передай заявку через kg_entry_handoff.")
        return (f"Факты записаны. Разрешено сообщить клиенту: {', '.join(allowed)}. "
                f"Вывод: {kg['_verdict_line']}. Остальное — к специалисту.")

    if name == "kg_entry_knowledge":
        return await _kg_entry_knowledge(kg, state, str(args.get("question") or ""))

    if name == "kg_entry_handoff":
        # Передача — НЕ замена ответу. Прежняя инструкция велела сказать только
        # «специалист свяжется», и модель послушно выбрасывала то, что уже имела право
        # сообщить: серб-удалёнщик не услышал свой лимит 90/180, хотя движок его знал.
        #
        # Машинный снимок заявки рядом с текстовой карточкой кладёт
        # `_entry_register_handoff`: по тексту нельзя восстановить, что бот сказал
        # клиенту и на каком основании. Он же контракт данных для любого пути в нашу
        # CRM — см. docs/bot-to-crm-handoff.md.
        from app.core.entry_card import sayable_regime_line
        allowed = await _entry_register_handoff(
            state, kg, args.get("reason") or "квалификация завершена",
            extra_flags=args.get("flags") or ())
        verdict = _entry_verdict(state)
        if allowed:
            line = sayable_regime_line(verdict, allowed)
            return (f"Заявка передана специалисту. СНАЧАЛА сообщи клиенту то, что уже "
                    f"можно: {line}. Затем скажи, что специалист свяжется в рабочее "
                    f"время и подтвердит остальное. Сумм не называй.")
        return ("Заявка передана специалисту. Скажи клиенту честно: специалист свяжется "
                "в рабочее время и подтвердит условия. Сумм не называй.")

    return "Инструмент недоступен."


KG_ENTRY_SPEC = FunnelSpec(
    name="visa",                      # воронка остаётся визовой, см. app/funnels/visa.py
    system=KG_ENTRY_SYSTEM,
    tools=tools_for(["kg_entry_facts", "kg_entry_knowledge", "kg_entry_handoff"]),
    exec_tool=_kg_entry_exec_tool,
    qual_context=_entry_qual_context,
    validator_profile="kg_entry",
)


async def run_kg_entry_turn(state: DialogState, user_text: str) -> str | None:
    """Один ход клиента-иностранца по въезду в Кыргызстан."""
    # Бюджет поиска по базе — на ХОД, а не на диалог. Счётчик лежит в анкете, которая
    # переживает ход, поэтому его обязательно обнулять здесь. Найдено независимым
    # ревью 22.10: без обнуления после двух вопросов бот навсегда отвечал «бюджет
    # исчерпан» и передавал человеку, то есть ответы по базе отмирали на третьей
    # реплике клиента.
    kg_turn = _kg(state)
    kg_turn.pop("_kb_calls", None)
    kg_turn.pop("_kb_periods", None)
    # Фактический сбор за e-Visa — кодом, до модели: промпт и ремень валидатора суммы
    # запрещают, и это остаётся так для всего, чего нет в таблице Марселя от 13.11.2026.
    # Перехваченный диалог не трогаем: там отвечает менеджер.
    if not state.intercepted and await flags.get_bot_flag(
            "kg_entry_fees_reply_enabled", state.bot_id,
            settings.kg_entry_fees_reply_enabled):
        from app.knowledge.entry_fees import entry_fee_reply
        fee_reply = entry_fee_reply(user_text)
        if fee_reply:
            state.history.append({"role": "user", "content": user_text})
            state.history.append({"role": "assistant", "content": fee_reply})
            return fee_reply
    return await run_turn(state, user_text, KG_ENTRY_SPEC)
