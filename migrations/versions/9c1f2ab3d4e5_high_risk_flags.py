"""高危/专家标记字段（基础设施托管列，不参与 persist 覆盖）

Revision ID: 9c1f2ab3d4e5
Revises: 67826955416b
"""
import sqlalchemy as sa
from alembic import op

revision = "9c1f2ab3d4e5"
down_revision = "67826955416b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("ticket") as batch:
        batch.add_column(sa.Column("is_high_risk", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("risk_source", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("expert_flag", sa.Integer(), nullable=False, server_default="0"))
    op.create_index("ix_ticket_is_high_risk", "ticket", ["is_high_risk"])
    op.create_index("ix_ticket_expert_flag", "ticket", ["expert_flag"])


def downgrade() -> None:
    op.drop_index("ix_ticket_expert_flag", table_name="ticket")
    op.drop_index("ix_ticket_is_high_risk", table_name="ticket")
    with op.batch_alter_table("ticket") as batch:
        batch.drop_column("expert_flag")
        batch.drop_column("risk_source")
        batch.drop_column("is_high_risk")
