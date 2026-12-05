"""agent evidence per round

按轮次留档 Agent 证据包：主键从 (ticket_id) 改为 (ticket_id, round_no)，
申诉重开后的再次取证不会覆盖上一轮，复盘/审计能看到每轮证据。

Revision ID: fcd72dadb84b
Revises: 8053dc88c3e5
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "fcd72dadb84b"
down_revision: Union[str, None] = "8053dc88c3e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """重建表换主键（SQLite 不支持 ALTER PK，用「建新表→搬数据→改名」的通用做法）"""
    op.create_table(
        "ticket_agent_evidence_new",
        sa.Column("ticket_id", sa.String(length=32), nullable=False),
        sa.Column("round_no", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pack", sa.JSON(), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["ticket_id"], ["ticket.ticket_id"]),
        sa.PrimaryKeyConstraint("ticket_id", "round_no", name="pk_ticket_agent_evidence"),
    )
    op.execute(
        "INSERT INTO ticket_agent_evidence_new "
        "(ticket_id, round_no, pack, model, prompt_version, created_at) "
        "SELECT ticket_id, 0, pack, model, prompt_version, created_at "
        "FROM ticket_agent_evidence"
    )
    op.drop_table("ticket_agent_evidence")
    op.rename_table("ticket_agent_evidence_new", "ticket_agent_evidence")


def downgrade() -> None:
    op.create_table(
        "ticket_agent_evidence_old",
        sa.Column("ticket_id", sa.String(length=32), nullable=False),
        sa.Column("pack", sa.JSON(), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("prompt_version", sa.String(length=16), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["ticket_id"], ["ticket.ticket_id"]),
        sa.PrimaryKeyConstraint("ticket_id"),
    )
    op.execute(
        "INSERT INTO ticket_agent_evidence_old "
        "(ticket_id, pack, model, prompt_version, created_at) "
        "SELECT ticket_id, pack, model, prompt_version, created_at "
        "FROM ticket_agent_evidence WHERE round_no = 0"
    )
    op.drop_table("ticket_agent_evidence")
    op.rename_table("ticket_agent_evidence_old", "ticket_agent_evidence")
