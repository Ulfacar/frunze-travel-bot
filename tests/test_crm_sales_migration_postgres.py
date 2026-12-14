"""crm_sales_0045 на PostgreSQL: downgrade не теряет запись, сделанную параллельно (ревью Codex P2)."""
import asyncio
import threading
import time
import uuid
from types import SimpleNamespace

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.test_entry_process_postgres import connection, database, db_url, template  # noqa: F401

PREVIOUS = 'inbox_watch_0044'


def _cfg(config, name):
    cfg = Config('alembic.ini')
    cfg.cmd_opts = SimpleNamespace(x=['dburl=' + db_url(config, name).render_as_string(hide_password=False)])
    return cfg


def _dsn(config, name):
    return (f"postgresql://{config['user']}:{config['password']}@{config['host']}:{config['port']}/{name}")


def test_downgrade_waits_for_concurrent_write_and_refuses_pg(template):  # noqa: F811
    config, original = template
    name = 'frunze_e610_' + uuid.uuid4().hex[:24]
    database(config, name, template=original)
    try:
        loop = asyncio.new_event_loop()
        writer = loop.run_until_complete(asyncpg.connect(_dsn(config, name)))
        tx = writer.transaction()
        loop.run_until_complete(tx.start())
        loop.run_until_complete(writer.execute("INSERT INTO sales_staff (login, role) VALUES ('ademi', 'manager')"))

        outcome = {}

        def downgrade():
            try:
                command.downgrade(_cfg(config, name), PREVIOUS)
                outcome['result'] = 'downgraded'
            except Exception as exc:  # noqa: BLE001
                outcome['result'] = exc

        worker = threading.Thread(target=downgrade, daemon=True)
        worker.start()
        time.sleep(3)
        assert worker.is_alive(), 'downgrade должен ждать незакоммиченную запись'
        loop.run_until_complete(tx.commit())
        worker.join(60)
        assert not worker.is_alive()
        assert isinstance(outcome.get('result'), RuntimeError), outcome
        assert 'preserve crm sales data' in str(outcome['result'])
        rows = loop.run_until_complete(writer.fetchval('SELECT count(*) FROM sales_staff'))
        assert rows == 1                                    # запись не потеряна
        ver = loop.run_until_complete(writer.fetchval('SELECT version_num FROM alembic_version'))
        assert ver == ScriptDirectory.from_config(_cfg(config, name)).get_current_head()  # откат целиком
        loop.run_until_complete(writer.close())
        loop.close()
    finally:
        database(config, name, drop=True)


def test_empty_downgrade_and_upgrade_pg(template):  # noqa: F811
    config, original = template
    name = 'frunze_e610_' + uuid.uuid4().hex[:24]
    database(config, name, template=original)
    try:
        cfg = _cfg(config, name)
        command.downgrade(cfg, PREVIOUS)

        async def tables():
            conn = await asyncpg.connect(_dsn(config, name))
            try:
                return {r[0] for r in await conn.fetch(
                    "SELECT tablename FROM pg_tables WHERE tablename LIKE 'sales_%'")}
            finally:
                await conn.close()
        assert asyncio.run(tables()) == set()
        command.upgrade(cfg, 'head')
        assert asyncio.run(tables()) == {'sales_requests', 'sales_staff', 'sales_request_events', 'sales_sequences'}
    finally:
        database(config, name, drop=True)
