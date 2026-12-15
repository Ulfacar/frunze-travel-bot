"""Новая CRM продаж: удаление заявки с «Вернуть» (screens.md: «У удаления всегда есть „Вернуть“»).

Колонки sales_requests.deleted_at / deleted_by: заявка прячется, журнал и данные остаются,
учредитель возвращает её одной кнопкой. Стирать ли спрятанное окончательно — вопрос владельцу.

ПОРЯДОК ВЫКАТА — как у 0045–0047: сначала код, в котором app/crm_main.py принимает crm_sales_0048
(COMPATIBLE_SCHEMAS), затем миграция. Колонки nullable: старый код их не читает и не пишет.
downgrade отказывает, если хоть одна заявка удалена (иначе она молча вернулась бы на доску);
офлайн-downgrade запрещён.
"""
import sqlalchemy as sa
from alembic import op

revision = 'crm_sales_0048'
down_revision = 'crm_sales_0047'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('sales_requests') as batch:
        batch.add_column(sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column('deleted_by', sa.String(64), nullable=True))


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('offline downgrade cannot verify empty sales data')
    connection = op.get_bind()
    if connection.dialect.name == 'postgresql':
        connection.execute(sa.text('LOCK TABLE sales_requests IN ACCESS EXCLUSIVE MODE'))
    if connection.scalar(sa.text('SELECT count(*) FROM sales_requests WHERE deleted_at IS NOT NULL')):
        raise RuntimeError('preserve crm sales data')
    with op.batch_alter_table('sales_requests') as batch:
        batch.drop_column('deleted_by')
        batch.drop_column('deleted_at')
