"""规则变更留痕表

Revision ID: 7b2c4d6e8f01
Revises: 9c1f2ab3d4e5
"""
import sqlalchemy as sa
from alembic import op

revision = "7b2c4d6e8f01"
down_revision = "9c1f2ab3d4e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "risk_rule_change",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("rule_code", sa.String(length=32), nullable=False),
        sa.Column("old_params", sa.JSON(), nullable=True),
        sa.Column("new_params", sa.JSON(), nullable=True),
        sa.Column("old_enabled", sa.Integer(), nullable=True),
        sa.Column("new_enabled", sa.Integer(), nullable=True),
        sa.Column("changed_by", sa.String(length=32), nullable=False),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=False), nullable=False),
    )
    op.create_index("ix_risk_rule_change_rule_code", "risk_rule_change", ["rule_code"])
    op.create_index("ix_risk_rule_change_changed_at", "risk_rule_change", ["changed_at"])


def downgrade() -> None:
    op.drop_index("ix_risk_rule_change_changed_at", table_name="risk_rule_change")
    op.drop_index("ix_risk_rule_change_rule_code", table_name="risk_rule_change")
    op.drop_table("risk_rule_change")
