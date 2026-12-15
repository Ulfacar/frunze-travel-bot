"""Миграция crm_sales_0045: только новые таблицы sales_*, requests не меняется; downgrade бережёт данные."""
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from app.domain.models import DomainBase
from tests.test_knowledge_migration import config  # noqa: F401

PREVIOUS = 'inbox_watch_0044'
CURRENT = 'crm_sales_0045'
TABLES = {'sales_requests', 'sales_staff', 'sales_request_events', 'sales_sequences'}


def _old_schema(conn):
    return dict(conn.execute(text(
        "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
        "AND name NOT LIKE '%sales_%'")).all())


def test_up_down_up_keeps_old_schema_and_matches_metadata(config):  # noqa: F811
    command.upgrade(config, PREVIOUS)
    engine = create_engine(config.get_main_option('sqlalchemy.url'))
    try:
        with engine.connect() as conn:
            before = _old_schema(conn)
        command.upgrade(config, CURRENT)
        with engine.connect() as conn:
            assert TABLES <= set(inspect(conn).get_table_names())
            assert _old_schema(conn) == before          # requests и прочие таблицы не тронуты
        command.upgrade(config, 'head')                 # модель = голова цепочки (0046 добавляет touches)
        with engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn, opts={'compare_type': True}),
                                    DomainBase.metadata) == []
        command.downgrade(config, PREVIOUS)
        with engine.connect() as conn:
            assert not TABLES & set(inspect(conn).get_table_names())
            assert _old_schema(conn) == before
        command.upgrade(config, CURRENT)
    finally:
        engine.dispose()


@pytest.mark.parametrize('seed', [
    "INSERT INTO sales_staff (login, role) VALUES ('ademi', 'manager')",
    "INSERT INTO contacts (id) VALUES (1); INSERT INTO requests (id, request_id, contact_id, direction, status) "
    "VALUES (1, 'r1', 1, 'sales_tour', 'new'); INSERT INTO sales_requests (request_id, ft_number, product, "
    "sales_stage, funnel_version, fields, checks) VALUES (1, 'FT-0001', 'tour', 'new', 1, '{}', '{}')",
])
def test_downgrade_refused_with_sales_data(config, seed):  # noqa: F811
    command.upgrade(config, CURRENT)
    engine = create_engine(config.get_main_option('sqlalchemy.url'))
    try:
        with engine.begin() as conn:
            for stmt in seed.split('; '):
                conn.execute(text(stmt))
        with pytest.raises(RuntimeError, match='preserve crm sales data'):
            command.downgrade(config, PREVIOUS)
        with engine.connect() as conn:
            assert TABLES <= set(inspect(conn).get_table_names())
    finally:
        engine.dispose()


def test_offline_downgrade_refused(config, capsys):  # noqa: F811
    with pytest.raises(RuntimeError, match='offline'):
        command.downgrade(config, f'{CURRENT}:{PREVIOUS}', sql=True)


def test_0047_note_up_down_and_refuse_with_data(config):  # noqa: F811
    """crm_sales_0047: колонка note добавляется и снимается; с записанной заметкой откат отказывает."""
    command.upgrade(config, 'crm_sales_0047')
    engine = create_engine(config.get_main_option('sqlalchemy.url'))
    try:
        cols = lambda conn: {c['name'] for c in inspect(conn).get_columns('sales_request_events')}  # noqa: E731
        with engine.connect() as conn:
            assert 'note' in cols(conn)
        command.downgrade(config, 'crm_sales_0046')
        with engine.connect() as conn:
            assert 'note' not in cols(conn)
        command.upgrade(config, 'crm_sales_0047')
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO sales_request_events (actor, command, command_id, payload_hash, note) "
                              "VALUES ('ademi', 'add_note', 'n1', 'h', 'текст')"))
        with pytest.raises(RuntimeError, match='preserve crm sales data'):
            command.downgrade(config, 'crm_sales_0046')
        with engine.connect() as conn:
            assert 'note' in cols(conn)
    finally:
        engine.dispose()


def test_0046_touches_up_down_and_refuse_with_data(config):  # noqa: F811
    """crm_sales_0046: колонка touches добавляется и снимается; с записанными касаниями откат отказывает."""
    command.upgrade(config, 'crm_sales_0046')
    engine = create_engine(config.get_main_option('sqlalchemy.url'))
    try:
        cols = lambda conn: {c['name'] for c in inspect(conn).get_columns('sales_requests')}  # noqa: E731
        with engine.connect() as conn:
            assert 'touches' in cols(conn)
        command.downgrade(config, CURRENT)
        with engine.connect() as conn:
            assert 'touches' not in cols(conn)
        command.upgrade(config, 'crm_sales_0046')
        with engine.begin() as conn:
            for stmt in ("INSERT INTO contacts (id) VALUES (1)",
                         "INSERT INTO requests (id, request_id, contact_id, direction, status) "
                         "VALUES (1, 'r1', 1, 'sales_tour', 'new')",
                         "INSERT INTO sales_requests (request_id, ft_number, product, sales_stage, funnel_version, "
                         "fields, checks, touches) VALUES (1, 'FT-0001', 'tour', 'new', 1, '{}', '{}', '[]')"):
                conn.execute(text(stmt))
        with pytest.raises(RuntimeError, match='preserve crm sales data'):
            command.downgrade(config, CURRENT)
        with engine.connect() as conn:
            assert 'touches' in cols(conn)
    finally:
        engine.dispose()


def test_0048_deleted_up_down_and_refuse_with_data(config):  # noqa: F811
    """crm_sales_0048: колонки deleted_at/deleted_by добавляются и снимаются; с удалённой заявкой откат отказывает."""
    command.upgrade(config, 'crm_sales_0048')
    engine = create_engine(config.get_main_option('sqlalchemy.url'))
    try:
        cols = lambda conn: {c['name'] for c in inspect(conn).get_columns('sales_requests')}  # noqa: E731
        with engine.connect() as conn:
            assert {'deleted_at', 'deleted_by'} <= cols(conn)
        command.downgrade(config, 'crm_sales_0047')
        with engine.connect() as conn:
            assert not {'deleted_at', 'deleted_by'} & cols(conn)
        command.upgrade(config, 'crm_sales_0048')
        with engine.begin() as conn:
            for stmt in ("INSERT INTO contacts (id) VALUES (1)",
                         "INSERT INTO requests (id, request_id, contact_id, direction, status) "
                         "VALUES (1, 'r1', 1, 'sales_tour', 'new')",
                         "INSERT INTO sales_requests (request_id, ft_number, product, sales_stage, funnel_version, "
                         "fields, checks, deleted_at, deleted_by) "
                         "VALUES (1, 'FT-0001', 'tour', 'new', 1, '{}', '{}', CURRENT_TIMESTAMP, 'daulet')"):
                conn.execute(text(stmt))
        with pytest.raises(RuntimeError, match='preserve crm sales data'):
            command.downgrade(config, 'crm_sales_0047')
        with engine.connect() as conn:
            assert {'deleted_at', 'deleted_by'} <= cols(conn)
    finally:
        engine.dispose()
