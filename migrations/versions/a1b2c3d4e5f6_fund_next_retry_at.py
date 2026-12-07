"""资金发起重试：新增 next_retry_at（指数退避调度）

Revision ID: a1b2c3d4e5f6
Revises: 7b2c4d6e8f01
"""
import sqlalchemy as sa
from alembic import op

revision = "a1b2c3d4e5f6"
down_revision = "7b2c4d6e8f01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fund_record", sa.Column("next_retry_at", sa.DateTime(timezone=False), nullable=True))


def downgrade() -> None:
    op.drop_column("fund_record", "next_retry_at")
