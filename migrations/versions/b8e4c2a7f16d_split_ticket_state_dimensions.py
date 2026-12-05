"""split overloaded ticket.status into orthogonal dimensions

把混了生命周期/队列/资金结果/关单结论四种语义的单字段拆成四个正交字段；
按旧状态回填后删除 status 列，并补上买家热查询需要的复合索引。
审计表里的 from_status/to_status 是历史快照，保持原值不改写。

Revision ID: b8e4c2a7f16d
Revises: 7d2e6a9f4c31
Create Date: 2026-12-02 21:00:00.000000
"""
from collections.abc import Sequence

from alembic import op

revision: str = "b8e4c2a7f16d"
down_revision: str | Sequence[str] | None = "7d2e6a9f4c31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ticket ADD COLUMN lifecycle VARCHAR(16) NOT NULL DEFAULT 'NEW'"
    )
    op.execute(
        "ALTER TABLE ticket ADD COLUMN queue VARCHAR(16) NOT NULL DEFAULT 'NONE'"
    )
    op.execute(
        "ALTER TABLE ticket ADD COLUMN fund_state VARCHAR(16) NOT NULL DEFAULT 'NONE'"
    )
    op.execute(
        "ALTER TABLE ticket ADD COLUMN close_result VARCHAR(16) NOT NULL DEFAULT 'NONE'"
    )
    op.execute(
        """
        UPDATE ticket SET
          lifecycle = CASE status
            WHEN 'INIT' THEN 'NEW'
            WHEN 'INFO_VERIFY' THEN 'VERIFYING'
            WHEN 'PENDING_REVIEW' THEN 'ADJUDICATING'
            WHEN 'EXPERT_REVIEW' THEN 'ADJUDICATING'
            WHEN 'PROCESSING' THEN 'ADJUDICATING'
            WHEN 'FUNDING' THEN 'EXECUTING'
            WHEN 'FUND_FAILED' THEN 'EXECUTING'
            WHEN 'SUCCESS_CLOSED' THEN 'CLOSED'
            WHEN 'REJECTED_CLOSED' THEN 'CLOSED'
            WHEN 'MANUAL_CLOSED' THEN 'CLOSED'
            ELSE 'NEW' END,
          queue = CASE status
            WHEN 'PENDING_REVIEW' THEN 'CS'
            WHEN 'EXPERT_REVIEW' THEN 'EXPERT'
            WHEN 'FUNDING' THEN 'FUND'
            WHEN 'FUND_FAILED' THEN 'FUND'
            ELSE 'NONE' END,
          fund_state = CASE status
            WHEN 'FUNDING' THEN 'PENDING'
            WHEN 'FUND_FAILED' THEN 'FAILED'
            WHEN 'SUCCESS_CLOSED' THEN 'SUCCESS'
            ELSE 'NONE' END,
          close_result = CASE status
            WHEN 'SUCCESS_CLOSED' THEN 'APPROVED'
            WHEN 'REJECTED_CLOSED' THEN 'REJECTED'
            WHEN 'MANUAL_CLOSED' THEN 'MANUAL'
            ELSE 'NONE' END
        """
    )
    # SQLite 拒绝「在仍有索引引用时删列」（MySQL 会自动连带删索引），
    # 因此必须先显式删除 status 上的旧索引，否则全新库迁移直接失败。
    op.drop_index("ix_ticket_status", table_name="ticket")
    op.execute("ALTER TABLE ticket DROP COLUMN status")
    op.create_index("ix_ticket_lifecycle", "ticket", ["lifecycle"])
    op.create_index("ix_ticket_queue", "ticket", ["queue"])
    op.create_index("ix_ticket_fund_state", "ticket", ["fund_state"])
    op.create_index(
        "ix_ticket_buyer_archive_created", "ticket", ["buyer_id", "archived_at", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_ticket_buyer_archive_created", table_name="ticket")
    op.drop_index("ix_ticket_fund_state", table_name="ticket")
    op.drop_index("ix_ticket_queue", table_name="ticket")
    op.drop_index("ix_ticket_lifecycle", table_name="ticket")
    op.execute(
        "ALTER TABLE ticket ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'INIT'"
    )
    op.create_index("ix_ticket_status", "ticket", ["status"])
    op.execute(
        """
        UPDATE ticket SET status = CASE
          WHEN close_result = 'APPROVED' THEN 'SUCCESS_CLOSED'
          WHEN close_result = 'REJECTED' THEN 'REJECTED_CLOSED'
          WHEN close_result = 'MANUAL' THEN 'MANUAL_CLOSED'
          WHEN fund_state = 'FAILED' THEN 'FUND_FAILED'
          WHEN fund_state = 'SUCCESS' THEN 'SUCCESS_CLOSED'
          WHEN fund_state = 'PENDING' THEN 'FUNDING'
          WHEN queue = 'CS' THEN 'PENDING_REVIEW'
          WHEN queue = 'EXPERT' THEN 'EXPERT_REVIEW'
          WHEN lifecycle = 'VERIFYING' THEN 'INFO_VERIFY'
          WHEN lifecycle = 'ADJUDICATING' THEN 'PROCESSING'
          ELSE 'INIT' END
        """
    )
    for column in ("close_result", "fund_state", "queue", "lifecycle"):
        op.execute(f"ALTER TABLE ticket DROP COLUMN {column}")
