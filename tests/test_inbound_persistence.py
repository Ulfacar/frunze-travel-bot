"""ГЕЙТ: входящее клиента → запись в панель (шаг 1 архитектурного ревью 04.12.2026).

Зачем. Ревью кода (Codex, проверено Opus) показало: сбой записи входящего глушится
предупреждением, бот при этом отвечает, а сообщения в панели нет — и никто не узнает.
Защита от дублей живёт в памяти процесса (2000 id) и пустеет при рестарте.
04.12 полчаса ушло на ложную тревогу: 40 событий Wappi после рестарта — и ноль в базе,
а это были групповые чаты, которые бот отсекает молча.

Этот шаг ничего не меняет для клиента. Он делает путь ВИДИМЫМ:
  - сбой записи входящего — ERROR и счётчик `inbound_log_failures`;
  - каждое событие вебхука Wappi учитывается по исходу (`wappi_events`);
  - в строке лога события виден `chat_type` (группа / личный) — без телефона и текста.
Известный пробел (повтор доставки после рестарта даёт дубль) записан как xfail(strict):
когда его закроют, тест покраснеет и потребует снять отметку.

Только синтетика: номера 99650049xxxx, наружу никто не ходит.
"""
from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

PROFILE = "persist-profile"
PHONE = "996500494001"


@pytest.fixture
def wired(monkeypatch):
    import app.core.orchestrator as orch
    import app.main as main
    from app.channels.wappi import WappiAdapter
    from app.config import BotConfig
    from app.core import observ
    from app.core.orchestrator import Orchestrator
    from app.integrations.panel import store as panel_store

    class FakeFunnel:
        async def handle(self, msg, state):
            return f"ответ:{msg.text}"

    monkeypatch.setattr(orch, "get_funnel", lambda name: FakeFunnel())
    monkeypatch.setattr(main.settings, "panel_backend", "memory")
    fresh = panel_store.MemoryConversationStore()
    monkeypatch.setattr(panel_store, "_memory_store", fresh)

    bot = BotConfig(id="getvisa", scenario="visa", wappi_profile_id=PROFILE)

    class Recording(WappiAdapter):
        def __init__(self, bot):
            super().__init__(bot=bot)
            self.sent: list[tuple[str, str]] = []

        async def send(self, chat_id, text, **kw):
            self.sent.append((chat_id, text))
            return f"provider-{len(self.sent)}"

    channel = Recording(bot)
    monkeypatch.setattr(main, "_wappi_orchestrators",
                        {PROFILE: Orchestrator(channel=channel, bot=bot)})
    main._seen_wappi_ids.clear()
    observ.reset()
    # `test_alembic_domain_migration` зовёт `fileConfig(alembic.ini)`, тот гасит все уже
    # созданные логгеры: в общем прогоне caplog пуст (см. test_bitrix_error_body.py).
    for name in ("orchestrator", main.__name__):
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    return main, fresh, channel


def _incoming(event_id="m-1", text="нужна виза", **over) -> dict:
    ev = {"id": event_id, "profile_id": PROFILE, "wh_type": "incoming_message",
          "type": "chat", "body": text, "from": f"{PHONE}@c.us",
          "chatId": f"{PHONE}@c.us", "is_me": False, "chat_type": "dialog"}
    ev.update(over)
    return ev


def _post(main, *events):
    return TestClient(main.app).post("/webhook/wappi", json={"messages": list(events)})


def _client_texts(store) -> list[str]:
    conv = asyncio.run(store.get(f"getvisa:{PHONE}"))
    return [m.text for m in (conv.messages if conv else []) if m.sender == "client"]


# --- путь, который обязан работать всегда -----------------------------------------

def test_client_text_is_stored_before_the_webhook_answers(wired):
    """200 вебхуку уходит ПОСЛЕ записи: рестарт после ответа Wappi сообщение не теряет."""
    main, store, channel = wired
    resp = _post(main, _incoming())
    assert resp.status_code == 200
    assert _client_texts(store) == ["нужна виза"]
    assert channel.sent, "бот ответил"


# --- сбой записи больше не тихий ---------------------------------------------------

def test_save_failure_is_counted_and_logged_as_error(wired, monkeypatch, caplog):
    """База споткнулась: клиенту бот всё равно отвечает (как раньше), но сбой виден."""
    from app.core import observ
    main, store, channel = wired

    async def broken(*a, **kw):
        # Как настоящий IntegrityError: параметры записи в тексте исключения.
        raise RuntimeError(f"db down [parameters: ('{PHONE}', 'нужна виза')]")

    monkeypatch.setattr(store, "add_message", broken)
    with caplog.at_level(logging.WARNING):
        resp = _post(main, _incoming())

    assert resp.status_code == 200
    assert channel.sent, "поведение для клиента не меняется: ответ ушёл"
    assert observ.snapshot()["inbound_log_failures"] == 1
    errors = [r for r in caplog.records
              if r.levelno == logging.ERROR and "panel log_in failed" in r.getMessage()]
    assert errors, "сбой записи входящего — ERROR, а не WARNING"
    assert "RuntimeError" in errors[0].getMessage(), "тип ошибки назван"
    # Запись целиком, как её отформатирует хендлер (с traceback, если бы он был), —
    # без телефона и текста. Сосед `panel log_out failed` (ответ бота) пока течёт так же:
    # это долг вне шага 1, записан в ai/STATE.md.
    full = logging.Formatter("%(message)s").format(errors[0])
    assert PHONE not in full and "нужна виза" not in full


# --- каждое событие учтено по исходу ------------------------------------------------

