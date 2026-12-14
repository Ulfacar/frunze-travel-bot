"""CRM продаж, шаг 1, на изолированном PostgreSQL (схема из миграций): те же сценарии + гонки."""
import asyncio
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.crm_sales import service as S
from app.domain.models import SalesRequestEvent
from tests import test_crm_sales_service as cases
from tests.test_entry_process_postgres import connection, database, db_url, template  # noqa: F401


@pytest.fixture
def pg_sm(template):  # noqa: F811
    config, original = template
    name = "frunze_e610_" + uuid.uuid4().hex[:24]
    database(config, name, template=original)
    engine = create_async_engine(db_url(config, name), poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())
        database(config, name, drop=True)


@pytest.mark.parametrize("scenario", cases.SCENARIOS, ids=lambda f: f.__name__)
def test_scenarios_pg(pg_sm, scenario):
    asyncio.run(scenario(pg_sm))


def test_concurrent_claim_one_winner_pg(pg_sm):
    async def go():
        await cases.staff(pg_sm, "medina")
        a = await cases.new(pg_sm)
        actors = [cases.ADEMI, cases.MEDINA] * 3
        results = await asyncio.gather(*[cases.ex(pg_sm, x, "claim", a["ft"], {"revision": 0})
                                         for x in actors], return_exceptions=True)
        wins = [r for r in results if isinstance(r, dict)]
        losses = [r for r in results if isinstance(r, S.Conflict)]
        assert len(wins) == 1 and len(losses) == 5, results
        async with pg_sm() as s:
            n = await s.scalar(select(func.count()).select_from(SalesRequestEvent)
                               .where(SalesRequestEvent.command == "claim"))
        assert n == 1
    asyncio.run(go())


def test_concurrent_create_unique_numbers_pg(pg_sm):
    async def go():
        results = await asyncio.gather(*[cases.new(pg_sm, phone=f"+99655520{i:04d}") for i in range(12)])
        nums = sorted(r["ft"] for r in results)
        assert nums == [f"FT-{i:04d}" for i in range(1, 13)]
    asyncio.run(go())


def test_concurrent_same_phone_one_active_pg(pg_sm):
    async def go():
        results = await asyncio.gather(*[cases.new(pg_sm, phone="+996555000888") for _ in range(5)],
                                       return_exceptions=True)
        ok = [r for r in results if isinstance(r, dict)]
        assert len(ok) == 1, results
        assert all(isinstance(r, S.Conflict) for r in results if not isinstance(r, dict))
    asyncio.run(go())


def test_concurrent_same_command_id_one_change_pg(pg_sm):
    async def go():
        a = await cases.new(pg_sm)
        c = await cases.ex(pg_sm, cases.ADEMI, "claim", a["ft"], {"revision": 0})
        payload = {"revision": c["revision"], "fields": {"name": "Одно изменение"}}
        results = await asyncio.gather(*[cases.ex(pg_sm, cases.ADEMI, "update_fields", a["ft"], payload,
                                                  command_id="dup-1") for _ in range(6)],
                                       return_exceptions=True)
        assert all(isinstance(r, dict) for r in results), results
        assert len({r["revision"] for r in results}) == 1
        async with pg_sm() as s:
            n = await s.scalar(select(func.count()).select_from(SalesRequestEvent)
                               .where(SalesRequestEvent.command_id == "dup-1"))
        assert n == 1
    asyncio.run(go())


def test_set_next_ft_never_lowers_under_concurrent_create_pg(pg_sm):
    """Ручной номер и выдача в гонке: счётчик не откатывается ниже выданного, номера не повторяются."""
    async def go():
        await cases.new(pg_sm, phone="+996555300000")

        async def manual(i):
            async with pg_sm() as s:
                try:
                    return await S.set_next_ft(s, cases.FOUNDER, 5, command_id=f"m{i}")
                except S.Invalid:
                    return "below"
        results = await asyncio.gather(*([manual(i) for i in range(3)] +
                                         [cases.new(pg_sm, phone=f"+99655530{i:04d}") for i in range(1, 9)]))
        fts = [r["ft"] for r in results if isinstance(r, dict)]
        assert len(fts) == len(set(fts)) == 8
        nxt = await cases.new(pg_sm, phone="+996555309999")
        issued = {int(x[3:]) for x in fts} | {1}
        assert int(nxt["ft"][3:]) > max(issued)
    asyncio.run(go())


def test_set_next_ft_journal_chain_under_concurrency_pg(pg_sm):
    """Журнал ручного номера при гонке: before каждого события = after предыдущего (ревью Codex)."""
    async def go():
        async def manual(i, v):
            async with pg_sm() as s:
                try:
                    return await S.set_next_ft(s, cases.FOUNDER, v, command_id=f"chain{i}")
                except S.Invalid:
                    return None
        await asyncio.gather(*[manual(i, v) for i, v in enumerate((50, 10, 40, 20, 30, 60))])
        async with pg_sm() as s:
            evs = (await s.scalars(select(SalesRequestEvent).where(SalesRequestEvent.command == "set_next_ft")
                                   .order_by(SalesRequestEvent.id))).all()
        assert evs
        prev = 1
        for e in evs:
            assert e.before["next"] == prev, [(x.before, x.after) for x in evs]
            assert e.after["next"] >= e.before["next"]
            prev = e.after["next"]
    asyncio.run(go())
