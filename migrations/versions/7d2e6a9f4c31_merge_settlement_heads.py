"""merge settlement heads

Revision ID: 7d2e6a9f4c31
Revises: 5f0a7c1d9b42, a3f1c9d2b8e4
Create Date: 2026-12-02 20:30:00.000000

历史分支已有两个 head，合并为单一 head，避免 alembic upgrade head 失败。
"""
from collections.abc import Sequence

revision: str = "7d2e6a9f4c31"
down_revision: str | tuple[str, ...] | None = ("5f0a7c1d9b42", "a3f1c9d2b8e4")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 纯合并迁移：两侧变更已在各自分支应用。
    pass


def downgrade() -> None:
    pass
