"""audit hash chain and append-only guards

给审计日志加逐行哈希链 + 工单头部指针，历史行按同一算法回填；
数据库层加 BEFORE UPDATE/DELETE 触发器，审计只能追加。

Revision ID: c9d3e7b1a52f
Revises: b8e4c2a7f16d
Create Date: 2026-12-02 22:00:00.000000
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9d3e7b1a52f"
down_revision: str | Sequence[str] | None = "b8e4c2a7f16d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("ticket", sa.Column("audit_seq", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(
        "ticket",
        sa.Column(
            "audit_head_hash", sa.String(length=64),
            nullable=False, server_default="0" * 64,
        ),
    )
    op.add_column(
        "ticket_audit_log", sa.Column("seq_no", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "ticket_audit_log",
        sa.Column("prev_hash", sa.String(length=64), nullable=False, server_default="0" * 64),
    )
    op.add_column(
        "ticket_audit_log",
        sa.Column("entry_hash", sa.String(length=64), nullable=False, server_default=""),
    )

    # 历史行按当前算法补链：不改写业务内容，只补防篡改元数据
    from app.infrastructure.audit import compute_entry_hash
    from app.infrastructure.models import AUDIT_GENESIS_HASH

    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, ticket_id, action, from_status, to_status, before_json, after_json, "
            "operator_id, operator_role, note, event_id, llm_raw_json, rule_hits_json "
            "FROM ticket_audit_log ORDER BY ticket_id, id"
        )
    ).mappings()
    counters: dict[str, tuple[int, str]] = {}
    for row in rows:
        ticket_id = row["ticket_id"]
        seq, prev = counters.get(ticket_id, (0, AUDIT_GENESIS_HASH))
        seq += 1
        digest = compute_entry_hash(
            seq_no=seq,
            prev_hash=prev,
            ticket_id=ticket_id,
            action=row["action"],
            from_status=row["from_status"],
            to_status=row["to_status"],
            before_json=row["before_json"],
            after_json=row["after_json"],
            operator_id=row["operator_id"],
            operator_role=row["operator_role"],
            note=row["note"],
            event_id=row["event_id"],
            llm_raw_json=row["llm_raw_json"],
            rule_hits_json=row["rule_hits_json"],
        )
        bind.execute(
            sa.text(
                "UPDATE ticket_audit_log SET seq_no=:seq, prev_hash=:prev, entry_hash=:hash "
                "WHERE id=:id"
            ),
            {"seq": seq, "prev": prev, "hash": digest, "id": row["id"]},
        )
        counters[ticket_id] = (seq, digest)
    for ticket_id, (seq, digest) in counters.items():
        bind.execute(
            sa.text(
                "UPDATE ticket SET audit_seq=:seq, audit_head_hash=:hash WHERE ticket_id=:tid"
            ),
            {"seq": seq, "hash": digest, "tid": ticket_id},
        )

    # 触发器是可选的纵深防御：部分托管 MySQL 未授予 SUPER / 未开
    # log_bin_trust_function_creators 时会拒绝 CREATE TRIGGER（错误 1419）。
    # 此时不能让迁移整体失败（ORM 层 before_flush 已禁止审计 UPDATE/DELETE），
    # 只降级告警，保证部署不被环境权限卡死。
    dialect = bind.dialect.name
    if dialect != "sqlite":
        try:
            _create_mysql_triggers()
        except Exception as exc:  # noqa: BLE001 - 权限不足属预期降级
            print(f"[audit] 跳过数据库触发器（权限不足）：{exc}")
        return
    if dialect == "sqlite":
        op.execute(
            "CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON ticket_audit_log "
            "BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END"
        )
        op.execute(
            "CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON ticket_audit_log "
            "BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END"
        )
    else:
        op.execute(
            "CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON ticket_audit_log "
            "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit log is append-only'"
        )
        op.execute(
            "CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON ticket_audit_log "
            "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit log is append-only'"
        )


def _create_mysql_triggers() -> None:
    op.execute(
        "CREATE TRIGGER trg_audit_no_update BEFORE UPDATE ON ticket_audit_log "
        "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit log is append-only'"
    )
    op.execute(
        "CREATE TRIGGER trg_audit_no_delete BEFORE DELETE ON ticket_audit_log "
        "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'audit log is append-only'"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_audit_no_delete")
    op.execute("DROP TRIGGER trg_audit_no_update")
    op.drop_column("ticket_audit_log", "entry_hash")
    op.drop_column("ticket_audit_log", "prev_hash")
    op.drop_column("ticket_audit_log", "seq_no")
    op.drop_column("ticket", "audit_head_hash")
    op.drop_column("ticket", "audit_seq")
