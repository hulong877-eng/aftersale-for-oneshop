"""settlement ledger and reservation

Revision ID: 5f0a7c1d9b42
Revises: 0655ee231975
Create Date: 2026-12-02 20:10:00.000000

根因修复：把资金边界从工单/轮次上移到订单+用户日账本，审批预占、成功确认、关闭释放。
"""
from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "5f0a7c1d9b42"
down_revision: str | None = "0655ee231975"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DT = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")


def upgrade() -> None:
    op.create_table(
        "settlement_ledger",
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("scope_key", sa.String(length=64), nullable=False),
        sa.Column("limit_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("reserved_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("settled_amount", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", DT, nullable=False),
        sa.PrimaryKeyConstraint("scope", "scope_key"),
    )

    op.create_table(
        "settlement_reservation",
        sa.Column("ticket_id", sa.String(length=32), nullable=False),
        sa.Column("round_no", sa.Integer(), nullable=False),
        sa.Column("order_id", sa.String(length=32), nullable=False),
        sa.Column("buyer_id", sa.String(length=32), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="RESERVED"),
        sa.Column("fund_id", sa.String(length=32)),
        sa.Column("reason", sa.String(length=200)),
        sa.Column("created_at", DT, nullable=False),
        sa.Column("confirmed_at", DT),
        sa.Column("released_at", DT),
        sa.PrimaryKeyConstraint("ticket_id", "round_no"),
    )
    op.create_index(
        "ix_settlement_reservation_order_id", "settlement_reservation", ["order_id"], unique=False
    )
    op.create_index(
        "ix_settlement_reservation_buyer_id", "settlement_reservation", ["buyer_id"], unique=False
    )

    _backfill()


def _backfill() -> None:
    """历史在途/成功流水补授权，避免上线后已有 FUNDING 工单无法收敛。"""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            """
            SELECT f.fund_id, f.ticket_id, f.appeal_seq, f.order_id, f.amount, f.status,
                   t.buyer_id, t.claim_amount
            FROM fund_record f
            JOIN ticket t ON t.ticket_id = f.ticket_id
            WHERE f.status IN ('INIT', 'PROCESSING', 'SUCCESS', 'FAILED')
              AND t.status IN ('FUNDING', 'FUND_FAILED', 'SUCCESS_CLOSED')
            """
        )
    ).mappings()

    order_reserved: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    order_settled: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    day_reserved: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    day_settled: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    order_limit: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    day_limit: dict[str, Decimal] = defaultdict(lambda: Decimal("300"))

    for row in rows:
        amount = Decimal(str(row["amount"] or 0))
        status = "CONFIRMED" if row["status"] == "SUCCESS" else "RESERVED"
        day_key = f"{row['buyer_id']}:1970-01-01"  # 历史日归属未知，单列账本隔离
        bind.execute(
            sa.text(
                """
                INSERT INTO settlement_reservation
                    (ticket_id, round_no, order_id, buyer_id, amount, status, fund_id,
                     reason, created_at, confirmed_at, released_at)
                SELECT :ticket_id, :round_no, :order_id, :buyer_id, :amount, :status, :fund_id,
                       'migration_backfill', CURRENT_TIMESTAMP, NULL, NULL
                WHERE NOT EXISTS (
                    SELECT 1 FROM settlement_reservation
                    WHERE ticket_id = :ticket_id AND round_no = :round_no
                )
                """
            ),
            {
                "ticket_id": row["ticket_id"],
                "round_no": int(row["appeal_seq"] or 0),
                "order_id": row["order_id"],
                "buyer_id": row["buyer_id"],
                # sqlite3 不接受 Decimal 作为绑定参数（MySQL 可以）：统一转 float
                "amount": float(amount),
                "status": status,
                "fund_id": row["fund_id"],
            },
        )
        if status == "CONFIRMED":
            order_settled[row["order_id"]] += amount
            day_settled[day_key] += amount
        else:
            order_reserved[row["order_id"]] += amount
            day_reserved[day_key] += amount
        order_limit[row["order_id"]] = max(
            order_limit[row["order_id"]], Decimal(str(row["claim_amount"] or 0))
        )
        day_limit[day_key] = max(
            day_limit[day_key],
            day_reserved[day_key] + day_settled[day_key],
        )

    ledgers = []
    for order_id in order_used_keys(order_reserved, order_settled):
        used = order_reserved[order_id] + order_settled[order_id]
        ledgers.append((
            "ORDER", order_id, max(order_limit[order_id], used),
            order_reserved[order_id], order_settled[order_id],
        ))
    for day_key in order_used_keys(day_reserved, day_settled):
        used = day_reserved[day_key] + day_settled[day_key]
        ledgers.append((
            "BUYER_DAY", day_key, max(day_limit[day_key], used),
            day_reserved[day_key], day_settled[day_key],
        ))

    for scope, key, limit, reserved, settled in ledgers:
        bind.execute(
            sa.text(
                """
                INSERT INTO settlement_ledger
                    (scope, scope_key, limit_amount, reserved_amount, settled_amount, version, updated_at)
                VALUES (:scope, :key, :limit, :reserved, :settled, 0, CURRENT_TIMESTAMP)
                """
            ),
            {
                "scope": scope,
                "key": key,
                "limit": float(limit),
                "reserved": float(reserved),
                "settled": float(settled),
            },
        )


def order_used_keys(reserved: dict, settled: dict) -> set[str]:
    return set(reserved) | set(settled)


def downgrade() -> None:
    op.drop_index("ix_settlement_reservation_buyer_id", table_name="settlement_reservation")
    op.drop_index("ix_settlement_reservation_order_id", table_name="settlement_reservation")
    op.drop_table("settlement_reservation")
    op.drop_table("settlement_ledger")
