"""审计唯一入口：全系统状态变更的 before/after 快照只在这里构造。

防篡改设计：
- 每行带 seq_no / prev_hash / entry_hash，哈希覆盖业务内容而非只覆盖 id；
- 工单头部保存 audit_seq + audit_head_hash，用来发现「尾部整段删除」；
- ORM 层 before_flush + 数据库触发器同时禁止 UPDATE/DELETE（只追加）。
"""
import hashlib
import json
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.actor import Actor
from app.domain.ticket.ticket import AUDIT_GENESIS_HASH, Ticket
from app.infrastructure.models import AuditLogModel, TicketModel


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def compute_entry_hash(
    *,
    seq_no: int,
    prev_hash: str,
    ticket_id: str,
    action: str,
    from_status: str | None,
    to_status: str | None,
    before_json: dict[str, Any] | None,
    after_json: dict[str, Any] | None,
    operator_id: str,
    operator_role: str,
    note: str | None,
    event_id: str | None,
    llm_raw_json: dict[str, Any] | None,
    rule_hits_json: list[dict[str, Any]] | None,
) -> str:
    """确定性哈希：同一份卷宗在任何进程/数据库都算出同一个值。"""
    payload = {
        "seq_no": seq_no,
        "prev_hash": prev_hash,
        "ticket_id": ticket_id,
        "action": action,
        "from_status": from_status,
        "to_status": to_status,
        "before_json": before_json,
        "after_json": after_json,
        "operator_id": operator_id,
        "operator_role": operator_role,
        "note": note,
        "event_id": event_id,
        "llm_raw_json": llm_raw_json,
        "rule_hits_json": rule_hits_json,
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


async def record_audit(
    session: AsyncSession,
    ticket: Ticket,
    action: str,
    actor: Actor,
    *,
    before: dict[str, Any] | None = None,
    note: str | None = None,
    event_id: str | None = None,
    llm_raw_json: dict[str, Any] | None = None,
    rule_hits_json: list[dict[str, Any]] | None = None,
) -> None:
    """写一条审计：先算链上哈希，再把工单头指针推进到这条哈希。

    头指针用**条件更新**推进（WHERE audit_seq = 旧值）：并发写同一工单时只有一方成功，
    另一方拿 rowcount=0 抛乐观锁异常 → 整条消息回滚重试，链不会分叉。
    """
    expected_seq = int(ticket.audit_seq or 0)
    seq_no = expected_seq + 1
    prev_hash = ticket.audit_head_hash or AUDIT_GENESIS_HASH
    after = ticket.snapshot()
    entry_hash = compute_entry_hash(
        seq_no=seq_no,
        prev_hash=prev_hash,
        ticket_id=ticket.ticket_id,
        action=action,
        from_status=(before or {}).get("status"),
        to_status=ticket.status.value,
        before_json=before,
        after_json=after,
        operator_id=actor.user_id,
        operator_role=actor.role.value,
        note=note,
        event_id=event_id,
        llm_raw_json=llm_raw_json,
        rule_hits_json=rule_hits_json,
    )
    session.add(
        AuditLogModel(
            ticket_id=ticket.ticket_id,
            action=action,
            from_status=(before or {}).get("status"),
            to_status=ticket.status.value,
            before_json=before,
            after_json=after,
            operator_id=actor.user_id,
            operator_role=actor.role.value,
            note=note,
            event_id=event_id,
            llm_raw_json=llm_raw_json,
            rule_hits_json=rule_hits_json,
            seq_no=seq_no,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
    )
    ticket.audit_seq = seq_no
    ticket.audit_head_hash = entry_hash
    # 头指针与工单同事务推进：删除尾部审计行会留下不匹配，验证即可发现
    result = cast(
        "CursorResult[Any]",
        await session.execute(
            update(TicketModel)
            .where(
                TicketModel.ticket_id == ticket.ticket_id,
                TicketModel.audit_seq == expected_seq,
            )
            .values(audit_seq=seq_no, audit_head_hash=entry_hash)
            .execution_options(synchronize_session="fetch")
        ),
    )
    if result.rowcount == 0:
        from app.domain.exceptions import OptimisticLockException

        raise OptimisticLockException(
            f"审计链头指针并发冲突（期望 seq={expected_seq}），请重试"
        )


async def verify_audit_chain(session: AsyncSession, ticket_id: str) -> dict[str, Any]:
    """重算整条哈希链，并和工单头指针比对。返回可直接给管理端的结构化结果。"""
    rows = list(
        (
            await session.scalars(
                select(AuditLogModel)
                .where(AuditLogModel.ticket_id == ticket_id)
                .order_by(AuditLogModel.seq_no, AuditLogModel.id)
            )
        ).all()
    )
    ticket_row = await session.get(TicketModel, ticket_id)
    expected_head = ticket_row.audit_head_hash if ticket_row else AUDIT_GENESIS_HASH
    expected_seq = int(ticket_row.audit_seq or 0) if ticket_row else 0

    prev = AUDIT_GENESIS_HASH
    broken_at: int | None = None
    for index, row in enumerate(rows, start=1):
        actual = compute_entry_hash(
            seq_no=int(row.seq_no or 0),
            prev_hash=row.prev_hash or AUDIT_GENESIS_HASH,
            ticket_id=row.ticket_id,
            action=row.action,
            from_status=row.from_status,
            to_status=row.to_status,
            before_json=row.before_json,
            after_json=row.after_json,
            operator_id=row.operator_id,
            operator_role=row.operator_role,
            note=row.note,
            event_id=row.event_id,
            llm_raw_json=row.llm_raw_json,
            rule_hits_json=row.rule_hits_json,
        )
        if (int(row.seq_no or 0) != index or row.prev_hash != prev
                or row.entry_hash != actual):
            broken_at = index
            break
        prev = actual

    valid = (
        broken_at is None
        and len(rows) == expected_seq
        and prev == expected_head
    )
    return {
        "ticket_id": ticket_id,
        "valid": valid,
        "entries": len(rows),
        "expected_entries": expected_seq,
        "broken_at": broken_at,
        "reason": (
            None if valid
            else "hash_mismatch" if broken_at is not None
            else "truncated_tail" if len(rows) != expected_seq
            else "head_mismatch"
        ),
    }
