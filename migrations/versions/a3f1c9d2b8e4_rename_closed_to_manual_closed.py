"""rename CLOSED to MANUAL_CLOSED

终态 CLOSED 语义歧义（与 archived_at 冷热归档混淆）→ 重命名为 MANUAL_CLOSED
（仅表示「人工关闭资金悬单」）；归档由 archived_at 字段独立承载，与状态正交。
历史审计快照（before_json/after_json）保留原值，作为不可变历史记录。

Revision ID: a3f1c9d2b8e4
Revises: 2f1c1949922d
Create Date: 2026-12-02 20:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

revision: str = 'a3f1c9d2b8e4'
down_revision: str | None = '2f1c1949922d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE ticket SET status = 'MANUAL_CLOSED' WHERE status = 'CLOSED'")
    op.execute(
        "UPDATE ticket_audit_log SET to_status = 'MANUAL_CLOSED' WHERE to_status = 'CLOSED'"
    )
    op.execute(
        "UPDATE ticket_audit_log SET from_status = 'MANUAL_CLOSED' WHERE from_status = 'CLOSED'"
    )


def downgrade() -> None:
    op.execute("UPDATE ticket SET status = 'CLOSED' WHERE status = 'MANUAL_CLOSED'")
    op.execute(
        "UPDATE ticket_audit_log SET to_status = 'CLOSED' WHERE to_status = 'MANUAL_CLOSED'"
    )
    op.execute(
        "UPDATE ticket_audit_log SET from_status = 'CLOSED' WHERE from_status = 'MANUAL_CLOSED'"
    )
