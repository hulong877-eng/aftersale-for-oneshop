"""datetime microsecond precision for mysql

Revision ID: 0655ee231975
Revises: 7b3b92f86147
Create Date: 2026-12-02

MySQL DATETIME 秒级四舍五入会导致晚到消息防护误判（详见 models.DT 注释）：
全部时间列升级为 DATETIME(6) 微秒精度。SQLite 原生微秒，此处为空操作。
"""
from collections.abc import Sequence

from alembic import op
from sqlalchemy.dialects import mysql

revision: str = '0655ee231975'
down_revision: str | None = '7b3b92f86147'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (表, 列, 是否可空) —— 全部 DateTime 列
_COLUMNS: list[tuple[str, str, bool]] = [
    ("ticket", "expire_time", True),
    ("ticket", "created_at", False),
    ("ticket", "updated_at", False),
    ("ticket", "closed_at", True),
    ("ticket_evidence", "created_at", False),
    ("ticket_audit_log", "created_at", False),
    ("ticket_order_snapshot", "created_at", False),
    ("user_risk", "updated_at", False),
    ("fund_record", "paid_at", True),
    ("fund_record", "created_at", False),
    ("fund_record", "updated_at", False),
    ("sample_label", "created_at", False),
    ("cs_assign", "assigned_at", False),
    ("notify_record", "created_at", False),
    ("ops_state", "updated_at", False),
    ("sys_user", "created_at", False),
    ("event_dedup", "consumed_at", False),
]


def upgrade() -> None:
    if op.get_bind().dialect.name != "mysql":
        return
    for table, column, nullable in _COLUMNS:
        op.alter_column(
            table, column,
            existing_type=mysql.DATETIME,
            type_=mysql.DATETIME(fsp=6),
            existing_nullable=nullable,
            nullable=nullable,
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "mysql":
        return
    for table, column, nullable in _COLUMNS:
        op.alter_column(
            table, column,
            existing_type=mysql.DATETIME(fsp=6),
            type_=mysql.DATETIME,
            existing_nullable=nullable,
            nullable=nullable,
        )
