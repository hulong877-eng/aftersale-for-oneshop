"""security outbox fund attempt open order key

Revision ID: 19899952c8ab
Revises: d3980f459d22
Create Date: 2026-12-02 15:58:28.743449

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = '19899952c8ab'
down_revision: str | None = 'd3980f459d22'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('ticket_event_outbox',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('event_id', sa.String(length=32), nullable=False),
    sa.Column('event_type', sa.String(length=32), nullable=False),
    sa.Column('ticket_id', sa.String(length=32), nullable=False),
    sa.Column('routing_key', sa.String(length=64), nullable=True),
    sa.Column('payload', sa.JSON(), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('created_at', sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql'), nullable=False),
    sa.Column('sent_at', sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('event_id')
    )
    op.create_index(op.f('ix_ticket_event_outbox_ticket_id'), 'ticket_event_outbox', ['ticket_id'], unique=False)
    # 申诉轮次：nullable=False + server_default 兼容已有行（SQLite/MySQL 通用）
    op.add_column('fund_record', sa.Column('appeal_seq', sa.Integer(), nullable=False, server_default='0'))
    # 唯一约束统一用唯一索引实现（SQLite 不支持 ALTER 加约束）
    op.create_index('uq_fund_ticket_attempt', 'fund_record', ['ticket_id', 'appeal_seq'], unique=True)
    op.add_column('ticket', sa.Column('open_order_key', sa.String(length=32), nullable=True))
    op.create_index('ux_ticket_open_order_key', 'ticket', ['open_order_key'], unique=True)


def downgrade() -> None:
    op.drop_index('ux_ticket_open_order_key', table_name='ticket')
    op.drop_column('ticket', 'open_order_key')
    op.drop_index('uq_fund_ticket_attempt', table_name='fund_record')
    op.drop_column('fund_record', 'appeal_seq')
    op.drop_index(op.f('ix_ticket_event_outbox_ticket_id'), table_name='ticket_event_outbox')
    op.drop_table('ticket_event_outbox')
