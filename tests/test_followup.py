"""Тесты автодожима, watchdog-алертов и фонового планировщика."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.core import awaiting, followup, scheduler, watchdog
from app.core.branding import FOLLOWUP_PINGS, FOLLOWUP_PINGS_SECOND, followup_ping_for
from app.integrations.panel import store as ps
from app.integrations.panel.store import ConversationView


class _Cfg:
    followup_enabled = True
    followup_after_hours = 24
    noise_stale_days = 3
    followup_quiet_from = 22
    followup_quiet_to = 9
    alert_silence_minutes = 30
    alert_fail_threshold = 5
    alert_cooldown_minutes = 60
    alert_awaiting_minutes = 10

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


# ---------------- автодожим: отбор целей ----------------
def test_select_followup_targets():
    now = datetime(2026, 6, 24, 12, 0, tzinfo=timezone.utc)
    old = now - timedelta(hours=30)
    fresh = now - timedelta(hours=2)

    def conv(uid, **kw):
        base = dict(user_id=uid, channel="whatsapp", bot_id="getvisa", chat_id=uid + "@c.us",
                    funnel="visa", stage="qualification", last_sender="bot", last_message_at=old)
        base.update(kw)
        return ConversationView(**base)

    convs = [
        conv("t1"),                                   # ← цель
        conv("c2", last_sender="client"),             # ← цель: широкое «молчит», даже client-last
        conv("s3", stage="manager"),                  # терминальная стадия
        conv("o4", outcome="won"),                    # завершён
        conv("f5", last_message_at=fresh),            # ещё не намолчался
        conv("d6", followup_sent=True),               # уже пинговали
        conv("i7", intercepted=True),                 # ведёт менеджер
        conv("ch8", channel="telegram"),              # не whatsapp
        conv("n9", stage="greeting", last_sender="client",
             last_text="https://instagram.com/ad"),   # шум не пингуем
    ]
    targets = followup.select_followup_targets(convs, now, _Cfg())
    assert [c.user_id for c in targets] == ["t1", "c2"]


def test_quiet_hours_wrap_midnight():
    cfg = _Cfg(followup_quiet_from=22, followup_quiet_to=9)
    assert followup.is_quiet_hour(23, cfg) is True
    assert followup.is_quiet_hour(3, cfg) is True
    assert followup.is_quiet_hour(12, cfg) is False


def test_followup_ping_for_uses_first_text_by_default():
    assert followup_ping_for("tours") == FOLLOWUP_PINGS["tours"]


def test_followup_ping_for_uses_second_text_after_first_ping():
    for funnel in ("tours", "visa", "tickets"):
        assert followup_ping_for(funnel, count=1) == FOLLOWUP_PINGS_SECOND[funnel]


def test_followup_ping_count_overrides_post_consult():
    assert followup_ping_for("tours", post_consult=True, count=1) == FOLLOWUP_PINGS_SECOND["tours"]


# ---------------- автодожим: отправка + идемпотентность ----------------
def test_followup_run_sends_once(monkeypatch):
    ps._memory_store._conv.clear()
    from app.core import flags
    flags.reset()
    store = ps.get_conversation_store()
    asyncio.run(store.add_message("getvisa:99", "bot", "вопрос?", channel="whatsapp",
                                  bot_id="getvisa", chat_id="99@c.us"))
    asyncio.run(store.update_meta("getvisa:99", funnel="visa", stage="qualification"))
    conv = asyncio.run(store.get("getvisa:99"))
    conv.last_message_at = datetime.now(timezone.utc) - timedelta(hours=30)  # «намолчался»

    sent = []

    async def fake_send(channel, bot_id, chat_id, text):
        sent.append((chat_id, text))
        from app.domain.entry_channel_stops import SendResult
        return SendResult(True,"pmid")

    monkeypatch.setattr(followup.outbound, "send_automated_to_client", fake_send)
    monkeypatch.setattr(followup.settings, "followup_enabled", True)
    monkeypatch.setattr(followup.settings, "followup_after_hours", 24)
    monkeypatch.setattr(followup.settings, "followup_quiet_from", 0)  # отключить тихие часы
    monkeypatch.setattr(followup.settings, "followup_quiet_to", 0)

    asyncio.run(followup.run())
    assert sent and sent[0][0] == "99@c.us"
    conv2 = asyncio.run(store.get("getvisa:99"))
    assert conv2.followup_sent is True and conv2.stage == "follow_up"

    sent.clear()
    asyncio.run(followup.run())          # повторный прогон не шлёт второй раз
    assert sent == []


def test_followup_dojimaet_office_lead_and_increments_count(monkeypatch):
    """Прошедшего консультацию (stage=office), но замолчавшего — тоже дожимаем; счётчик растёт."""
    ps._memory_store._conv.clear()
    from app.core import flags
    flags.reset()
    store = ps.get_conversation_store()
    asyncio.run(store.add_message("getvisa:77", "bot", "ждём вас на консультации",
                                  channel="whatsapp", bot_id="getvisa", chat_id="77@c.us"))
    asyncio.run(store.update_meta("getvisa:77", funnel="visa", stage="office"))
    conv = asyncio.run(store.get("getvisa:77"))
    conv.last_message_at = datetime.now(timezone.utc) - timedelta(hours=30)

    sent = []

    async def fake_send(channel, bot_id, chat_id, text):
        sent.append((chat_id, text))
        from app.domain.entry_channel_stops import SendResult
        return SendResult(True,"pmid")

    monkeypatch.setattr(followup.outbound, "send_automated_to_client", fake_send)
    monkeypatch.setattr(followup.settings, "followup_enabled", True)
    monkeypatch.setattr(followup.settings, "followup_quiet_from", 0)
    monkeypatch.setattr(followup.settings, "followup_quiet_to", 0)

    asyncio.run(followup.run())
    assert sent and sent[0][0] == "77@c.us"          # office-лид тоже дожали
    assert "консультаци" in sent[0][1].lower()        # текст помнит о прошедшей консультации
    conv2 = asyncio.run(store.get("getvisa:77"))
    assert conv2.followup_count == 1


def test_send_followups_uses_second_text_for_second_ping(monkeypatch):
    ps._memory_store._conv.clear()
    store = ps.get_conversation_store()
    asyncio.run(store.add_message("frunze:66", "bot", "подбор", channel="whatsapp",
                                  bot_id="frunze", chat_id="66@c.us"))
    asyncio.run(store.update_meta("frunze:66", funnel="tours", stage="qualification",
                                  followup_sent=True, followup_count=1))
    conv = asyncio.run(store.get("frunze:66"))
    now = datetime.now(timezone.utc)
    conv.last_message_at = now - timedelta(hours=90)

    sent = []

    async def fake_send(channel, bot_id, chat_id, text):
        sent.append((chat_id, text))
        from app.domain.entry_channel_stops import SendResult
        return SendResult(True,"pmid")

    monkeypatch.setattr(followup.outbound, "send_automated_to_client", fake_send)

    count = asyncio.run(followup._send_followups(now, _Cfg()))

    assert count == 1
    assert sent == [("66@c.us", FOLLOWUP_PINGS_SECOND["tours"])]


def test_question_fatigue_instruction_is_in_common_and_all_funnels():
    from app.agent.prompts.common import LANGUAGE_AND_ESCALATION
    from app.agent.prompts.tickets import SYSTEM as TICKETS_SYSTEM
    from app.agent.prompts.tours import SYSTEM as TOURS_SYSTEM
    from app.agent.prompts.visa import SYSTEM as VISA_SYSTEM

    assert "УСТАЛОСТЬ ОТ ВОПРОСОВ" in LANGUAGE_AND_ESCALATION
    assert "УСТАЛОСТЬ ОТ ВОПРОСОВ" in TOURS_SYSTEM
    assert "УСТАЛОСТЬ ОТ ВОПРОСОВ" in VISA_SYSTEM
    assert "УСТАЛОСТЬ ОТ ВОПРОСОВ" in TICKETS_SYSTEM


def test_followup_run_manual_sends_regardless_of_auto_flag(monkeypatch):
    """Кнопка «Дожать молчунов»: шлёт, даже когда авто-флаг followup_enabled выключен."""
    ps._memory_store._conv.clear()
    from app.core import flags
    flags.reset()
    store = ps.get_conversation_store()
    asyncio.run(store.add_message("getvisa:88", "bot", "вопрос?", channel="whatsapp",
                                  bot_id="getvisa", chat_id="88@c.us"))
    asyncio.run(store.update_meta("getvisa:88", funnel="visa", stage="qualification"))
    conv = asyncio.run(store.get("getvisa:88"))
    conv.last_message_at = datetime.now(timezone.utc) - timedelta(hours=30)

    sent = []

    async def fake_send(channel, bot_id, chat_id, text):
        sent.append((chat_id, text))
        from app.domain.entry_channel_stops import SendResult
        return SendResult(True,"pmid")

    monkeypatch.setattr(followup.outbound, "send_automated_to_client", fake_send)
    monkeypatch.setattr(followup.settings, "followup_enabled", False)   # авто OFF
    monkeypatch.setattr(followup.settings, "followup_quiet_from", 0)    # тихие часы off
    monkeypatch.setattr(followup.settings, "followup_quiet_to", 0)

    result = asyncio.run(followup.run_manual())
    assert result == {"sent": 1, "quiet": False}
    assert sent and sent[0][0] == "88@c.us"


# ---------------- алерт «клиент ждёт менеджера»: отбор целей ----------------
def test_select_awaiting_targets():
    now = datetime(2026, 6, 24, 12, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=20)
    fresh = now - timedelta(minutes=3)

    def conv(uid, **kw):
        base = dict(user_id=uid, phone=uid, channel="whatsapp", bot_id="getvisa",
                    funnel="visa", stage="manager", last_sender="client",
                    last_message_at=old, outcome="manager")
        base.update(kw)
        return ConversationView(**base)

    convs = [
        conv("a1"),                                          # ← цель: хендофф, клиент ждёт 20 мин
        conv("i2", stage="qualification", intercepted=True),  # ← цель: менеджер перехватил
        conv("b3", last_sender="manager"),                   # менеджер ответил — не ждёт
        conv("b4", stage="qualification", intercepted=False),  # бот ещё ведёт сам
        conv("b5", last_message_at=fresh),                   # ждёт недолго
        conv("b6", outcome="won"),                           # завершён
    ]
    targets = awaiting.select_awaiting_targets(convs, now, _Cfg())
    assert sorted(c.user_id for c in targets) == ["a1", "i2"]


# ---------------- алерт «клиент ждёт»: отправка + cooldown ----------------
def test_awaiting_run_sends_then_cooldown(monkeypatch):
    ps._memory_store._conv.clear()
    from app.core import flags
    flags.reset()
    awaiting._alerted.clear()
    store = ps.get_conversation_store()
    asyncio.run(store.add_message("getvisa:55", "client", "алло", channel="whatsapp",
                                  bot_id="getvisa", chat_id="55@c.us", phone="996700055"))
    asyncio.run(store.update_meta("getvisa:55", funnel="visa", stage="manager"))
    conv = asyncio.run(store.get("getvisa:55"))
    conv.last_message_at = datetime.now(timezone.utc) - timedelta(minutes=20)  # ждёт давно

    sent = []

    async def fake_send(channel, bot_id, chat_id, text):
        sent.append((chat_id, text))
        return "pmid"

    monkeypatch.setattr(awaiting.outbound, "send_to_client", fake_send)
    monkeypatch.setattr(awaiting.settings, "alert_whatsapp_to", "996700@c.us")
    monkeypatch.setattr(awaiting.settings, "alert_bot_id", "getvisa")
    monkeypatch.setattr(awaiting.settings, "alert_awaiting_minutes", 10)
    monkeypatch.setattr(awaiting.settings, "alert_cooldown_minutes", 60)

    asyncio.run(awaiting.run())
    assert sent and sent[0][0] == "996700@c.us"

    sent.clear()
    asyncio.run(awaiting.run())          # cooldown по диалогу → второй раз не шлём
    assert sent == []


# ---------------- watchdog: решение об алертах ----------------
def test_watchdog_decide_silence_and_failures():
    cfg = _Cfg()
    state = {"alert_silence_ts": 0.0, "alert_fail_ts": 0.0, "fail_baseline": 0.0}
    now = 1_000_000.0

    a1 = watchdog.decide(now, 40 * 60, {"llm_failures": 0, "send_failures": 0}, state, cfg)
    assert a1 == []                                         # тишина не вызывает алерт
    a2 = watchdog.decide(now + 10, 41 * 60, {"llm_failures": 0, "send_failures": 0}, state, cfg)
    assert not any(k == "silence" for k, _ in a2)             # тишина остаётся без алерта

    st2 = {"alert_silence_ts": 0.0, "alert_fail_ts": 0.0, "fail_baseline": 0.0}
    a3 = watchdog.decide(now, None, {"llm_failures": 4, "send_failures": 3}, st2, cfg)
    assert any(k == "failures" for k, _ in a3)                # дельта 7 ≥ порог 5


# ---------------- планировщик: прогон джоб + изоляция сбоев ----------------
def test_scheduler_runs_and_isolates_failures():
    scheduler._reset_for_tests()
    calls = []

    async def good():
        calls.append("g")

    async def bad():
        raise RuntimeError("boom")

    scheduler.register("good", good)
    scheduler.register("bad", bad)
    scheduler.register("good", good)        # дубль по имени игнорируется
    asyncio.run(scheduler.run_once())       # упавшая bad не валит прогон
    assert calls == ["g"]
    scheduler._reset_for_tests()
