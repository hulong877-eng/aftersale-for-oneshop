"""event dedup per consumer

Revision ID: 7b3b92f86147
Revises: ace7265761ff
Create Date: 2026-12-02 00:11:45.073028

去重键从 event_id 升级为 (event_id, consumer) 复合主键：
同一事件被多个队列 fanout 消费时互不干扰。
该表仅存幂等标记，重建丢失数据无害（事件重投会重新幂等处理）。
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '7b3b92f86147'
down_revision: str | None = 'ace7265761ff'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("event_dedup")
    op.create_table(
        "event_dedup",
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("consumer", sa.String(length=32), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("event_id", "consumer"),
    )


def downgrade() -> None:
    op.drop_table("event_dedup")
    op.create_table(
        "event_dedup",
        sa.Column("event_id", sa.String(length=32), nullable=False),
        sa.Column("consumed_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )
