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
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    assert ver == ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    assert "WHERE" in defs["uq_inbox_event_dedup"]
    assert "ix_inbox_events_status_received" in defs


alerts = cases.alerts


def test_generic_plan_same_connection_pg(template):  # noqa: F811
    """ON CONFLICT по частичному индексу на ОДНОМ соединении и в generic plan (ревью Codex п.1)."""
    config, original = template
    name = "frunze_e610_" + uuid.uuid4().hex[:24]
    database(config, name, template=original)
    engine = create_async_engine(db_url(config, name), pool_size=1, max_overflow=0,
                                 connect_args={"server_settings": {"plan_cache_mode": "force_generic_plan"}})
    sm = async_sessionmaker(engine, expire_on_commit=False)
    try:
        import app.core.wappi_inbox as inbox
        original_sm = inbox._sm
        inbox._sm = lambda: sm
        async def run():
            try:
                pids = set()
                for i in range(8):           # одно соединение пула, один event loop
                    raw = cases._incoming(f"g{i % 3}")
                    ids = await inbox.intake([("b", raw), ("b", cases._incoming(None))])
                    assert isinstance(ids[1], int)
                    assert (ids[0] is inbox.DUPLICATE) == (i >= 3)
                    async with sm() as s:
                        pids.add(await s.scalar(text("SELECT pg_backend_pid()")))
                assert len(pids) == 1
            finally:
                await engine.dispose()
        try:
            asyncio.run(run())
        finally:
            inbox._sm = original_sm
    finally:
        database(config, name, drop=True)


def test_concurrent_duplicates_one_row_pg(pg_sm):
    async def race():
        return await asyncio.gather(*[wappi_inbox.intake([("b", cases._incoming("race"))]) for _ in range(6)])
    results = asyncio.run(race())
    ints = [r[0] for r in results if isinstance(r[0], int)]
    assert len(ints) == 1


def test_downgrade_refused_with_rows_then_empty_ok_pg(pg_sm, template):  # noqa: F811
    from types import SimpleNamespace
    from alembic import command
    from alembic.config import Config
    engine = pg_sm.kw["bind"]
    cfg = Config("alembic.ini")
    cfg.cmd_opts = SimpleNamespace(x=["dburl=" + engine.url.render_as_string(hide_password=False)])
    asyncio.run(wappi_inbox.intake([("b", cases._incoming("dg"))]))
    with pytest.raises(RuntimeError, match="preserve inbox watch history"):
        command.downgrade(cfg, "e6_sop_review_evidence_0043")

    async def cols():
        async with pg_sm() as s:
            return {r[0] for r in (await s.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_name='inbox_events'"))).all()}
    assert "conv_key" in asyncio.run(cols())          # отказ не повредил схему

    async def wipe():
        async with pg_sm() as s:
            await s.execute(text("DELETE FROM inbox_events"))
            await s.commit()
    asyncio.run(wipe())
    command.downgrade(cfg, "e6_sop_review_evidence_0043")
    assert "conv_key" not in asyncio.run(cols())
    command.upgrade(cfg, "head")
