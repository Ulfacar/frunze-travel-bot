"""Новая CRM продаж, шаг 1 «каркас заявки»: таблицы sales_requests (расширение requests 1:1),
sales_staff, sales_request_events, sales_sequences. Только новые таблицы: requests и старый код
не меняются, поэтому выкат кода до миграции безопасен при выключенном crm_sales_enabled.

ПОРЯДОК ВЫКАТА (ревью Codex 14.12, P1): сначала код, в котором app/crm_main.py принимает crm_sales_0045
(COMPATIBLE_SCHEMAS), и только потом эта миграция. Код ДО неё пускает только 0043/0044 и после миграции
при рестарте не поднимет CRM-процесс. Откат кода — вместе с downgrade до схемы, которую принимает
целевой коммит: 5de3d10…ee2be8d → до 0044; f8e7e48 и ниже → до 0043 (правило — в карточке шага 1).

downgrade отказывает, если есть заявки CRM, события журнала или сотрудники раздела — данные продаж
не теряются молча. Офлайн-downgrade запрещён (пустоту не проверить).
"""
import sqlalchemy as sa
from alembic import op

revision = 'crm_sales_0045'
down_revision = 'inbox_watch_0044'
branch_labels = None
depends_on = None



def upgrade():
    op.create_table(
        'sales_requests',
        sa.Column('request_id', sa.Integer(), sa.ForeignKey('requests.id'), primary_key=True),
        sa.Column('ft_number', sa.String(16), nullable=False, unique=True),
        sa.Column('product', sa.String(16), nullable=False),
        sa.Column('sales_stage', sa.String(32), nullable=False),
        sa.Column('funnel_version', sa.Integer(), nullable=False),
        sa.Column('stage_entered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('pool_entered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('owner_login', sa.String(64), nullable=True),
        sa.Column('owner_office', sa.String(64), nullable=False, server_default=''),
        sa.Column('source', sa.String(32), nullable=False, server_default=''),
        sa.Column('hotness', sa.String(16), nullable=False, server_default=''),
        sa.Column('next_contact_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('refusal_reason', sa.String(64), nullable=False, server_default=''),
        sa.Column('fields', sa.JSON(), nullable=False),
        sa.Column('checks', sa.JSON(), nullable=False),
        sa.Column('fields_version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('revision', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_by', sa.String(64), nullable=False, server_default=''),
    )
    op.create_index('ix_sales_requests_owner_login', 'sales_requests', ['owner_login'])
    op.create_table(
        'sales_staff',
        sa.Column('login', sa.String(64), primary_key=True),
        sa.Column('office', sa.String(64), nullable=False, server_default=''),
        sa.Column('role', sa.String(16), nullable=False, server_default='manager'),
        sa.Column('active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("role IN ('founder','manager')", name='ck_sales_staff_role'),
    )
    op.create_table(
        'sales_request_events',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('request_id', sa.Integer(), sa.ForeignKey('requests.id'), nullable=True),
        sa.Column('actor', sa.String(64), nullable=False),
        sa.Column('command', sa.String(32), nullable=False),
        sa.Column('command_id', sa.String(64), nullable=False, unique=True),
        sa.Column('payload_hash', sa.String(64), nullable=False),
        sa.Column('before', sa.JSON(), nullable=True),
        sa.Column('after', sa.JSON(), nullable=True),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_sales_request_events_request_id', 'sales_request_events', ['request_id'])
    op.create_table(
        'sales_sequences',
        sa.Column('name', sa.String(32), primary_key=True),
        sa.Column('next_value', sa.Integer(), nullable=False),
    )


def downgrade():
    if op.get_context().as_sql:
        raise RuntimeError('offline downgrade cannot verify empty sales data')
    connection = op.get_bind()
    if connection.dialect.name == 'postgresql':
        # Блокировка до проверки пустоты и до конца транзакции: иначе запись другого процесса между
        # SELECT count и DROP была бы удалена без отказа (ревью Codex 14.12, P2).
        connection.execute(sa.text('LOCK TABLE sales_requests, sales_request_events, sales_staff, '
                                   'sales_sequences IN ACCESS EXCLUSIVE MODE'))
    if (connection.scalar(sa.text('SELECT count(*) FROM sales_requests'))
            or connection.scalar(sa.text('SELECT count(*) FROM sales_request_events'))
            or connection.scalar(sa.text('SELECT count(*) FROM sales_staff'))):
        raise RuntimeError('preserve crm sales data')
    op.drop_table('sales_sequences')
    op.drop_index('ix_sales_request_events_request_id', table_name='sales_request_events')
    op.drop_table('sales_request_events')
    op.drop_table('sales_staff')
    op.drop_index('ix_sales_requests_owner_login', table_name='sales_requests')
    op.drop_table('sales_requests')
