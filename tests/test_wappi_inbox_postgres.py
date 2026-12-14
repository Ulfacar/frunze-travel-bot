"""Сторож входящих Wappi на изолированном PostgreSQL: схема из миграций (включая
inbox_watch_0044), настоящий ON CONFLICT по частичному уникальному индексу."""
import asyncio
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import wappi_inbox
from app.integrations.crm import db as crm_db
from tests import test_wappi_inbox as cases
from tests.test_entry_process_postgres import connection, database, db_url, template  # noqa: F401


@pytest.fixture
def pg_sm(template, monkeypatch):  # noqa: F811
    config, original = template
    name = "frunze_e610_" + uuid.uuid4().hex[:24]
    database(config, name, template=original)
    engine = create_async_engine(db_url(config, name), poolclass=NullPool)

    async def legacy():
        async with engine.begin() as conn:
            await conn.run_sync(crm_db.Base.metadata.create_all)
    asyncio.run(legacy())
    sm = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(wappi_inbox, "_sm", lambda: sm)
    try:
        yield sm
    finally:
        asyncio.run(engine.dispose())
        database(config, name, drop=True)


@pytest.mark.parametrize("scenario", cases.SCENARIOS, ids=lambda f: f.__name__)
def test_watch_scenarios_pg(pg_sm, alerts, scenario):
    scenario(pg_sm, alerts)


@pytest.mark.parametrize("sender,status,pid,answered", [
    ("bot", "sent", "p1", True), ("manager", "sent", "p1", True),
    ("bot", "pending", "", False), ("manager", "pending", "", False), ("bot", "sent", "", False),
])
def test_proof_predicate_pg(pg_sm, alerts, sender, status, pid, answered):
    cases.scenario_proof_predicate(pg_sm, alerts, sender, status, pid, answered)


def test_intake_dedup_pg(pg_sm):
    cases.scenario_intake_dedup(pg_sm)


def test_migrated_partial_unique_index_pg(pg_sm):
    async def check():
        async with pg_sm() as s:
            defs = (await s.execute(text(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename='inbox_events'"))).all()
            ver = await s.scalar(text("SELECT version_num FROM alembic_version"))
        return dict(defs), ver
    defs, ver = asyncio.run(check())
    assert ver == "inbox_watch_0044"
    assert "WHERE" in defs["uq_inbox_event_dedup"]
    assert "ix_inbox_events_status_received" in defs


alerts = cases.alerts
