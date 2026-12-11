"""Only synthetic SQLite data; no Telegram, production DB or heavy test suite."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import calendar_brief, flags, ops_alert, usage_report
from app.domain.models import (
    CalendarTask, CalendarTaskEvent, Contact, DomainBase, Product, ServiceCase,
    ServicePayment, WorkflowVersion,
)
from app.integrations.crm.db import AppFlag, AuditLog, Base, Conversation, ConvMessage

NOW = datetime(2026, 12, 14, 3, tzinfo=timezone.utc)  # Monday 09:00 Bishkek
START = NOW - timedelta(days=7)
OLD = START - timedelta(days=7)
UID = "getvisa:996700770001"


def _run(scenario):
    async def main():
        engine = create_async_engine("sqlite+aiosqlite://",
                                     connect_args={"check_same_thread": False}, poolclass=StaticPool)
        async with engine.begin() as conn:
            # Only report tables and their immediate fixture dependencies; no full domain schema.
            await conn.run_sync(lambda c: DomainBase.metadata.create_all(c, tables=[
                Contact.__table__, Product.__table__, WorkflowVersion.__table__,
                ServiceCase.__table__, ServicePayment.__table__, CalendarTask.__table__,
                CalendarTaskEvent.__table__,
            ]))
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[
                Conversation.__table__, ConvMessage.__table__, AuditLog.__table__, AppFlag.__table__,
            ]))
        sm = async_sessionmaker(engine, expire_on_commit=False)
        try:
            await scenario(sm)
        finally:
            await engine.dispose()
    asyncio.run(main())


async def _seed(sm):
    async with sm() as s:
        conv = Conversation(user_id=UID, phone="996700770001", assigned_to="new_owner")
        contact = Contact()
        product = Product(code="usage_fixture", name="Synthetic", direction="visa")
        s.add_all([conv, contact, product])
        await s.flush()
        # Messages exactly at each boundary, failures, external echoes and an unaudited panel key.
        rows = [
            (START, "legacy", "sent", "", "manager"),
            (START + timedelta(seconds=2), "legacy", "sent", "", "manager"),  # echo
            (START, "keyed", "delivered", "panel-send:one", "manager"),
            (START, "orphan", "sent", "crm-send:two", "manager"),
            (START, "📎 test.pdf", "sent", "file:three", "manager"),
            (START, "failed", "failed", "panel-send:failed", "manager"),
            (START, "unknown", "unknown", "panel-send:unknown", "manager"),
            (START, "pending", "pending", "panel-send:pending", "manager"),
            (START, "external echo", "sent", "", "manager"),
            (START, "sync", "", "wappi:history", "manager"),
            (START, "client", "sent", "", "client"),
            (START, "bot", "sent", "", "bot"),
            (OLD, "previous", "sent", "panel-send:old", "manager"),
            (START - timedelta(microseconds=1), "previous two", "sent", "panel-send:old2", "manager"),
            (OLD - timedelta(microseconds=1), "too old", "sent", "panel-send:older", "manager"),
            (NOW, "future", "sent", "panel-send:future", "manager"),
        ]
        for at, text, status, key, sender in rows:
            s.add(ConvMessage(conversation_id=conv.id, sender=sender, text=text, status=status,
                              idempotency_key=key, created_at=at))
        for at, action, actor, detail in [
            (START, "send", "alice", "legacy"), (START, "send", "alice", "legacy"),
            (START, "send", "bob", "keyed"),
            (START, "send_file", "alice", "test.pdf 123B sent"),
            (START, "send", "alice", "failed"),
            (OLD, "send", "bob", "previous"),
            (START, "outcome", "alice", "won"), (OLD, "outcome", "bob", "lost"),
            (START, "outcome", "bot", "won"),
            (START, "outcome", "system:infer", "won"),
            (START, "outcome", "", "won"),
            (NOW, "outcome", "alice", "won"),
        ]:
            s.add(AuditLog(user_id=UID, manager=actor, action=action, detail=detail, created_at=at))
        task = CalendarTask(contact_id=contact.id, manager_id="different_owner", direction="visa",
                            user_id=UID, kind="call", status="completed", scheduled_date=NOW.date())
        s.add(task)
        await s.flush()
        for at, actor, event in [
            (START, "alice", "completed"), (NOW - timedelta(seconds=1), "alice", "completed"),
            (OLD, "bob", "completed"),
            (START, "system:autoclose_manager_replied", "completed"),
            (START, "system", "completed"), (START, "system_other", "completed"),
            (START, "bot", "completed"), (START, "", "completed"),
            (START, "alice", "rescheduled"), (NOW, "alice", "completed"),
            (OLD - timedelta(seconds=1), "alice", "completed"),
        ]:
            s.add(CalendarTaskEvent(task_id=task.id, actor=actor, event=event, created_at=at))
        for status, offset in [("planned", -1), ("rescheduled", -2), ("completed", -1),
                               ("cancelled", -1), ("planned", 0), ("planned", 1)]:
            s.add(CalendarTask(contact_id=contact.id, manager_id="alice", direction="visa",
                               user_id=UID, kind="call", status=status,
                               scheduled_date=NOW.date() + timedelta(days=offset)))
        # Core fixture inserts avoid domain workflow operations unrelated to this read-only report.
        for i, at in enumerate((START, NOW - timedelta(seconds=1), OLD, NOW, OLD - timedelta(seconds=1)), 1):
            await s.execute(ServiceCase.__table__.insert().values(
                id=i, contact_id=contact.id, product_id=product.id, workflow_version_id=1,
                owner_login="alice", stage="new", created_at=at))
            await s.execute(ServicePayment.__table__.insert().values(
                case_id=i, kind="payment", amount=1, currency="USD", recorded_by="alice",
                idempotency_key=f"usage-payment-{i}", recorded_at=at))
        await s.commit()


def test_collect_metrics_boundaries_and_actual_actors():
    async def scenario(sm):
        await _seed(sm)
        data = await usage_report.collect(sm, NOW)
        assert data["current"] == {"panel_messages": 4, "manager_messages": 10,
                                   "human_completions": 2, "service_cases": 2,
                                   "service_payments": 2, "outcomes": 1}
        assert data["previous"] == {"panel_messages": 2, "manager_messages": 2,
                                    "human_completions": 1, "service_cases": 1,
                                    "service_payments": 1, "outcomes": 1}
        assert data["overdue_tasks"] == 2
        actors = {r["actor"]: r for r in data["managers"]}
        assert actors["alice"]["current"] == {"panel_messages": 2, "human_completions": 2}
        assert actors["bob"]["current"]["panel_messages"] == 1
        assert actors["bob"]["previous"] == {"panel_messages": 1, "human_completions": 1}
        assert actors["неизвестно"]["current"]["panel_messages"] == 1
        assert "different_owner" not in actors and "new_owner" not in actors
        text = usage_report.render(data)
        for line in ("Сообщений из панели: 4 (2)", "Всех сообщений менеджеров: 10 (2)",
                     "Задач завершено людьми: 2 (1)", "Услуг создано: 2 (1)",
                     "Записей платежей: 2 (1)", "Исходов отмечено людьми: 1 (1)",
                     "задач сейчас: 2", "из 10 сообщений из панели — 4",
                     "alice: 2 (0) / 2 (0)"):
            assert line in text
    _run(scenario)


def test_top_eight_and_bishkek_overdue_date():
    async def scenario(sm):
        await _seed(sm)
        async with sm() as s:
            for i in range(10):
                for _ in range(i + 1):
                    s.add(CalendarTaskEvent(task_id=1, actor=f"mgr{i}", event="completed", created_at=START))
            await s.commit()
        data = await usage_report.collect(sm, NOW)
        assert [r["actor"] for r in data["managers"]][:5] == ["mgr9", "mgr8", "mgr7", "mgr6", "mgr5"]
        assert len(data["managers"]) == 8
        # 13 Dec 20 UTC is already 14 Dec in Bishkek: yesterday's task is overdue.
        assert (await usage_report.collect(sm, NOW - timedelta(hours=7)))["overdue_tasks"] == 2
        assert (await usage_report.collect(sm, NOW.replace(tzinfo=None)))["current"] == data["current"]
    _run(scenario)


def test_panel_key_beats_a_closer_external_echo_for_attribution():
    async def scenario(sm):
        async with sm() as s:
            conv = Conversation(user_id=UID, phone="996700770001")
            s.add(conv)
            await s.flush()
            for seconds, key in [(0, "panel-send:one"), (2, "")]:
                s.add(ConvMessage(conversation_id=conv.id, sender="manager", text="hello",
                                  status="sent", idempotency_key=key,
                                  created_at=START + timedelta(seconds=seconds)))
            s.add(AuditLog(user_id=UID, action="send", manager="alice", detail="hello",
                           created_at=START + timedelta(seconds=3)))
            await s.commit()
        data = await usage_report.collect(sm, NOW)
        assert data["current"]["panel_messages"] == 1
        assert data["current"]["manager_messages"] == 2
        assert data["managers"][0]["actor"] == "alice"
    _run(scenario)


def test_default_off():
    from app.config import Settings
    assert Settings.model_fields["usage_report_enabled"].default is False


@pytest.mark.parametrize("status", ["failed", "unknown", "pending"])
def test_failed_panel_attempt_does_not_confirm_same_text_external_message(status):
    async def scenario(sm):
        async with sm() as s:
            conv = Conversation(user_id=UID, phone="996700770001")
            s.add(conv)
            await s.flush()
            s.add(ConvMessage(conversation_id=conv.id, sender="manager", text="hello",
                              status=status, idempotency_key="panel-send:attempt", created_at=START))
            s.add(ConvMessage(conversation_id=conv.id, sender="manager", text="hello",
                              status="sent", created_at=START + timedelta(seconds=2)))
            s.add(AuditLog(user_id=UID, action="send", manager="alice", detail="hello",
                           created_at=START + timedelta(seconds=3)))
            await s.commit()
        assert (await usage_report.collect(sm, NOW))["current"]["panel_messages"] == 0
    _run(scenario)


@pytest.fixture
def delivery(monkeypatch):
    monkeypatch.setattr(usage_report.settings, "usage_report_enabled", False)
    monkeypatch.setattr(usage_report.settings, "ops_alert_chat_ids", ["owner", "customer", "manager"])
    monkeypatch.setattr(calendar_brief, "_token", lambda: "test-token")
    push = AsyncMock(return_value=True)
    monkeypatch.setattr(ops_alert, "_push", push)
    return push


async def _runtime(sm, monkeypatch, enabled=True):
    # Use the existing persistent flag store against the SAME isolated SQLite database.
    store = flags._PgFlags()
    monkeypatch.setattr(store, "_sm", lambda: sm)
    monkeypatch.setattr(flags, "_store", lambda: store)
    await flags.set_flag("usage_report_enabled", enabled)


def test_owner_only_and_idempotency_survives_new_flag_store(monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        await usage_report.run(NOW, sessionmaker=sm)
        delivery.assert_awaited_once()
        assert delivery.await_args.args[:2] == ("test-token", "owner")
        assert await flags.get_flag("usage_report_sent_2026W51", False)
        await _runtime(sm, monkeypatch)  # fresh store instance, persisted sent marker
        await usage_report.run(NOW + timedelta(hours=2), sessionmaker=sm)
        assert delivery.await_count == 1
        await usage_report.run(NOW + timedelta(days=7), sessionmaker=sm)
        assert delivery.await_count == 2
    _run(scenario)


@pytest.mark.parametrize("moment", [NOW - timedelta(seconds=1), NOW + timedelta(hours=3),
                                     NOW + timedelta(days=1), NOW - timedelta(days=1)])
def test_outside_window_never_collects_or_sends(moment, monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        collect = AsyncMock(side_effect=AssertionError("must not collect"))
        monkeypatch.setattr(usage_report, "collect", collect)
        await usage_report.run(moment, sessionmaker=sm)
        collect.assert_not_awaited()
        delivery.assert_not_awaited()
    _run(scenario)


def test_flag_off_even_if_config_on(monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch, enabled=False)
        monkeypatch.setattr(usage_report.settings, "usage_report_enabled", True)
        await usage_report.run(NOW, sessionmaker=sm)
        delivery.assert_not_awaited()
    _run(scenario)


@pytest.mark.parametrize("recipients,token", [([], "token"), ([" ", "customer"], "token"),
                                            (["owner"], "")])
def test_missing_owner_or_token_does_not_consume_week(recipients, token, monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        monkeypatch.setattr(usage_report.settings, "ops_alert_chat_ids", recipients)
        monkeypatch.setattr(calendar_brief, "_token", lambda: token)
        await usage_report.run(NOW, sessionmaker=sm)
        delivery.assert_not_awaited()
        assert not await flags.get_flag("usage_report_sent_2026W51", False)
    _run(scenario)


def test_failed_send_retries_and_errors_do_not_escape(monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        delivery.side_effect = [RuntimeError("offline"), False, True]
        for _ in range(2):
            await usage_report.run(NOW, sessionmaker=sm)
            assert not await flags.get_flag("usage_report_sent_2026W51", False)
        await usage_report.run(NOW, sessionmaker=sm)
        assert await flags.get_flag("usage_report_sent_2026W51", False)
        monkeypatch.setattr(flags, "get_flag", AsyncMock(side_effect=RuntimeError("DB down")))
        await usage_report.run(NOW, sessionmaker=sm)
    _run(scenario)


def test_iso_week_uses_iso_year(monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        await usage_report.run(datetime(2025, 12, 29, 3, tzinfo=timezone.utc), sessionmaker=sm)
        assert await flags.get_flag("usage_report_sent_2026W01", False)
    _run(scenario)


def test_last_second_in_local_window_and_collect_failure(monkeypatch, delivery):
    async def scenario(sm):
        await _runtime(sm, monkeypatch)
        original = usage_report.collect
        monkeypatch.setattr(usage_report, "collect", AsyncMock(side_effect=RuntimeError("DB read failed")))
        await usage_report.run(NOW, sessionmaker=sm)
        delivery.assert_not_awaited()
        monkeypatch.setattr(usage_report, "collect", original)
        moment = (NOW + timedelta(hours=3) - timedelta(seconds=1)).astimezone(usage_report.BISHKEK)
        await usage_report.run(moment, sessionmaker=sm)
        delivery.assert_awaited_once()
        assert "За неделю сообщений менеджеров нет." in delivery.await_args.args[2]
    _run(scenario)
