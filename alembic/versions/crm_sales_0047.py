"""Новая CRM продаж: колонка sales_request_events.note — заметки в истории заявки (screens.md §4.13).

ПОРЯДОК ВЫКАТА — как у 0045/0046: сначала код, в котором app/crm_main.py принимает crm_sales_0047
(COMPATIBLE_SCHEMAS), затем миграция. Колонка nullable: старый код её не читает и не пишет.
downgrade отказывает, если хоть одна заметка уже записана; офлайн-downgrade запрещён.
"""
import sqlalchemy as sa
from alembic import op

revision = 'crm_sales_0047'
down_revision = 'crm_sales_0046'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('sales_request_events', sa.Column('note', sa.Text(), nullable=True))


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('offline downgrade cannot verify empty sales data')
    connection = op.get_bind()
    if connection.dialect.name == 'postgresql':
        connection.execute(sa.text('LOCK TABLE sales_request_events IN ACCESS EXCLUSIVE MODE'))
    if connection.scalar(sa.text('SELECT count(*) FROM sales_request_events WHERE note IS NOT NULL')):
        raise RuntimeError('preserve crm sales data')
    with op.batch_alter_table('sales_request_events') as batch:
        batch.drop_column('note')
