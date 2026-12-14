"""0041 is additive and never downgrades a populated review history."""
import io

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine,inspect,text

from app.domain.models import DomainBase
from tests.test_knowledge_migration import config

PREVIOUS='e6_work_process_evidence_0040'
CURRENT='e6_work_review_events_0041'


from tests.test_entry_anchor_migration import INBOX_WATCH_0044_COLUMNS


def metadata_options():
    # 0042 adds these tables; this test continues to verify the exact 0041 schema.
    later={'entry_anchor_events','entry_anchor_pins','entry_conditional_evidence','entry_sop_review_evidence'}
    return dict(compare_type=True,include_object=lambda obj,name,kind,reflected,compare_to:
        not (kind=='table' and name in later or kind=='column' and obj.table.name=='entry_deadline_tasks' and name=='expected_at'
             # 0044 (inbox watch) columns and index
             or kind=='column' and obj.table.name=='inbox_events' and name in INBOX_WATCH_0044_COLUMNS
             or kind=='table' and name.startswith('sales_') or kind=='index' and obj.table.name.startswith('sales_')
             or kind=='index' and name=='ix_inbox_events_status_received'))


def test_review_additive_empty_cycle_and_full_metadata(config):
    command.upgrade(config,PREVIOUS);engine=create_engine(config.get_main_option('sqlalchemy.url'))
    def old_schema(conn):
        return dict(conn.execute(text("SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%work_review%'" )).all())
    try:
        with engine.connect() as conn:before=old_schema(conn)
        command.upgrade(config,CURRENT)
        with engine.connect() as conn:
            assert old_schema(conn)==before
            assert compare_metadata(MigrationContext.configure(conn,opts=metadata_options()),DomainBase.metadata)==[]
            assert conn.scalar(text('SELECT count(*) FROM entry_work_review_events'))==0
        command.downgrade(config,PREVIOUS)
        with engine.connect() as conn:assert 'entry_work_review_events' not in inspect(conn).get_table_names() and old_schema(conn)==before
        command.upgrade(config,CURRENT)
        with engine.connect() as conn:assert compare_metadata(MigrationContext.configure(conn,opts=metadata_options()),DomainBase.metadata)==[]
    finally:engine.dispose()


def test_review_postgres_ddl_and_offline_downgrade(config):
    config.set_main_option('sqlalchemy.url','postgresql+asyncpg://localhost/unused')
    config.output_buffer=io.StringIO();command.upgrade(config,f'{PREVIOUS}:{CURRENT}',sql=True)
    ddl=config.output_buffer.getvalue()
    assert 'CREATE TABLE entry_work_review_events' in ddl and 'FOREIGN KEY(application_id, case_id, applicant_id, procedure)' in ddl
    assert 'FOREIGN KEY(task_id) REFERENCES calendar_tasks (id)' in ddl and 'DROP TABLE' not in ddl
    with pytest.raises(RuntimeError,match='offline downgrade'):command.downgrade(config,f'{CURRENT}:{PREVIOUS}',sql=True)
