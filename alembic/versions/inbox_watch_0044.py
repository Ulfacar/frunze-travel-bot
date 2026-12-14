"""Сторож входящих Wappi, шаг 1: колонки inbox_events для исхода и сигнала; без backfill.

Аддитивно: четыре колонки и индекс (status, received_at). Таблица на проде пуста
(14.12.2026), поэтому downgrade безопасен, пока тумблер wappi_inbox_enabled не включали;
если строки уже есть — downgrade отказывает, чтобы не потерять долг сигналов.
"""
import sqlalchemy as sa
from alembic import op

revision = 'inbox_watch_0044'
down_revision = 'e6_sop_review_evidence_0043'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('inbox_events', sa.Column('conv_key', sa.String(190), nullable=False, server_default=''))
    op.add_column('inbox_events', sa.Column('error_class', sa.String(64), nullable=False, server_default=''))
    op.add_column('inbox_events', sa.Column('dispatched_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('inbox_events', sa.Column('alerted_at', sa.DateTime(timezone=True), nullable=True))
    op.create_index('ix_inbox_events_status_received', 'inbox_events', ['status', 'received_at'])


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('offline downgrade cannot verify empty inbox watch history')
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT count(*) FROM inbox_events WHERE conv_key <> '' OR dispatched_at IS NOT NULL OR alerted_at IS NOT NULL")):
        raise RuntimeError('preserve inbox watch history')
    op.drop_index('ix_inbox_events_status_received', table_name='inbox_events')
    with op.batch_alter_table('inbox_events') as batch:
        batch.drop_column('alerted_at')
        batch.drop_column('dispatched_at')
        batch.drop_column('error_class')
        batch.drop_column('conv_key')
