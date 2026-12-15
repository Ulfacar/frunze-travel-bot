"""Сторож входящих Wappi, шаг 1 (ai/tasks/2026-12-14-wappi-inbox.md, Codex APPROVE rev4).

Сценарии `scenario_*` принимают async sessionmaker и гоняются и на SQLite (здесь), и на
изолированном PostgreSQL (tests/test_wappi_inbox_postgres.py).
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.main as main
from app.core import flags, ops_alert, wappi_inbox
from app.domain.models import DomainBase, InboxEvent
from app.integrations.crm import db as crm_db
from tests.test_manager_echo_capture import BOT_ID, PHONE, _incoming, _wire, _wrapped

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
KEY = f"{BOT_ID}:{PHONE}"


# --- инфраструктура -------------------------------------------------------------

@pytest.fixture
def sqlite_sm(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'inbox.db').as_posix()}",
                                 poolclass=NullPool)

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(crm_db.Base.metadata.create_all)
            await conn.run_sync(DomainBase.metadata.create_all)
    asyncio.run(create())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(wappi_inbox, "_sm", lambda: sm)
    yield sm
    asyncio.run(engine.dispose())


@pytest.fixture
def alerts(monkeypatch):
    sent: list[str] = []
    result = {"ok": True}

    async def fake_send(text, *, key="", now=None, state=None):
        sent.append(text)
        return result["ok"]
    monkeypatch.setattr(ops_alert, "send", fake_send)
    return sent, result


def _on():
    asyncio.run(flags.set_flag("wappi_inbox_enabled", True))


async def _rows(sm):
    async with sm() as s:
        return list((await s.scalars(select(InboxEvent).order_by(InboxEvent.id))).all())


async def _add_event(sm, *, ext="e1", status="received", age=timedelta(minutes=11), conv=KEY,
                     alerted=None):
    async with sm() as s:
        row = InboxEvent(provider="wappi", account_scope=BOT_ID, external_event_id=ext,
                         channel="whatsapp", conv_key=conv, status=status, error_class="",
                         received_at=NOW - age, alerted_at=alerted)
        s.add(row)
        await s.commit()
        return row.id


async def _add_reply(sm, *, sender, status, provider_id, at):
    async with sm() as s:
        conv = (await s.scalars(select(crm_db.Conversation)
                                .where(crm_db.Conversation.user_id == KEY))).first()
        if conv is None:
            conv = crm_db.Conversation(user_id=KEY, phone=PHONE, channel="whatsapp", bot_id=BOT_ID)
            s.add(conv)
            await s.flush()
        s.add(crm_db.ConvMessage(conversation_id=conv.id, sender=sender, text="ответ",
                                 status=status, provider_msg_id=provider_id, created_at=at))
        await s.commit()


# --- сценарии сторожа (SQLite + PG) ------------------------------------------------

def scenario_unanswered_alerts_once(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(_add_event(sm))
    first = asyncio.run(wappi_inbox.watch_once(NOW))
    second = asyncio.run(wappi_inbox.watch_once(NOW + timedelta(minutes=2)))
    assert first["alerted"] == 1 and len(sent) == 1
    assert "1 сообщ." in sent[0] and PHONE not in sent[0]       # без PII
    assert second["debt"] == 0 and len(sent) == 1


def scenario_fresh_event_not_alerted(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(_add_event(sm, age=timedelta(minutes=5)))
    assert asyncio.run(wappi_inbox.watch_once(NOW))["debt"] == 0 and sent == []


@pytest.mark.parametrize("sender,status,pid,answered", [
    ("bot", "sent", "p1", True), ("bot", "delivered", "p1", True), ("manager", "sent", "p1", True),
    ("bot", "pending", "", False), ("bot", "failed", "", False), ("bot", "sent", "", False),
    ("manager", "pending", "", False), ("manager", "failed", "p1", False), ("manager", "", "p1", False),
    ("client", "", "p1", False),
])
def test_proof_predicate(sqlite_sm, alerts, sender, status, pid, answered):
    scenario_proof_predicate(sqlite_sm, alerts, sender, status, pid, answered)


def scenario_proof_predicate(sm, alerts, sender, status, pid, answered):
    sent, _ = alerts
    _on()
    row_id = asyncio.run(_add_event(sm))
    asyncio.run(_add_reply(sm, sender=sender, status=status, provider_id=pid,
                           at=NOW - timedelta(minutes=10)))
    result = asyncio.run(wappi_inbox.watch_once(NOW))
    row = [r for r in asyncio.run(_rows(sm)) if r.id == row_id][0]
    if answered:
        assert row.status == "answered" and result["debt"] == 0 and sent == []
    else:
        assert row.status == "received" and len(sent) == 1


def scenario_reply_before_event_is_not_proof(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(_add_event(sm))
    asyncio.run(_add_reply(sm, sender="bot", status="sent", provider_id="p1",
                           at=NOW - timedelta(minutes=30)))
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert len(sent) == 1


def scenario_no_conversation_alerts(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(_add_event(sm, conv=f"{BOT_ID}:996000000000"))
    asyncio.run(_add_reply(sm, sender="bot", status="sent", provider_id="p1", at=NOW))
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert len(sent) == 1        # ответ в ЧУЖОЙ беседе не закрывает событие


def scenario_alerts_flag_off_keeps_debt(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(flags.set_flag("alerts_enabled", False))
    row_id = asyncio.run(_add_event(sm))
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert sent == []
    assert [r for r in asyncio.run(_rows(sm)) if r.id == row_id][0].alerted_at is None
    asyncio.run(flags.set_flag("alerts_enabled", True))
    asyncio.run(wappi_inbox.watch_once(NOW + timedelta(days=2)))     # после простоя — сводка
    assert len(sent) == 1


def scenario_send_failure_retries(sm, alerts):
    sent, result = alerts
    _on()
    asyncio.run(_add_event(sm))
    result["ok"] = False
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert asyncio.run(_rows(sm))[0].alerted_at is None
    result["ok"] = True
    asyncio.run(wappi_inbox.watch_once(NOW + timedelta(minutes=2)))
    assert asyncio.run(_rows(sm))[0].alerted_at is not None and len(sent) == 2


def scenario_no_expiry_by_age(sm, alerts):
    sent, _ = alerts
    _on()
    asyncio.run(_add_event(sm, age=timedelta(hours=30)))
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert len(sent) == 1 and "30.0 ч" in sent[0]


def scenario_purge(sm, alerts):
    _on()
    old = timedelta(days=31)
    asyncio.run(_add_event(sm, ext="answered", status="answered", age=old))
    asyncio.run(_add_event(sm, ext="alerted", age=old, alerted=NOW - old))
    asyncio.run(_add_event(sm, ext="debt", age=old))
    asyncio.run(flags.set_flag("alerts_enabled", False))   # долг не уведомлён и не удаляется
    asyncio.run(wappi_inbox.watch_once(NOW))
    assert [r.external_event_id for r in asyncio.run(_rows(sm))] == ["debt"]


def scenario_intake_dedup(sm):
    raw = _incoming("same-id")
    ids = asyncio.run(wappi_inbox.intake([(BOT_ID, raw), (BOT_ID, raw), ("other_bot", raw),
                                          (BOT_ID, _incoming(None)), (BOT_ID, _incoming(None))]))
    assert isinstance(ids[0], int) and ids[1] is wappi_inbox.DUPLICATE
    assert isinstance(ids[2], int)                    # тот же id у другого бота — не дубль
    assert isinstance(ids[3], int) and isinstance(ids[4], int)   # без id — без дедупа
    again = asyncio.run(wappi_inbox.intake([(BOT_ID, raw)]))
    assert again == [wappi_inbox.DUPLICATE]           # после «рестарта» — тоже дубль
    rows = asyncio.run(_rows(sm))
    assert len(rows) == 4 and {r.status for r in rows} == {"received"}
    assert rows[0].conv_key == KEY


SCENARIOS = [scenario_unanswered_alerts_once, scenario_fresh_event_not_alerted,
             scenario_reply_before_event_is_not_proof, scenario_no_conversation_alerts,
             scenario_alerts_flag_off_keeps_debt, scenario_send_failure_retries,
             scenario_no_expiry_by_age, scenario_purge]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__)
def test_watch_scenarios_sqlite(sqlite_sm, alerts, scenario):
    scenario(sqlite_sm, alerts)


def test_intake_dedup_sqlite(sqlite_sm):
    scenario_intake_dedup(sqlite_sm)


# --- сторож при OFF и устойчивость ----------------------------------------------------

def test_watch_off_does_not_touch_table(monkeypatch, alerts):
    def boom():
        raise AssertionError("OFF: таблицу трогать нельзя")
    monkeypatch.setattr(wappi_inbox, "_sm", boom)
    assert asyncio.run(wappi_inbox.watch_once(NOW)) == {"skipped": "off"}


def test_flag_read_failure_means_off(monkeypatch):
    async def broken(key, default):
        raise RuntimeError("db down")
    monkeypatch.setattr(flags, "get_flag", broken)
    assert asyncio.run(wappi_inbox.enabled()) is False


def test_finish_failure_is_swallowed(monkeypatch):
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(wappi_inbox, "_sm", boom)
    asyncio.run(wappi_inbox.finish(1, "dispatched"))   # не бросает


def test_conv_key_matches_orchestrator_key(monkeypatch):
    channel = _wire(monkeypatch)
    raw = _incoming("k1")
    orch = main._wappi_orchestrators[raw["profile_id"]]
    msg = asyncio.run(channel.parse(raw))
    assert wappi_inbox.conv_key(BOT_ID, raw) == orch._key(msg) == KEY


def test_event_id_normalization():
    assert wappi_inbox.event_id({"id": None}) == ""
    assert wappi_inbox.event_id({"id": "None"}) == ""
    assert wappi_inbox.event_id({}) == ""
    assert wappi_inbox.event_id({"id": 42}) == "42"


# --- вебхук ------------------------------------------------------------------------------

def _count_handles(monkeypatch):
    calls = []
    original = main.Orchestrator.handle

    async def counting(self, msg):
        calls.append(msg.text)
        return await original(self, msg)
    monkeypatch.setattr(main.Orchestrator, "handle", counting)
    return calls


def _post(payload):
    return TestClient(main.app).post("/webhook/wappi", json=payload)


def test_webhook_off_unchanged(sqlite_sm, monkeypatch):
    _wire(monkeypatch)
    calls = _count_handles(monkeypatch)
    assert _post(_wrapped(_incoming("m1", "a"))).json() == {"ok": True, "handled": 1}
    assert _post(_wrapped(_incoming("m1", "a"))).json() == {"ok": True, "handled": 0}  # _seen_before
    assert calls == ["a"] and asyncio.run(_rows(sqlite_sm)) == []


def test_webhook_on_rows_written_before_parse(sqlite_sm, monkeypatch):
    channel = _wire(monkeypatch)
    _on()
    seen_at_parse = []
    original_parse = type(channel).parse

    async def parse(self, raw):
        seen_at_parse.append(len(await _rows(sqlite_sm)))
        return await original_parse(self, raw)
    monkeypatch.setattr(type(channel), "parse", parse)
    r = _post(_wrapped(_incoming("b1", "x"), _incoming("b2", "y"), _incoming("b3", "z")))
    assert r.json() == {"ok": True, "handled": 3}
    assert seen_at_parse == [3, 3, 3]
    assert [x.status for x in asyncio.run(_rows(sqlite_sm))] == ["dispatched"] * 3


def test_webhook_on_intake_failure_503_no_parse(sqlite_sm, monkeypatch):
    channel = _wire(monkeypatch)
    _on()
    parsed = []

    async def failing(items):
        raise wappi_inbox.IntakeError("down")
    monkeypatch.setattr(wappi_inbox, "intake", failing)
    monkeypatch.setattr(type(channel), "parse", lambda self, raw: parsed.append(raw))
    r = _post(_wrapped(_incoming("f1")))
    assert r.status_code == 503 and parsed == []


def test_webhook_on_duplicate_after_restart(sqlite_sm, monkeypatch):
    _wire(monkeypatch)
    _on()
    calls = _count_handles(monkeypatch)
    _post(_wrapped(_incoming("d1", "a")))
    main._seen_wappi_ids.clear()                       # «рестарт»: память пуста
    assert _post(_wrapped(_incoming("d1", "a"))).json()["handled"] == 0
    assert calls == ["a"]


def test_webhook_on_without_id_processed_twice(sqlite_sm, monkeypatch):
    _wire(monkeypatch)
    _on()
    calls = _count_handles(monkeypatch)
    _post(_wrapped(_incoming(None, "a")))
    _post(_wrapped(_incoming(None, "a")))
    assert calls == ["a", "a"] and len(asyncio.run(_rows(sqlite_sm))) == 2


def test_webhook_on_managed_route_not_written(sqlite_sm, monkeypatch):
    from app.core import kg_dialogue
    _wire(monkeypatch)
    _on()
    monkeypatch.setattr(kg_dialogue, "declared", lambda adapter, chat_id: True)

    async def noop(self, msg):
        return None
    monkeypatch.setattr(main.Orchestrator, "handle", noop)
    _post(_wrapped(_incoming("g1")))
    assert asyncio.run(_rows(sqlite_sm)) == []


def test_webhook_on_error_mid_batch_then_replay(sqlite_sm, monkeypatch):
    _wire(monkeypatch)
    _on()
    calls = []

    async def failing_first(self, msg):
        calls.append(msg.text)
        if msg.text == "x":
            raise RuntimeError("boom")
    monkeypatch.setattr(main.Orchestrator, "handle", failing_first)
    batch = _wrapped(_incoming("e1", "x"), _incoming("e2", "y"), _incoming("e3", "z"))
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.post("/webhook/wappi", json=batch).status_code == 500   # как раньше
    rows = asyncio.run(_rows(sqlite_sm))
    assert [(r.status, r.error_class) for r in rows] == [
        ("error", "RuntimeError"), ("received", ""), ("received", "")]
    main._seen_wappi_ids.clear()
    assert client.post("/webhook/wappi", json=batch).json()["handled"] == 0
    assert calls == ["x"]          # повтора нет — все три уйдут в сигнал сторожа


def test_webhook_on_echo_and_status_not_written(sqlite_sm, monkeypatch):
    from tests.test_manager_echo_capture import _echo
    _wire(monkeypatch)
    _on()
    _post(_wrapped(_echo("echo-1"), {"wh_type": "delivery_status", "id": "s1"}))
    assert asyncio.run(_rows(sqlite_sm)) == []


# --- миграция ---------------------------------------------------------------------------

def test_migration_upgrade_downgrade_sqlite(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import create_engine, inspect
    from tests.test_alembic_domain_migration import _alembic_cfg
    monkeypatch.delenv("ALEMBIC_DATABASE_URL", raising=False)
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    cfg = _alembic_cfg(url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    cols = {c["name"] for c in inspect(engine).get_columns("inbox_events")}
    assert {"conv_key", "error_class", "dispatched_at", "alerted_at"} <= cols
    idx = {i["name"] for i in inspect(engine).get_indexes("inbox_events")}
    assert {"uq_inbox_event_dedup", "ix_inbox_events_status_received"} <= idx
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    with engine.connect() as conn:       # модели == схема на head, без исключений
        assert compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}),
                                DomainBase.metadata) == []
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO inbox_events (provider, account_scope, external_event_id, "
                          "channel, status, conv_key) VALUES ('wappi','b','1','whatsapp','received','b:1')"))
    with pytest.raises(RuntimeError, match="preserve inbox watch history"):
        command.downgrade(cfg, "e6_sop_review_evidence_0043")
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM inbox_events"))
    command.downgrade(cfg, "e6_sop_review_evidence_0043")
    cols = {c["name"] for c in inspect(create_engine(url)).get_columns("inbox_events")}
    assert "conv_key" not in cols
    command.upgrade(cfg, "head")
    engine.dispose()


# --- ревью диффа Codex 14.12: настоящие сбои, а не подмена функции ------------------------

def _real_now():
    return datetime.now(timezone.utc)


def test_webhook_commit_failure_rolls_back_whole_batch(sqlite_sm, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    channel = _wire(monkeypatch)
    _on()
    parsed = []
    original_parse = type(channel).parse

    async def parse(self, raw):
        parsed.append(raw["id"])
        return await original_parse(self, raw)
    monkeypatch.setattr(type(channel), "parse", parse)

    async def failing_commit(self):
        raise RuntimeError("commit lost")
    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    r = _post(_wrapped(_incoming("c1"), _incoming("c2")))
    monkeypatch.undo()
    assert r.status_code == 503 and parsed == []
    assert asyncio.run(_rows(sqlite_sm)) == []        # откат всей пачки


def test_webhook_commit_succeeded_ack_lost_then_signal(sqlite_sm, monkeypatch, alerts):
    from sqlalchemy.ext.asyncio import AsyncSession
    sent, _ = alerts
    _wire(monkeypatch)
    _on()
    calls = _count_handles(monkeypatch)
    original_commit = AsyncSession.commit
    state = {"armed": True}

    async def commit_then_lose_ack(self):
        await original_commit(self)
        if state["armed"]:
            state["armed"] = False
            raise ConnectionError("ack lost after COMMIT")
    monkeypatch.setattr(AsyncSession, "commit", commit_then_lose_ack)
    batch = _wrapped(_incoming("u1", "a"), _incoming("u2", "b"))
    assert _post(batch).status_code == 503
    rows = asyncio.run(_rows(sqlite_sm))
    assert [r.status for r in rows] == ["received", "received"] and calls == []
    main._seen_wappi_ids.clear()
    assert _post(batch).json()["handled"] == 0        # повтор отсечён дедупом
    asyncio.run(wappi_inbox.watch_once(_real_now() + timedelta(minutes=11)))
    assert len(sent) == 1 and "2 сообщ." in sent[0]   # и не потерян молча


def test_webhook_final_update_failure_keeps_received(sqlite_sm, monkeypatch):
    _wire(monkeypatch)
    _on()

    def broken_update(*a, **kw):
        raise RuntimeError("update failed")
    monkeypatch.setattr(wappi_inbox, "update", broken_update)
    assert _post(_wrapped(_incoming("w1", "a"))).json() == {"ok": True, "handled": 1}
    assert [r.status for r in asyncio.run(_rows(sqlite_sm))] == ["received"]


def test_webhook_error_mid_batch_all_three_signalled(sqlite_sm, monkeypatch, alerts):
    sent, _ = alerts
    _wire(monkeypatch)
    _on()

    async def failing_first(self, msg):
        if msg.text == "x":
            raise RuntimeError("boom")
    monkeypatch.setattr(main.Orchestrator, "handle", failing_first)
    client = TestClient(main.app, raise_server_exceptions=False)
    client.post("/webhook/wappi", json=_wrapped(_incoming("m1", "x"), _incoming("m2", "y"),
                                                _incoming("m3", "z")))
    asyncio.run(wappi_inbox.watch_once(_real_now() + timedelta(minutes=11)))
    assert len(sent) == 1 and "3 сообщ." in sent[0] and "error 1" in sent[0] and "received 2" in sent[0]


def test_same_second_reply_via_real_store_is_proof(sqlite_sm, alerts):
    """received_at и messages.created_at — часами БД одной точности (ревью Codex п.3)."""
    from app.integrations.panel.store import PostgresConversationStore
    sent, _ = alerts
    _on()
    asyncio.run(wappi_inbox.intake([(BOT_ID, _incoming("s1"))]))
    store = PostgresConversationStore(sqlite_sm)
    asyncio.run(store.add_message(KEY, "bot", "ответ", channel="whatsapp", bot_id=BOT_ID,
                                  status="sent", provider_msg_id="wappi-1"))
    asyncio.run(wappi_inbox.watch_once(_real_now() + timedelta(minutes=11)))
    assert sent == [] and asyncio.run(_rows(sqlite_sm))[0].status == "answered"


@pytest.mark.parametrize("version", ["e6_sop_review_evidence_0043", "inbox_watch_0044", "crm_sales_0045",
                                     "crm_sales_0046", "crm_sales_0047", "crm_sales_0048"])
def test_crm_accepts_schema_before_and_after_inbox_migration(tmp_path, monkeypatch, version):
    """Выкат кода без миграции 0044 (тумблер OFF) не останавливает CRM."""
    from app import crm_main
    from app.core import state as state_mod
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'crm.db').as_posix()}",
                                 poolclass=NullPool)

    async def prepare():
        async with engine.begin() as conn:
            await conn.run_sync(crm_db.Base.metadata.create_all)
            await conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(64) PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": version})
    asyncio.run(prepare())
    sm = async_sessionmaker(engine, expire_on_commit=False)

    class Redis:
        async def ping(self):
            return True
    monkeypatch.setattr(state_mod, "get_state_store", lambda: Redis())
    asyncio.run(crm_main._bot_data_ready(lambda: sm))
    asyncio.run(engine.dispose())


def test_crm_rejects_unknown_schema():
    from app import crm_main
    assert "e6_actual_anchor_events_0042" not in crm_main.COMPATIBLE_SCHEMAS
