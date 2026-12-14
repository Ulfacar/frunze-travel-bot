"""Новая CRM продаж: колонка sales_requests.touches — касания «Клиент замолчал» (api.md §5.6).

Отдельная ревизия, а не правка опубликованной crm_sales_0045 (ревью 15.12): база, уже стоящая
на 0045, иначе осталась бы без колонки при той же ревизии.

ПОРЯДОК ВЫКАТА — как у 0045: сначала код, в котором app/crm_main.py принимает crm_sales_0046
(COMPATIBLE_SCHEMAS), затем миграция. Колонка nullable: старый код её не читает.
downgrade отказывает, если касания уже записаны хоть у одной заявки; офлайн-downgrade запрещён.
"""
import sqlalchemy as sa
from alembic import op

revision = 'crm_sales_0046'
down_revision = 'crm_sales_0045'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('sales_requests', sa.Column('touches', sa.JSON(), nullable=True))


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('offline downgrade cannot verify empty sales data')
    connection = op.get_bind()
    if connection.dialect.name == 'postgresql':
        connection.execute(sa.text('LOCK TABLE sales_requests IN ACCESS EXCLUSIVE MODE'))
    if connection.scalar(sa.text('SELECT count(*) FROM sales_requests WHERE touches IS NOT NULL')):
        raise RuntimeError('preserve crm sales data')
    with op.batch_alter_table('sales_requests') as batch:
        batch.drop_column('touches')
