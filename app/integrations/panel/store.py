"""ConversationStore — персистентный лог диалогов для админ-панели.

Источник данных канбана и чат-окна: карточки = диалоги (Conversation), внутри —
человекочитаемый лог сообщений (ConvMessage). Два бэкенда за единым интерфейсом
(паттерн как у StateStore):
- `MemoryConversationStore` — дефолт (тесты, офлайн-демо, один процесс);
- `PostgresConversationStore` — прод (реюз движка из crm/db.py).
Выбор — `settings.panel_backend` (env `PANEL_BACKEND=postgres`); `get_conversation_store()`.

Read-методы возвращают простые dataclass-вью (ConversationView/MessageView), чтобы UI
не зависел от ORM и одинаково работал на обоих бэкендах.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from dataclasses import dataclass, field, is_dataclass, replace
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import settings


@dataclass
class MessageView:
    sender: str           # client | bot | manager
    text: str
    created_at: datetime | None = None
    id: int = 0
    status: str = ""              # "" (входящее) | pending|sent|delivered|failed
    provider_msg_id: str = ""


@dataclass
class ConversationView:
    user_id: str              # КЛЮЧ диалога "<bot_id>:<номер>" (или просто номер в дев-демо)
    phone: str = ""           # номер клиента для отображения (fallback — user_id)
    channel: str = ""
    chat_id: str = ""
    bot_id: str = ""
    funnel: str | None = None
    stage: str = "greeting"
    intercepted: bool = False
    archived: bool = False
    qualification: dict[str, Any] = field(default_factory=dict)
    ai_summary: str = ""
    manager_next_step: str = ""
    escalation_reason: str = ""
    lead_temperature: str = "new"
    assigned_to: str = ""         # логин менеджера, ведущего диалог
    outcome: str = ""             # in_progress|office|manager|won|lost
    # Когда спросили менеджера про исход. None — ещё не спрашивали.
    sale_check_asked_at: Any = None
    # «Клиент ещё думает»: до этой даты вопрос не повторяем.
    sale_check_snooze_until: Any = None
    # Когда напомнили владельцу про ждущего клиента. None — ещё не напоминали.
    awaiting_pinged_at: Any = None
    # Сколько напоминаний уже ушло по текущему ожиданию.
    awaiting_ping_count: int = 0
    # Сумма оплаты, названная менеджером при подтверждении продажи.
    sale_amount: Any = None
    sale_currency: str = ""
    last_text: str = ""
    last_sender: str = ""
    last_message_at: datetime | None = None
    # Время первого сообщения. Заполняет только `all_conversations_for_reports`: отчётам
    # из всей истории нужна лишь эта дата, а полная загрузка 4600 диалогов — ~5 с (03.12).
    first_message_at: datetime | None = None
    followup_sent: bool = False       # legacy: автодожим отправлен (один раз)
    followup_count: int = 0           # сколько пингов дожима отправлено (ритм ~2×/неделю)
    bitrix_lead_id: str = ""          # id лида Bitrix (зеркало диалога), write-once на диалог
    bitrix_stage_by_bot: str = ""
    bitrix_dossier_by_bot: bool = False
    bitrix_deal_id: str = ""
    offer_facts: dict[str, Any] = field(default_factory=dict)  # снимок «было» для уведомления
    # Мотор готовности «Покупатели сегодня» (детерминированный, из readiness.py).
    readiness_tier: str = ""          # green|warm|noise|insufficient|"" (не считался)
    readiness_reason: str = ""
    readiness_signals: dict[str, Any] = field(default_factory=dict)
    readiness_scored_at: datetime | None = None
    estimated_value: float | None = None
    estimated_value_currency: str = ""
    outcome_reason: str = ""              # причина закрытия из справочника (ответ Медины 5)
    # Визовая карточка: отдельные поля вместо свободной анкеты (ответ Медины 6).
    # Заполняет менеджер руками; автозаполнения нет — см. db.py, там замер.
    visa_citizenship: str = ""
    visa_country: str = ""
    visa_type: str = ""
    visa_travel_dates: str = ""
    visa_cost: float | None = None
    visa_cost_currency: str = ""
    outcome_inferred: str = ""            # LLM-исход (advisory, не затирает ручной outcome)
    outcome_inferred_reason: str = ""
    # Источник лида (Click-to-WhatsApp Ads) — первое касание, write-once.
    source: str = ""                      # ad | post | "" (organic/неизвестно)
    source_id: str = ""
    source_headline: str = ""
    source_url: str = ""
    source_payload: dict[str, Any] = field(default_factory=dict)
    messages: list[MessageView] = field(default_factory=list)


_AUTO_OUTCOMES = {"in_progress", "office", "manager"}
_MANUAL_OUTCOMES = {"won", "lost"}


async def _auto_stage_flag() -> bool:
    """Тумблер авто-стадии; сбой чтения = выключен (сообщение важнее стадии)."""
    from app.config import settings
    try:
        from app.core import flags
        return bool(await flags.get_flag("auto_stage_on_manager_reply_enabled",
                                         settings.auto_stage_on_manager_reply_enabled))
    except Exception:  # noqa: BLE001
        return False


async def _maybe_advance_stage(conv, *, flag_on: bool | None = None) -> None:
    """«Новый лид» → «В работе», если тумблер включён. Сбой НЕ роняет сообщение.

    Запись сообщения клиента важнее перевода стадии: если флаг не прочитался (база
    недоступна), лучше оставить стадию как есть, чем потерять реплику.
    `flag_on` — уже прочитанный тумблер: внутри транзакции с advisory-блокировкой
    (add_message_once) второе соединение из пула брать нельзя (ревью Codex 12.12).
    """
    from app.config import settings
    from app.core.lead_stage import stage_after_manager_message

    target = stage_after_manager_message(getattr(conv, "funnel", ""),
                                         getattr(conv, "stage", ""),
                                         settings.auto_stage_funnels)
    if target is None:
        return
    on = flag_on if flag_on is not None else await _auto_stage_flag()
    if on:
        conv.stage = target


def _is_auto_downgrade(new_outcome: str, current: str) -> bool:
    """True, если авто-исход пытается перезатереть ручной финал (won/lost) — не даём."""
    return new_outcome in _AUTO_OUTCOMES and current in _MANUAL_OUTCOMES


def _apply_source(conv, source: str | None, source_id: str | None,
                  source_headline: str | None, source_url: str | None,
                  source_payload: dict | None) -> None:
    """Записать источник лида ОДНИМ блоком и только если он ещё пуст (write-once).

    Повторная доставка вебхука / второй клик по рекламе не перетирают первое касание;
    блок целиком — чтобы не было рассинхрона «headline есть, source пуст»."""
    if source is None:
        return
    if (getattr(conv, "source", "") or ""):
        return
    conv.source = source
    conv.source_id = source_id or ""
    conv.source_headline = source_headline or ""
    conv.source_url = source_url or ""
    conv.source_payload = dict(source_payload or {})


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryConversationStore:
    """Лог диалогов в памяти процесса (дефолт)."""

    def __init__(self) -> None:
        self._conv: dict[str, ConversationView] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._mid = 0
        self._audit: list[dict] = []

    async def ensure(self, user_id: str, channel: str = "", bot_id: str = "",
                     chat_id: str = "", phone: str = "") -> ConversationView:
        conv = self._conv.get(user_id)
        if conv is None:
            conv = ConversationView(user_id=user_id, phone=phone or user_id, channel=channel,
                                    bot_id=bot_id, chat_id=chat_id, last_message_at=_now())
            self._conv[user_id] = conv
        else:
            if chat_id and not conv.chat_id:
                conv.chat_id = chat_id
            if phone and not conv.phone:
                conv.phone = phone
        return conv

    async def add_message(self, user_id: str, sender: str, text: str,
                          channel: str = "", bot_id: str = "", chat_id: str = "",
                          status: str = "", provider_msg_id: str = "",
                          idempotency_key: str = "", phone: str = "",
                          counts_as_reply: bool = True) -> int:
        """`counts_as_reply=False` — сообщение видно в переписке, но диалог остаётся
        неотвеченным.

        Нужно ровно для одного случая: аварийной отписки при сбое LLM. 17-22.09.2026 бот
        шесть дней отвечал «Секундочку, уточню детали и вернусь к вам», и по `last_sender`
        диалог выглядел отвеченным — поэтому сторож «клиент ждёт» (`awaiting.py`), горячий
        лист и панель дружно считали, что всё в порядке. Отписка — не ответ, и система
        не должна принимать её за ответ.
        """
        conv = await self.ensure(user_id, channel, bot_id, chat_id, phone)
        if idempotency_key:  # дедуп: повтор той же отправки не создаёт второй записи
            for m in conv.messages:
                if getattr(m, "_idem", "") == idempotency_key:
                    return m.id
        self._mid += 1
        msg = MessageView(sender=sender, text=text, created_at=_now(), id=self._mid,
                          status=status, provider_msg_id=provider_msg_id)
        msg._idem = idempotency_key  # type: ignore[attr-defined]
        conv.messages.append(msg)
        conv.archived = False  # новое сообщение возвращает диалог в рабочие списки

        # Возврат клиента снимает АВТОМАТИЧЕСКОЕ закрытие. Без этого обещание
        # «клиент напишет снова — диалог вернётся в работу» было неправдой:
        # `_is_auto_downgrade` не даёт авто-исходам перезаписать финал, а
        # автозакрытие пишет именно `lost`. Клиент возвращался, а сторож «клиент
        # ждёт», утренний лист и касания его уже не видели — терминальный исход
        # гасит всех троих (аудит 12.11.2026).
        # Снимаем только НАШЕ закрытие: признак — причина `no_answer`, её ставит
        # только бот (`touches.NO_ANSWER_REASON`). Ручной «Слился» менеджера
        # остаётся нетронутым: человек закрыл — человек и откроет.
        if sender == "client" and conv.outcome == "lost" and conv.outcome_reason == "no_answer":
            conv.outcome = ""
            conv.outcome_reason = ""

        # Правка Медины 12.11.2026 («комбинированный вариант»): менеджер начал
        # общение — лид сам уходит из «Новый лид» во «В работе». Остальные стадии
        # двигает менеджер, это её условие.
        #
        # Флаг читается ТОЛЬКО при редком совпадении (сообщение менеджера по лиду,
        # который ещё в «Новый лид»): `get_flag` ходит в базу без кэша, и читать его
        # на каждом сообщении значило бы лишний запрос на каждую реплику бота.
        if sender == "manager":
            await _maybe_advance_stage(conv)
        if counts_as_reply:
            conv.last_text = text
            conv.last_sender = sender
            conv.last_message_at = _now()
        return msg.id

    async def idempotency_key_exists(self, idempotency_key: str) -> bool:
        return any(getattr(m, "_idem", "") == idempotency_key
                   for conv in self._conv.values() for m in conv.messages)

    async def rekey_message(self, message_id: int, idempotency_key: str) -> None:
        for conv in self._conv.values():
            for m in conv.messages:
                if m.id == message_id:
                    m._idem = idempotency_key  # type: ignore[attr-defined]
                    return

    @asynccontextmanager
    async def panel_send_lock(self, key: str):
        # Memory — только однопроцессные тесты/демо, без персистентности.
        async with self._send_locks.setdefault(key, asyncio.Lock()):
            yield

    async def message_status(self, message_id: int) -> str | None:
        return next((m.status for c in self._conv.values() for m in c.messages
                     if m.id == message_id), None)

    async def add_message_once(self, user_id: str, sender: str, text: str, *,
                               idempotency_key: str, **fields) -> tuple[int, bool]:
        """(id, создано ли сейчас). Повтор с тем же ключом не создаёт записи и не шлёт."""
        for conv in self._conv.values():
            for m in conv.messages:
                if getattr(m, "_idem", "") == idempotency_key:
                    return m.id, False
        return await self.add_message(user_id, sender, text, idempotency_key=idempotency_key,
                                      **fields), True

    async def mark_message_status(self, *, message_id: int | None = None,
                                  provider_msg_id: str | None = None, status: str,
                                  set_provider_msg_id: str | None = None) -> None:
        for conv in self._conv.values():
            for m in conv.messages:
                if (message_id is not None and m.id == message_id) or (
                        provider_msg_id and m.provider_msg_id == provider_msg_id):
                    m.status = status
                    if set_provider_msg_id:
                        m.provider_msg_id = set_provider_msg_id
                    return

    async def update_meta(self, user_id: str, *, funnel: str | None = None,
                          stage: str | None = None, qualification: dict | None = None,
                          intercepted: bool | None = None,
                          ai_summary: str | None = None,
                          manager_next_step: str | None = None,
                          escalation_reason: str | None = None,
                          lead_temperature: str | None = None,
                          assigned_to: str | None = None,
                          outcome: str | None = None,
                          followup_sent: bool | None = None,
                          followup_count: int | None = None,
                          bitrix_lead_id: str | None = None,
                          bitrix_stage_by_bot: str | None = None,
                          bitrix_dossier_by_bot: bool | None = None,
                          bitrix_deal_id: str | None = None,
                          offer_facts: dict | None = None,
                          readiness_tier: str | None = None,
                          readiness_reason: str | None = None,
                          readiness_signals: dict | None = None,
                          estimated_value: float | None = None,
                          estimated_value_currency: str | None = None,
                          outcome_reason: str | None = None,
                          outcome_inferred: str | None = None,
                          outcome_inferred_reason: str | None = None,
                          source: str | None = None, source_id: str | None = None,
                          source_headline: str | None = None, source_url: str | None = None,
                          source_payload: dict | None = None,
                          sale_check_asked_at: Any = None,
                          awaiting_pinged_at: Any = None,
                          awaiting_ping_count: Any = None,
                          sale_amount: Any = None,
                          sale_currency: str | None = None,
                          sale_check_snooze_until: Any = None,
                          clear_sale_snooze: bool = False) -> None:
        conv = await self.ensure(user_id)
        if funnel is not None:
            conv.funnel = funnel
        if stage is not None:
            conv.stage = stage
        if qualification is not None:
            conv.qualification = dict(qualification)
        if intercepted is not None:
            conv.intercepted = intercepted
        if ai_summary is not None:
            conv.ai_summary = ai_summary
        if manager_next_step is not None:
            conv.manager_next_step = manager_next_step
        if escalation_reason is not None:
            conv.escalation_reason = escalation_reason
        if lead_temperature is not None:
            conv.lead_temperature = lead_temperature
        if assigned_to is not None:
            conv.assigned_to = assigned_to
        if outcome is not None and not _is_auto_downgrade(outcome, conv.outcome):
            conv.outcome = outcome
        if followup_sent is not None:
            conv.followup_sent = followup_sent
        if followup_count is not None:
            conv.followup_count = followup_count
        if bitrix_lead_id is not None:
            conv.bitrix_lead_id = bitrix_lead_id
        if bitrix_stage_by_bot is not None:
            conv.bitrix_stage_by_bot = bitrix_stage_by_bot
        if bitrix_dossier_by_bot is not None:
            conv.bitrix_dossier_by_bot = bitrix_dossier_by_bot
        if bitrix_deal_id is not None:
            conv.bitrix_deal_id = bitrix_deal_id
        if offer_facts is not None:
            conv.offer_facts = dict(offer_facts)
        if readiness_tier is not None:
            conv.readiness_tier = readiness_tier
            conv.readiness_scored_at = _now()
        if readiness_reason is not None:
            conv.readiness_reason = readiness_reason
        if readiness_signals is not None:
            conv.readiness_signals = dict(readiness_signals)
        if estimated_value is not None:
            conv.estimated_value = estimated_value
            # валюту пишем только вместе со значением (иначе рассинхрон: число $800, валюта "")
            conv.estimated_value_currency = estimated_value_currency or ""
        if outcome_reason is not None:
            conv.outcome_reason = outcome_reason
        if outcome_inferred is not None:
            conv.outcome_inferred = outcome_inferred
        if outcome_inferred_reason is not None:
            conv.outcome_inferred_reason = outcome_inferred_reason
        _apply_source(conv, source, source_id, source_headline, source_url, source_payload)
        if sale_check_asked_at is not None:
            conv.sale_check_asked_at = sale_check_asked_at
        if awaiting_pinged_at is not None:
            conv.awaiting_pinged_at = awaiting_pinged_at
        if awaiting_ping_count is not None:
            conv.awaiting_ping_count = int(awaiting_ping_count)
        if sale_amount is not None:
            conv.sale_amount = float(sale_amount)
        if sale_currency is not None:
            conv.sale_currency = sale_currency
        if sale_check_snooze_until is not None:
            conv.sale_check_snooze_until = sale_check_snooze_until
        if clear_sale_snooze:
            conv.sale_check_snooze_until = None

    async def set_intercepted(self, user_id: str, value: bool) -> None:
        await self.update_meta(user_id, intercepted=value)

    async def set_archived(self, user_id: str, value: bool) -> None:
        conv = await self.ensure(user_id)
        conv.archived = value

    async def set_archived_many(self, user_ids: list[str], value: bool = True) -> int:
        count = 0
        for user_id in dict.fromkeys(user_ids):
            conv = self._conv.get(user_id)
            if conv is not None and conv.archived != value:
                conv.archived = value
                count += 1
        return count

    async def all_conversations(self) -> list[ConversationView]:
        return [c for c in self._conv.values() if not c.archived]

    async def all_conversations_light(self) -> list[ConversationView]:
        """То же, но без гарантии сообщений — для сводок (buyers), где текст не нужен."""
        return [c for c in self._conv.values() if not c.archived]

    async def all_conversations_for_reports(self) -> list[ConversationView]:
        """Для отчётов: без истории, но с датой первого сообщения — как в Postgres."""
        out = []
        for c in self._conv.values():
            if c.archived:
                continue
            # Даты к UTC, как `reports._aware`: смесь naive/aware ломала бы min().
            stamps = [m.created_at if m.created_at.tzinfo else m.created_at.replace(tzinfo=timezone.utc)
                      for m in (getattr(c, "messages", None) or []) if isinstance(m.created_at, datetime)]
            out.append(replace(c, messages=[], first_message_at=min(stamps) if stamps else None))
        return out

    async def all_conversations_for_cards(self) -> list[ConversationView]:
        """Для инбокса/доски/счётчиков: та же свёртка истории, что в боевом Postgres.

        В памяти история под рукой, и соблазн вернуть её целиком велик. Но тогда тесты
        на памяти видят одно, а прод — другое, и регрессия в боевой ветке проходит мимо
        них: 21.10 так уехал `ImportError` в карточном загрузчике. Свёртка здесь держит
        оба бэкенда в одной форме данных.
        """
        from app.core.leadstate import UNSEEN_MIN_CLIENT_MSGS
        out = []
        for conv in self._conv.values():
            if conv.archived:
                continue
            messages = list(getattr(conv, "messages", None) or [])
            clients = sum(1 for m in messages if getattr(m, "sender", "") == "client")
            ours = any(getattr(m, "sender", "") in ("bot", "manager") for m in messages)
            stubs = [MessageView(sender="client", text="")
                     for _ in range(min(clients, UNSEEN_MIN_CLIENT_MSGS))]
            if ours:
                stubs.append(MessageView(sender="bot", text=""))
            if messages and not stubs:
                stubs.append(MessageView(sender="", text=""))
            view = replace(conv, messages=stubs) if is_dataclass(conv) else conv
            out.append(view)
        return out

    async def list_audit(self, limit: int = 200) -> list[dict]:
        """Последние записи аудита (новые сверху)."""
        return list(reversed(self._audit[-limit:]))

    async def set_visa_fields(self, user_id: str, *, citizenship: str | None = None,
                              country: str | None = None, visa_type: str | None = None,
                              travel_dates: str | None = None, cost: float | None = None,
                              cost_currency: str | None = None,
                              clear_cost: bool = False) -> None:
        """Отдельные поля визовой карточки — их заполняет МЕНЕДЖЕР руками.

        `None` значит «не трогать поле», пустая строка — «очистить». Та же договорённость,
        что у `outcome_reason`: иначе повторное открытие формы без одного поля стирало бы
        уже введённое (ревью 12.11.2026 поймало это на кнопке «Слился»).

        Стоимость числовая, поэтому для неё нужен отдельный `clear_cost`: `None` у числа
        неотличимо от «не трогать», а менеджеру надо уметь и стереть ошибочную сумму.
        """
        conv = self._conv.get(user_id)
        if conv is None:
            return
        if citizenship is not None:
            conv.visa_citizenship = citizenship
        if country is not None:
            conv.visa_country = country
        if visa_type is not None:
            conv.visa_type = visa_type
        if travel_dates is not None:
            conv.visa_travel_dates = travel_dates
        if clear_cost:
            conv.visa_cost = None
        elif cost is not None:
            conv.visa_cost = cost
        if cost_currency is not None:
            conv.visa_cost_currency = cost_currency

    async def claim_outcome(self, user_id: str, outcome: str) -> bool:
        """Атомарно поставить ФИНАЛЬНЫЙ исход (`won`/`lost`), если его ещё нет.

        True — защёлка наша, можно идти в Битрикс. Нужна именно атомарность: по ссылке из
        телеграма легко тапнуть дважды (двойной клик, ретрай браузера), а «прочитал —
        проверил — записал» в двух запросах пропускает оба тапа и шлёт в портал два
        `crm.lead.update`. Рабочие авто-статусы оркестратора (`in_progress`/`office`/
        `manager`) финалом не считаются и защёлку не занимают.
        """
        conv = self._conv.get(user_id)
        if conv is None or (conv.outcome or "") in ("won", "lost"):
            return False
        conv.outcome = outcome
        return True

    async def claim(self, user_id: str, manager: str) -> bool:
        """Закрепить диалог за менеджером, если свободен или уже его. True — владеет manager."""
        conv = await self.ensure(user_id)
        if conv.assigned_to in ("", manager):
            conv.assigned_to = manager
            return True
        return False

    async def release_claim(self, user_id: str) -> None:
        conv = await self.ensure(user_id)
        conv.assigned_to = ""

    async def add_audit(self, manager: str, action: str, user_id: str = "", detail: str = "") -> None:
        self._audit.append({"manager": manager, "action": action, "user_id": user_id,
                            "detail": detail, "created_at": _now()})

    async def audit_exists(self, action: str, detail_prefix: str) -> bool:
        """Есть ли запись журнала с таким действием и началом текста (B3: «продажа по делу
        уже записана», чтобы после сбоя панели не писать её второй раз)."""
        return any(a["action"] == action and str(a["detail"] or "").startswith(detail_prefix)
                   for a in self._audit)

    async def list_cards(self, funnel: str) -> list[ConversationView]:
        items = [c for c in self._conv.values() if c.funnel == funnel and not c.archived]
        items.sort(key=lambda c: c.last_message_at or _now(), reverse=True)
        return items

    async def get(self, user_id: str) -> ConversationView | None:
        return self._conv.get(user_id)


class PostgresConversationStore:
    """Лог диалогов в Postgres (прод). sessionmaker инъектируется в тестах."""

    def __init__(self, sessionmaker: async_sessionmaker | None = None) -> None:
        self._sessionmaker = sessionmaker

    def _sm(self) -> async_sessionmaker:
        if self._sessionmaker is None:
            from app.integrations.crm.db import get_sessionmaker
            self._sessionmaker = get_sessionmaker()
        return self._sessionmaker

    async def _ensure_row(self, session, user_id: str, channel: str, bot_id: str,
                          chat_id: str = "", phone: str = ""):
        from app.integrations.crm.db import Conversation
        conv = (await session.execute(
            select(Conversation).where(Conversation.user_id == user_id)
        )).scalar_one_or_none()
        if conv is None:
            conv = Conversation(user_id=user_id, phone=phone or user_id, channel=channel,
                                bot_id=bot_id, chat_id=chat_id)
            session.add(conv)
            await session.flush()
        else:
            if chat_id and not conv.chat_id:
                conv.chat_id = chat_id
            if phone and not (conv.phone or ""):
                conv.phone = phone
        return conv

    async def ensure(self, user_id: str, channel: str = "", bot_id: str = "",
                     chat_id: str = "", phone: str = "") -> None:
        async with self._sm()() as session:
            await self._ensure_row(session, user_id, channel, bot_id, chat_id, phone)
            await session.commit()

    async def add_message(self, user_id: str, sender: str, text: str,
                          channel: str = "", bot_id: str = "", chat_id: str = "",
                          status: str = "", provider_msg_id: str = "",
                          idempotency_key: str = "", phone: str = "",
                          counts_as_reply: bool = True) -> int:
        from app.integrations.crm.db import ConvMessage
        async with self._sm()() as session:
            conv = await self._ensure_row(session, user_id, channel, bot_id, chat_id, phone)
            if idempotency_key:  # дедуп повторной отправки
                existing = (await session.execute(
                    select(ConvMessage).where(ConvMessage.idempotency_key == idempotency_key)
                )).scalar_one_or_none()
                if existing is not None:
                    return existing.id
            msg = ConvMessage(conversation_id=conv.id, sender=sender, text=text,
                              status=status, provider_msg_id=provider_msg_id,
                              idempotency_key=idempotency_key)
            session.add(msg)
            conv.archived = False  # новое сообщение возвращает диалог в рабочие списки

            # Возврат клиента снимает АВТОМАТИЧЕСКОЕ закрытие. Без этого обещание
            # «клиент напишет снова — диалог вернётся в работу» было неправдой:
            # `_is_auto_downgrade` не даёт авто-исходам перезаписать финал, а
            # автозакрытие пишет именно `lost`. Клиент возвращался, а сторож
            # «клиент ждёт», утренний лист и касания его уже не видели —
            # терминальный исход гасит всех троих (аудит 12.11.2026).
            # Снимаем только НАШЕ закрытие: причину `no_answer` ставит один бот.
            # Ручной «Слился» менеджера остаётся: человек закрыл — человек откроет.
            if (sender == "client" and conv.outcome == "lost"
                    and getattr(conv, "outcome_reason", "") == "no_answer"):
                conv.outcome = ""
                conv.outcome_reason = ""
            if sender != "client":
                conv.reply_alert_at = None  # ответили — следующее ожидание новое (B2c)

            # Правка Медины 12.11.2026 («комбинированный вариант»): менеджер начал
            # общение — лид сам уходит из «Новый лид» во «В работе». Остальные стадии
            # двигает менеджер, это её условие.
            #
            # Флаг читается ТОЛЬКО при редком совпадении (сообщение менеджера по лиду,
            # который ещё в «Новый лид»): `get_flag` ходит в базу без кэша, и читать его
            # на каждом сообщении значило бы лишний запрос на каждую реплику бота.
            if sender == "manager":
                await _maybe_advance_stage(conv)
            if counts_as_reply:
                conv.last_text = text
                conv.last_sender = sender
                conv.last_message_at = _now()
            await session.commit()
            return msg.id

    async def idempotency_key_exists(self, idempotency_key: str) -> bool:
        from app.integrations.crm.db import ConvMessage
        async with self._sm()() as session:
            return (await session.execute(select(ConvMessage.id).where(
                ConvMessage.idempotency_key == idempotency_key).limit(1))).scalar_one_or_none() is not None

    async def rekey_message(self, message_id: int, idempotency_key: str) -> None:
        from app.integrations.crm.db import ConvMessage
        async with self._sm()() as session:
            await session.execute(update(ConvMessage).where(ConvMessage.id == message_id)
                                  .values(idempotency_key=idempotency_key))
            await session.commit()

    @asynccontextmanager
    async def panel_send_lock(self, key: str):
        """Блокировка всей попытки M2; рестарт освобождает её.

        Соединение блокировки отделяем от пула: и владельцы разных ключей, и
        ожидающие дубли должны оставлять пул свободным для записи результата.
        При выходе session закрывает отделённое соединение и откатывает транзакцию.
        Пространство ключей отличается от блокировки вставки add_message_once.
        """
        from sqlalchemy import text as sql
        async with self._sm()() as session:
            if session.bind.dialect.name != "postgresql":
                raise RuntimeError("panel_send_once requires PostgreSQL")
            connection = await session.connection()
            connection.sync_connection.detach()
            await session.execute(sql(
                "SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"
            ), {"k": "panel-attempt:" + key})
            yield

    async def message_status(self, message_id: int) -> str | None:
        from app.integrations.crm.db import ConvMessage
        async with self._sm()() as session:
            return await session.scalar(select(ConvMessage.status).where(
                ConvMessage.id == message_id))

    async def add_message_once(self, user_id: str, sender: str, text: str, *,
                               idempotency_key: str, channel: str = "", bot_id: str = "",
                               chat_id: str = "", status: str = "", phone: str = "") -> tuple[int, bool]:
        """(id, создано ли сейчас) — атомарно. Индекс по ключу не уникальный (legacy-таблица),
        поэтому на Postgres проверка и вставка идут под транзакционной advisory-блокировкой
        ключа: два одновременных запроса с одним ключом не создадут две записи и не отправят
        клиенту дважды (ревью B1, находка 1)."""
        from sqlalchemy import text as sql
        from app.integrations.crm.db import ConvMessage
        if not idempotency_key:
            raise ValueError("idempotency_key required")
        # Тумблер — ДО транзакции: внутри неё уже занято соединение и advisory-блокировка.
        stage_flag = await _auto_stage_flag() if sender == "manager" else False
        async with self._sm()() as session:
            if session.bind.dialect.name == "postgresql":
                await session.execute(sql("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                                      {"k": idempotency_key})
            existing = (await session.execute(select(ConvMessage.id).where(
                ConvMessage.idempotency_key == idempotency_key).limit(1))).scalar_one_or_none()
            if existing is not None:
                return existing, False
            conv = await self._ensure_row(session, user_id, channel, bot_id, chat_id, phone)
            msg = ConvMessage(conversation_id=conv.id, sender=sender, text=text, status=status,
                              idempotency_key=idempotency_key)
            session.add(msg)
            conv.archived = False
            if sender != "client":
                conv.reply_alert_at = None
            # Как в add_message: ответ менеджера из панели (panel_send_once, ON с 02.12)
            # тоже переводит «Новый лид» → «В работе». Без этого с 02.12 стадию двигали
            # только реплики из WhatsApp (симуляция 12.12: 157 случаев).
            if sender == "manager":
                await _maybe_advance_stage(conv, flag_on=stage_flag)
            conv.last_text = text
            conv.last_sender = sender
            conv.last_message_at = _now()
            await session.commit()
            return msg.id, True

    async def mark_message_status(self, *, message_id: int | None = None,
                                  provider_msg_id: str | None = None, status: str,
                                  set_provider_msg_id: str | None = None) -> None:
        from app.integrations.crm.db import ConvMessage
        async with self._sm()() as session:
            q = select(ConvMessage)
            if message_id is not None:
                q = q.where(ConvMessage.id == message_id)
            elif provider_msg_id:
                q = q.where(ConvMessage.provider_msg_id == provider_msg_id)
            else:
                return
            msg = (await session.execute(q.limit(1))).scalar_one_or_none()
            if msg is None:
                return
            msg.status = status
            if set_provider_msg_id:
                msg.provider_msg_id = set_provider_msg_id
            await session.commit()

    async def update_meta(self, user_id: str, *, funnel: str | None = None,
                          stage: str | None = None, qualification: dict | None = None,
                          intercepted: bool | None = None,
                          ai_summary: str | None = None,
                          manager_next_step: str | None = None,
                          escalation_reason: str | None = None,
                          lead_temperature: str | None = None,
                          assigned_to: str | None = None,
                          outcome: str | None = None,
                          followup_sent: bool | None = None,
                          followup_count: int | None = None,
                          bitrix_lead_id: str | None = None,
                          bitrix_stage_by_bot: str | None = None,
                          bitrix_dossier_by_bot: bool | None = None,
                          bitrix_deal_id: str | None = None,
                          offer_facts: dict | None = None,
                          readiness_tier: str | None = None,
                          readiness_reason: str | None = None,
                          readiness_signals: dict | None = None,
                          estimated_value: float | None = None,
                          estimated_value_currency: str | None = None,
                          outcome_reason: str | None = None,
                          outcome_inferred: str | None = None,
                          outcome_inferred_reason: str | None = None,
                          source: str | None = None, source_id: str | None = None,
                          source_headline: str | None = None, source_url: str | None = None,
                          source_payload: dict | None = None,
                          sale_check_asked_at: Any = None,
                          awaiting_pinged_at: Any = None,
                          awaiting_ping_count: Any = None,
                          sale_amount: Any = None,
                          sale_currency: str | None = None,
                          sale_check_snooze_until: Any = None,
                          clear_sale_snooze: bool = False) -> None:
        async with self._sm()() as session:
            conv = await self._ensure_row(session, user_id, "", "")
            if funnel is not None:
                conv.funnel = funnel
            if stage is not None:
                conv.stage = stage
            if qualification is not None:
                conv.qualification = dict(qualification)
            if intercepted is not None:
                conv.intercepted = intercepted
            if ai_summary is not None:
                conv.ai_summary = ai_summary
            if manager_next_step is not None:
                conv.manager_next_step = manager_next_step
            if escalation_reason is not None:
                conv.escalation_reason = escalation_reason
            if lead_temperature is not None:
                conv.lead_temperature = lead_temperature
            if assigned_to is not None:
                conv.assigned_to = assigned_to
                conv.assigned_at = _now() if assigned_to else None
            if outcome is not None and not _is_auto_downgrade(outcome, conv.outcome or ""):
                conv.outcome = outcome
            if followup_sent is not None:
                conv.followup_sent = followup_sent
            if followup_count is not None:
                conv.followup_count = followup_count
            if bitrix_lead_id is not None:
                conv.bitrix_lead_id = bitrix_lead_id
            if bitrix_stage_by_bot is not None:
                conv.bitrix_stage_by_bot = bitrix_stage_by_bot
            if bitrix_dossier_by_bot is not None:
                conv.bitrix_dossier_by_bot = bitrix_dossier_by_bot
            if bitrix_deal_id is not None:
                conv.bitrix_deal_id = bitrix_deal_id
            if offer_facts is not None:
                conv.offer_facts = dict(offer_facts)
            if readiness_tier is not None:
                conv.readiness_tier = readiness_tier
                conv.readiness_scored_at = _now()
            if readiness_reason is not None:
                conv.readiness_reason = readiness_reason
            if readiness_signals is not None:
                conv.readiness_signals = dict(readiness_signals)
            if estimated_value is not None:
                conv.estimated_value = estimated_value
                conv.estimated_value_currency = estimated_value_currency or ""
            if outcome_reason is not None:
                conv.outcome_reason = outcome_reason
            if outcome_inferred is not None:
                conv.outcome_inferred = outcome_inferred
            if outcome_inferred_reason is not None:
                conv.outcome_inferred_reason = outcome_inferred_reason
            _apply_source(conv, source, source_id, source_headline, source_url, source_payload)
            if sale_check_asked_at is not None:
                conv.sale_check_asked_at = sale_check_asked_at
            if awaiting_pinged_at is not None:
                conv.awaiting_pinged_at = awaiting_pinged_at
            if awaiting_ping_count is not None:
                conv.awaiting_ping_count = int(awaiting_ping_count)
            if sale_amount is not None:
                conv.sale_amount = float(sale_amount)
            if sale_currency is not None:
                conv.sale_currency = sale_currency
            if sale_check_snooze_until is not None:
                conv.sale_check_snooze_until = sale_check_snooze_until
            if clear_sale_snooze:
                conv.sale_check_snooze_until = None
            await session.commit()

    async def set_intercepted(self, user_id: str, value: bool) -> None:
        await self.update_meta(user_id, intercepted=value)

    async def set_archived(self, user_id: str, value: bool) -> None:
        async with self._sm()() as session:
            conv = await self._ensure_row(session, user_id, "", "")
            conv.archived = value
            await session.commit()

    async def set_archived_many(self, user_ids: list[str], value: bool = True) -> int:
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return 0
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            result = await session.execute(
                update(Conversation)
                .where(Conversation.user_id.in_(ids))
                .where(Conversation.archived.is_not(value))
                .values(archived=value)
            )
            await session.commit()
            return int(result.rowcount or 0)

    async def set_visa_fields(self, user_id: str, *, citizenship: str | None = None,
                              country: str | None = None, visa_type: str | None = None,
                              travel_dates: str | None = None, cost: float | None = None,
                              cost_currency: str | None = None,
                              clear_cost: bool = False) -> None:
        """Отдельные поля визовой карточки — их заполняет МЕНЕДЖЕР руками.

        `None` значит «не трогать поле», пустая строка — «очистить». Та же договорённость,
        что у `outcome_reason`: иначе повторное открытие формы без одного поля стирало бы
        уже введённое (ревью 12.11.2026 поймало это на кнопке «Слился»).

        Стоимость числовая, поэтому для неё нужен отдельный `clear_cost`: `None` у числа
        неотличимо от «не трогать», а менеджеру надо уметь и стереть ошибочную сумму.
        """
        async with self._sm()() as session:
            # `get`, а не `_ensure_row`: строки нет — значит диалога нет, и
            # создавать пустую `Conversation` без канала незачем. Memory-хранилище
            # ведёт себя так же, расхождения между реализациями быть не должно
            # (ревью 12.11.2026).
            from app.integrations.crm.db import Conversation
            conv = await session.scalar(
                select(Conversation).where(Conversation.user_id == user_id))
            if conv is None:
                return
            if citizenship is not None:
                conv.visa_citizenship = citizenship
            if country is not None:
                conv.visa_country = country
            if visa_type is not None:
                conv.visa_type = visa_type
            if travel_dates is not None:
                conv.visa_travel_dates = travel_dates
            if clear_cost:
                conv.visa_cost = None
            elif cost is not None:
                conv.visa_cost = cost
            if cost_currency is not None:
                conv.visa_cost_currency = cost_currency
            await session.commit()

    async def claim_outcome(self, user_id: str, outcome: str) -> bool:
        """Атомарно поставить ФИНАЛЬНЫЙ исход (`won`/`lost`), если его ещё нет.

        True — защёлка наша, можно идти в Битрикс. Нужна именно атомарность: по ссылке из
        телеграма легко тапнуть дважды (двойной клик, ретрай браузера), а «прочитал —
        проверил — записал» в двух запросах пропускает оба тапа и шлёт в портал два
        `crm.lead.update`. Рабочие авто-статусы оркестратора (`in_progress`/`office`/
        `manager`) финалом не считаются и защёлку не занимают.
        """
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            res = await session.execute(
                update(Conversation)
                .where(Conversation.user_id == user_id)
                .where(or_(Conversation.outcome.is_(None),
                          Conversation.outcome.not_in(("won", "lost"))))
                .values(outcome=outcome))
            await session.commit()
            return bool(res.rowcount)

    async def claim(self, user_id: str, manager: str) -> bool:
        """Атомарно закрепить диалог за менеджером, если свободен или уже его."""
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            conv = await self._ensure_row(session, user_id, "", "")
            if (conv.assigned_to or "") in ("", manager):
                conv.assigned_to = manager
                conv.assigned_at = _now()
                await session.commit()
                return True
            return False

    async def release_claim(self, user_id: str) -> None:
        await self.update_meta(user_id, assigned_to="")

    async def all_conversations(self) -> list[ConversationView]:
        """Все диалоги с сообщениями — для аналитики."""
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            rows = (await session.execute(
                select(Conversation).options(selectinload(Conversation.messages))
                .where(Conversation.archived.is_not(True))
            )).scalars().all()
            views = []
            for conv in rows:
                v = _view(conv)
                v.messages = [
                    MessageView(sender=m.sender, text=m.text, created_at=m.created_at,
                                id=m.id, status=getattr(m, "status", "") or "")
                    for m in conv.messages
                ]
                views.append(v)
            return views

    async def all_conversations_light(self) -> list[ConversationView]:
        """Как all_conversations, но БЕЗ загрузки сообщений — для сводок (лента покупателей).
        `_view` читает только скалярные колонки, поэтому selectinload не нужен."""
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            rows = (await session.execute(
                select(Conversation).where(Conversation.archived.is_not(True))
            )).scalars().all()
            return [_view(conv) for conv in rows]

    async def all_conversations_for_reports(self) -> list[ConversationView]:
        """Для отчётов: скаляры диалога + MIN(created_at) сообщений одним запросом.

        `compute_reports` из истории берёт только дату первого сообщения. Полная загрузка
        (`all_conversations`) тянула 71 тыс. сообщений ради неё: ~5 с на открытие отчёта."""
        from sqlalchemy import func
        from app.integrations.crm.db import Conversation, ConvMessage as Message
        async with self._sm()() as session:
            rows = (await session.execute(
                select(Conversation).where(Conversation.archived.is_not(True))
            )).scalars().all()
            firsts = dict((await session.execute(
                select(Message.conversation_id, func.min(Message.created_at))
                .group_by(Message.conversation_id)
            )).all())
            views = []
            for conv in rows:
                v = _view(conv)
                v.first_message_at = firsts.get(conv.id)
                views.append(v)
            return views

    async def all_conversations_for_cards(self) -> list[ConversationView]:
        """Карточки инбокса/доски/счётчиков: лёгкие строки + ТОЛЬКО те признаки истории,
        которые читают детекторы `is_noise`/`is_silent`.

        Зачем. `all_conversations()` тянула каждый диалог вместе со всеми сообщениями, а
        инбокс опрашивается раз в 10 с, счётчик — раз в 12 с, доска — раз в 15 с. Замер
        прода 20.10.2026: 3488 диалогов и 52 812 сообщений на КАЖДЫЙ опрос, страница
        инбокса 2,1 МБ, `/admin/stats` 5,3 с при пустом ответе, контейнер в 100% CPU.

        Детекторам из истории нужны ровно три факта: есть ли сообщения вообще, есть ли
        среди них наша реплика (бот/менеджер) и сколько реплик клиента — но не больше
        порога `UNSEEN_MIN_CLIENT_MSGS`. Считаем их одним GROUP BY и подставляем
        ЗАГЛУШКИ сообщений: на этих данных `_has_message`, `_has_bot_or_manager_message`,
        `_only_client_messages` и `looks_unseen_conversation` дают тот же ответ, что и на
        полной истории — равенство закреплено `tests/test_inbox_card_loader.py`.
        Текста сообщений здесь нет: карточке он нужен только из `last_text`.
        """
        from sqlalchemy import func
        from app.core.leadstate import UNSEEN_MIN_CLIENT_MSGS
        from app.integrations.crm.db import Conversation, ConvMessage
        async with self._sm()() as session:
            rows = (await session.execute(
                select(Conversation).where(Conversation.archived.is_not(True))
            )).scalars().all()
            stats = (await session.execute(
                select(
                    ConvMessage.conversation_id,
                    func.count().label("total"),
                    func.count().filter(ConvMessage.sender == "client").label("clients"),
                    func.count().filter(ConvMessage.sender.in_(("bot", "manager"))).label("ours"),
                ).group_by(ConvMessage.conversation_id)
            )).all()
            by_conv = {r[0]: (r[1], r[2], r[3]) for r in stats}
            views = []
            for conv in rows:
                total, clients, ours = by_conv.get(conv.id, (0, 0, 0))
                stubs = [MessageView(sender="client", text="")
                         for _ in range(min(clients, UNSEEN_MIN_CLIENT_MSGS))]
                if ours:
                    stubs.append(MessageView(sender="bot", text=""))
                if total and not stubs:
                    # Ни клиента, ни нашей реплики (служебные отправители): история не
                    # пуста, и `_has_message` обязан это видеть.
                    stubs.append(MessageView(sender="", text=""))
                v = _view(conv)
                v.messages = stubs
                views.append(v)
            return views

    async def add_audit(self, manager: str, action: str, user_id: str = "", detail: str = "") -> None:
        from app.integrations.crm.db import AuditLog
        async with self._sm()() as session:
            session.add(AuditLog(manager=manager, action=action, user_id=user_id, detail=detail))
            await session.commit()

    async def audit_exists(self, action: str, detail_prefix: str) -> bool:
        from app.integrations.crm.db import AuditLog
        async with self._sm()() as session:
            row = await session.scalar(
                select(AuditLog.id).where(AuditLog.action == action,
                                          AuditLog.detail.like(detail_prefix + "%")).limit(1))
            return row is not None

    async def list_audit(self, limit: int = 200) -> list[dict]:
        from app.integrations.crm.db import AuditLog
        async with self._sm()() as session:
            rows = (await session.execute(
                select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
            )).scalars().all()
            return [{"manager": r.manager, "action": r.action, "user_id": r.user_id,
                     "detail": r.detail, "created_at": r.created_at} for r in rows]

    async def list_cards(self, funnel: str) -> list[ConversationView]:
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            rows = (await session.execute(
                select(Conversation).where(Conversation.funnel == funnel)
                .where(Conversation.archived.is_not(True))
                .order_by(Conversation.last_message_at.desc())
            )).scalars().all()
            return [_view(r) for r in rows]

    async def get(self, user_id: str) -> ConversationView | None:
        from app.integrations.crm.db import Conversation
        async with self._sm()() as session:
            conv = (await session.execute(
                select(Conversation).options(selectinload(Conversation.messages))
                .where(Conversation.user_id == user_id)
            )).scalar_one_or_none()
            if conv is None:
                return None
            view = _view(conv)
            view.messages = [
                MessageView(sender=m.sender, text=m.text, created_at=m.created_at,
                            id=m.id, status=getattr(m, "status", "") or "",
                            provider_msg_id=getattr(m, "provider_msg_id", "") or "")
                for m in conv.messages
            ]
            return view


def _view(conv) -> ConversationView:
    """ORM Conversation → ConversationView (без сообщений)."""
    return ConversationView(
        user_id=conv.user_id, phone=(getattr(conv, "phone", "") or conv.user_id),
        channel=conv.channel, chat_id=conv.chat_id, bot_id=conv.bot_id,
        funnel=conv.funnel, stage=conv.stage, intercepted=conv.intercepted,
        archived=getattr(conv, "archived", False) or False,
        qualification=dict(conv.qualification or {}),
        ai_summary=getattr(conv, "ai_summary", "") or "",
        manager_next_step=getattr(conv, "manager_next_step", "") or "",
        escalation_reason=getattr(conv, "escalation_reason", "") or "",
        lead_temperature=getattr(conv, "lead_temperature", "new") or "new",
        assigned_to=getattr(conv, "assigned_to", "") or "",
        outcome=getattr(conv, "outcome", "") or "",
        # Без этой строки причина закрытия писалась в базу и НЕ читалась обратно:
        # на боевом Postgres карточка всегда показывала «причина не выбрана», менеджер
        # жал снова и снова. Тесты этого не видели — они шли по memory-хранилищу,
        # которое отдаёт сам объект. Найдено ревью 12.11.2026.
        outcome_reason=getattr(conv, "outcome_reason", "") or "",
        visa_citizenship=getattr(conv, "visa_citizenship", "") or "",
        visa_country=getattr(conv, "visa_country", "") or "",
        visa_type=getattr(conv, "visa_type", "") or "",
        visa_travel_dates=getattr(conv, "visa_travel_dates", "") or "",
        visa_cost=getattr(conv, "visa_cost", None),
        visa_cost_currency=getattr(conv, "visa_cost_currency", "") or "",
        sale_check_asked_at=getattr(conv, "sale_check_asked_at", None),
        sale_check_snooze_until=getattr(conv, "sale_check_snooze_until", None),
        awaiting_pinged_at=getattr(conv, "awaiting_pinged_at", None),
        awaiting_ping_count=int(getattr(conv, "awaiting_ping_count", 0) or 0),
        sale_amount=getattr(conv, "sale_amount", None),
        sale_currency=getattr(conv, "sale_currency", "") or "",
        last_text=conv.last_text,
        last_sender=conv.last_sender, last_message_at=conv.last_message_at,
        followup_sent=getattr(conv, "followup_sent", False) or False,
        followup_count=int(getattr(conv, "followup_count", 0) or 0),
        bitrix_lead_id=getattr(conv, "bitrix_lead_id", "") or "",
        bitrix_stage_by_bot=getattr(conv, "bitrix_stage_by_bot", "") or "",
        bitrix_dossier_by_bot=bool(getattr(conv, "bitrix_dossier_by_bot", False)),
        bitrix_deal_id=getattr(conv, "bitrix_deal_id", "") or "",
        offer_facts=dict(getattr(conv, "offer_facts", None) or {}),
        readiness_tier=getattr(conv, "readiness_tier", "") or "",
        readiness_reason=getattr(conv, "readiness_reason", "") or "",
        readiness_signals=dict(getattr(conv, "readiness_signals", None) or {}),
        readiness_scored_at=getattr(conv, "readiness_scored_at", None),
        estimated_value=getattr(conv, "estimated_value", None),
        estimated_value_currency=getattr(conv, "estimated_value_currency", "") or "",
        outcome_inferred=getattr(conv, "outcome_inferred", "") or "",
        outcome_inferred_reason=getattr(conv, "outcome_inferred_reason", "") or "",
        source=getattr(conv, "source", "") or "",
        source_id=getattr(conv, "source_id", "") or "",
        source_headline=getattr(conv, "source_headline", "") or "",
        source_url=getattr(conv, "source_url", "") or "",
        source_payload=dict(getattr(conv, "source_payload", None) or {}),
    )


_memory_store = MemoryConversationStore()
_pg_store: PostgresConversationStore | None = None


def get_conversation_store():
    """Сконфигурированный бэкенд (singleton). По умолчанию — in-memory."""
    global _pg_store
    if settings.panel_backend == "postgres":
        if _pg_store is None:
            _pg_store = PostgresConversationStore()
        return _pg_store
    return _memory_store
