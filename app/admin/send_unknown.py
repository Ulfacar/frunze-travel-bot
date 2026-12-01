"""Статус «неизвестно» у ручного сообщения менеджера (ТЗ MSG-02, флаг OFF).

Зачем. С пилота менеджеры отвечают только из панели. Если Wappi принял запрос, а ответ
не дошёл до нас (таймаут чтения, обрыв соединения, 5xx шлюза), сообщение МОГЛО уйти
клиенту. Сейчас такое сообщение получает «не доставлено» и кнопку «Повторить» — повтор
отправляет клиенту второе такое же сообщение (ревью pm/ux 30.10, тест
`test_timeout_then_retry_sends_twice`).

Правило то же, что уже действует для файлов (`send_file` в `router.py`, ревью B2a):

* **не доставлено** (`failed`) — запрос до Wappi точно не дошёл или Wappi явно отказал:
  нет соединения (`ConnectError`, `ConnectTimeout`, `PoolTimeout`), ответ 4xx (402 «не
  оплачено», 401, 400), канал не настроен, нет адаптера;
* **неизвестно** (`unknown`) — запрос мог быть принят: таймаут чтения/записи, обрыв
  соединения после отправки, ответ 5xx, ответ 2xx без id сообщения (тело-ошибка, не
  JSON — `SendOutcomeUnknown`), отменённый запрос.

Повтор `unknown` сервер выполняет только с явным подтверждением (`confirm=1` в форме):
менеджер видит «Клиент может получить сообщение дважды». Подтверждение относится к тому
`unknown`, которое менеджер видел: кнопка несёт отметку попытки (`seen`), каждая
завершённая попытка повтора её меняет. Две вкладки или два клика, оба по одному `unknown`,
после нового таймаута первого не дают третьей копии — второму нужно подтвердить заново
(ревью pdf 30.10, проба P1c). Флаг
`panel_send_unknown_status_enabled`, дефолт OFF: без него всё как было — `failed`.
"""
from __future__ import annotations

import asyncio
import secrets

import httpx

FLAG = "panel_send_unknown_status_enabled"
CONFIRM_FIELD = "confirm"
SEEN_FIELD = "seen"

# Отметка попытки: «запуск процесса.номер завершённой попытки». Живёт в памяти процесса,
# как и блокировки повтора в `router.resend` (один воркер uvicorn). После перезапуска
# меняется первая часть — любая страница, открытая до него, требует нового подтверждения.
_BOOT = secrets.token_hex(4)
_attempts: dict[int, int] = {}

# Запрос до провайдера не ушёл — повтор безопасен.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
             httpx.UnsupportedProtocol, httpx.InvalidURL)


def classify(exc: BaseException) -> str:
    """`failed` — точно не ушло; `unknown` — могло уйти."""
    if isinstance(exc, _NOT_SENT):
        return "failed"
    if isinstance(exc, httpx.HTTPStatusError):
        return "unknown" if exc.response.status_code >= 500 else "failed"
    if isinstance(exc, (httpx.TransportError, asyncio.CancelledError)):
        return "unknown"
    from app.channels.wappi import SendOutcomeUnknown
    if isinstance(exc, SendOutcomeUnknown):
        return "unknown"
    return "failed"            # канал не настроен, нет адаптера, ошибка до сети


def seen_token(message_id: int) -> str:
    """Отметка для кнопки «Отправить ещё раз»: какое именно `unknown` видел менеджер."""
    return f"{_BOOT}.{_attempts.get(message_id, 0)}"


def attempt_finished(message_id: int) -> None:
    """Попытка повтора завершилась (любым исходом) — прежние подтверждения устарели."""
    _attempts[message_id] = _attempts.get(message_id, 0) + 1


async def enabled() -> bool:
    from app.admin import router as ar
    return await ar._media_flag(FLAG)


async def send_kwargs(channel: str) -> dict:
    """Доп. аргументы `outbound.send_to_client` для текста менеджера.

    Флаг ON и WhatsApp: 2xx без id → `unknown` (как у `send_file`). Флаг OFF — пусто:
    вызов тот же, что был."""
    try:
        on = channel == "whatsapp" and await enabled()
    except Exception:  # noqa: BLE001 — флаг недоступен: прежнее поведение
        on = False
    return {"unknown_without_id": True} if on else {}


async def failure_status(exc: BaseException) -> str:
    """Статус сообщения после исключения отправки. Флаг OFF — всегда `failed`."""
    try:
        if not await enabled():
            return "failed"
    except Exception:  # noqa: BLE001 — флаг недоступен: прежнее поведение
        return "failed"
    return classify(exc)


async def retryable(status: str, *, confirmed: bool) -> bool:
    """Можно ли повторить сообщение с этим статусом."""
    if status == "failed":
        return True
    return status == "unknown" and confirmed and await enabled()


async def send_panel_once(panel, conv, text: str, key: str, prepare) -> str:
    """M2: только текст обычной панели при panel_send_once_enabled.

    Блокировка покрывает попытку и результат. Сохранённый pending без владельца
    означает аварию: возвращаем unknown, не повторяем внешний эффект.
    Старый флаг MSG-02 для этой ветки не нужен; прочие пути не меняются.
    """
    from app.channels import outbound
    from app.channels.wappi import SendOutcomeUnknown
    from app.core.own_outbound import mark_own

    async with panel.panel_send_lock(key):
        mid, created = await panel.add_message_once(
            conv.user_id, "manager", text, idempotency_key=key, status="pending")
        if not created:
            status = await panel.message_status(mid)
            if status in (None, "", "pending"):
                status = "unknown"
                await panel.mark_message_status(message_id=mid, status=status)
            return status
        attempted = False
        try:
            await prepare()
            attempted = True
            provider = await outbound.send_to_client(
                conv.channel, conv.bot_id, conv.chat_id or conv.user_id, text,
                **({"unknown_without_id": True} if conv.channel == "whatsapp" else {}))
            if conv.channel == "whatsapp" and not (provider or "").strip():
                raise SendOutcomeUnknown("Wappi did not confirm acceptance")
            mark_own(provider)
            await panel.mark_message_status(
                message_id=mid, status="sent", set_provider_msg_id=provider or None)
            return "sent"
        except asyncio.CancelledError:
            await asyncio.shield(panel.mark_message_status(message_id=mid, status="unknown"))
            raise
        except Exception as exc:
            # После начала вызова только известный отказ доказывает неотправку.
            status = classify(exc)
            known_refusal = isinstance(exc, _NOT_SENT) or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500)
            if attempted and not known_refusal:
                status = "unknown"
            await panel.mark_message_status(message_id=mid, status=status)
            return status