def test_every_webhook_event_is_counted_by_outcome(wired):
    from app.core import observ
    main, _, _ = wired
    _post(main,
          _incoming("m-1"),
          _incoming("m-1"),                                         # повтор доставки
          _incoming("g-1", chat_type="group", chatId="1203630@g.us"),
          _incoming("r-1", type="reaction"),
          {"id": "s-1", "profile_id": PROFILE, "wh_type": "delivery_status",
           "status": "delivered"},
          _incoming("x-1", profile_id="someone-else"))

    assert observ.snapshot()["wappi_events"] == {
        "handled": 1, "duplicate": 1, "group": 1, "reaction": 1,
        "service": 1, "unknown_profile": 1,
    }


def test_manager_echo_and_delivery_status_are_told_apart(wired, monkeypatch):
    """Эхо менеджера (с телефона и из Битрикса) — `echo`, статус доставки — `service`."""
    from app.core import observ
    main, _, _ = wired
    monkeypatch.setattr(main.settings, "capture_manager_echo", False)
    _post(main,
          _incoming("e-1", wh_type="outgoing_message_phone", is_me=True, to=f"{PHONE}@c.us"),
          _incoming("e-2", wh_type="outgoing_message_api", is_me=True, to=f"{PHONE}@c.us"),
          {"id": "s-1", "profile_id": PROFILE, "wh_type": "delivery_status",
           "status": "read"})
    events = observ.snapshot()["wappi_events"]
    assert events == {"echo": 2, "service": 1}


def test_managed_route_is_not_reported_as_handled(wired, monkeypatch):
    """Маршрут kg дедуплицирует сам — его исход отдельный, повтор не раздувает `handled`."""
    from app.core import kg_dialogue, observ
    main, _, _ = wired

    async def consumed(orchestrator, msg):
        return True

    monkeypatch.setattr(kg_dialogue, "declared", lambda adapter, chat: True)
    monkeypatch.setattr(kg_dialogue, "consume", consumed)
    _post(main, _incoming("k-1"), _incoming("k-1"))
    events = observ.snapshot()["wappi_events"]
    assert events == {"managed": 2}


def test_failed_event_is_counted_and_still_fails(wired, monkeypatch):
    """Исключение в обработке: исход `error`, ответ вебхука прежний (500), не `handled`."""
    from app.core import observ
    main, _, channel = wired

    async def boom(raw):
        raise RuntimeError("parse failed")

    monkeypatch.setattr(main._wappi_orchestrators[PROFILE].channel, "parse", boom)
    resp = TestClient(main.app, raise_server_exceptions=False).post(
        "/webhook/wappi", json={"messages": [_incoming()]})
    assert resp.status_code == 500
    assert observ.snapshot()["wappi_events"] == {"error": 1}


def test_event_log_line_names_chat_type_without_personal_data(wired, caplog):
    main, _, _ = wired
    with caplog.at_level(logging.INFO):
        _post(main, _incoming("g-1", chat_type="group", chatId="1203630@g.us"))
    lines = [r.getMessage() for r in caplog.records if "wappi event" in r.getMessage()]
    assert lines and "chat_type=group" in lines[0]
    assert PHONE not in lines[0] and "нужна виза" not in lines[0]


def test_counters_survive_reset_semantics():
    """reset() для тестов чистит и новые счётчики."""
    from app.core import observ
    observ.record_failure("inbound_log")
    observ.note_wappi_event("group")
    observ.reset()
    snap = observ.snapshot()
    assert snap["inbound_log_failures"] == 0 and snap["wappi_events"] == {}


# --- известный пробел: фиксируем, не чиним в этом шаге ------------------------------

@pytest.mark.xfail(strict=True, reason="дедуп в памяти процесса: после рестарта повтор "
                   "доставки пишется второй раз (ревью 04.12, пункт 1; лечится durable inbox)")
def test_redelivery_after_restart_is_not_stored_twice(wired):
    main, store, _ = wired
    _post(main, _incoming("m-1"))
    main._seen_wappi_ids.clear()          # рестарт процесса
    _post(main, _incoming("m-1"))
    assert _client_texts(store) == ["нужна виза"]


# --- ответ бота: сбой записи тоже не тихий (долг шага 1, закрыт 08.12.2026) ----------

def test_bot_reply_save_failure_is_counted_and_logged_without_personal_data(
        wired, monkeypatch, caplog):
    """Запись ответа бота в панель споткнулась: клиенту ответ уходит (как раньше),
    сбой — ERROR и счётчик `outbound_log_failures`, в логе нет телефона и текста."""
    from app.core import observ
    main, store, channel = wired
    real_add = store.add_message

    async def broken_for_bot(user_id, sender, text, **kw):
        if sender == "bot":
            raise RuntimeError(f"db down [parameters: ('{PHONE}', '{text}')]")
        return await real_add(user_id, sender, text, **kw)

    monkeypatch.setattr(store, "add_message", broken_for_bot)
    with caplog.at_level(logging.WARNING):
        resp = _post(main, _incoming())

    assert resp.status_code == 200
    assert channel.sent, "поведение для клиента не меняется: ответ ушёл"
    assert _client_texts(store) == ["нужна виза"], "входящее записано"
    snap = observ.snapshot()
    assert snap["outbound_log_failures"] == 1
    assert snap["inbound_log_failures"] == 0
    records = [r for r in caplog.records if "panel log_out failed" in r.getMessage()]
    assert records and records[0].levelno == logging.ERROR, "ERROR, а не WARNING"
    assert "RuntimeError" in records[0].getMessage(), "тип ошибки назван"
    full = logging.Formatter("%(message)s").format(records[0])
    assert PHONE not in full and "нужна виза" not in full and "ответ:" not in full
