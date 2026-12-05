"""buyer account + evidence file ref

Revision ID: c3d8a1f6b2e4
Revises: 66a0899a6d0c
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "c3d8a1f6b2e4"
down_revision: str | None = "66a0899a6d0c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "buyer_account",
        sa.Column("buyer_id", sa.String(length=32), nullable=False),
        sa.Column("password_hash", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="ACTIVE"),
        sa.Column("created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False),
        sa.PrimaryKeyConstraint("buyer_id"),
    )
    op.create_table(
        "evidence_file_ref",
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("ticket_id", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=False),
        sa.PrimaryKeyConstraint("url"),
    )
    op.create_index("ix_evidence_file_ref_ticket_id", "evidence_file_ref", ["ticket_id"])


def downgrade() -> None:
    op.drop_index("ix_evidence_file_ref_ticket_id", table_name="evidence_file_ref")
    op.drop_table("evidence_file_ref")
    op.drop_table("buyer_account")