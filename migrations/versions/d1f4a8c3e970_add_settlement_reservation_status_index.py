"""add settlement reservation status index

Revision ID: d1f4a8c3e970
Revises: c9d3e7b1a52f
Create Date: 2026-12-02 23:30:00.000000

模型里声明了 settlement_reservation.status 的索引（按状态扫在途授权），
但建表迁移漏建，导致全新库升级后 alembic check 报漂移；这里补齐，
并做存在性判断以兼容已按旧版本迁移过的库。
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1f4a8c3e970"
down_revision: str | Sequence[str] | None = "c9d3e7b1a52f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_settlement_reservation_status"
TABLE = "settlement_reservation"


def upgrade() -> None:
    bind = op.get_bind()
    names = {ix["name"] for ix in sa.inspect(bind).get_indexes(TABLE)}
    if INDEX_NAME not in names:
        op.create_index(INDEX_NAME, TABLE, ["status"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    names = {ix["name"] for ix in sa.inspect(bind).get_indexes(TABLE)}
    if INDEX_NAME in names:
        op.drop_index(INDEX_NAME, table_name=TABLE)
