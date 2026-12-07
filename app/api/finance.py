"""财务端路由：资金流水/对账差异/悬单处置/审计日志（docs/03 §7.1）"""
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.api.schemas import Ok
from app.core.config import get_settings
from app.core.time import utc_now
from app.domain.actor import Actor
from app.domain.enums import (
    LifecycleStatus,
    OperatorRole,
    TicketFundStatus,
    TicketStatus,
)
from app.infrastructure.audit import record_audit
from app.infrastructure.db import get_session
from app.infrastructure.models import AuditLogModel, FundRecordModel, TicketModel
from app.infrastructure.repositories.ticket_repo import TicketRepository, to_domain
from app.modules.settlement.repository import SettlementRepository

router = APIRouter(prefix="/finance")
_finance_roles = require_roles(OperatorRole.FINANCE, OperatorRole.ADMIN)
# 写操作与只读审计分离：财务审计只读，悬单处置由管理员执行（双人/权限隔离）
_finance_write_roles = require_roles(OperatorRole.ADMIN)


@router.get("/fund-records", response_model=Ok)
async def fund_records(
    user: Annotated[Actor, Depends(_finance_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Ok:
    stmt = select(FundRecordModel)
    if cursor:
        stmt = stmt.where(FundRecordModel.fund_id < cursor)
    stmt = stmt.order_by(FundRecordModel.fund_id.desc()).limit(limit + 1)
    rows = list((await session.scalars(stmt)).all())
    has_more = len(rows) > limit
    items = [
        {
            "fund_id": r.fund_id,
            "ticket_id": r.ticket_id,
            "appeal_seq": r.appeal_seq,
            "amount": str(r.amount),
            "status": r.status,
            "retry_count": r.retry_count,
            "paid_at": r.paid_at.isoformat() if r.paid_at else None,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows[:limit]
    ]
    return Ok(data={"items": items, "next_cursor": items[-1]["fund_id"] if has_more and items else None})


@router.get("/reconcile", response_model=Ok)
async def reconcile_report(
    user: Annotated[Actor, Depends(_finance_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """对账差异清单：资金悬单（FUND_FAILED）+ 超时未回调（FUNDING 超 N 小时）"""
    settings = get_settings().fund
    deadline = utc_now() - timedelta(hours=settings.funding_timeout_hours)
    deadline_naive = deadline.replace(tzinfo=None)

    suspend = list(
        await session.scalars(
            select(TicketModel).where(
                TicketModel.lifecycle == LifecycleStatus.EXECUTING.value,
                TicketModel.fund_state == TicketFundStatus.FAILED.value,
            )
        )
    )
    overdue = list(
        await session.scalars(
            select(TicketModel).where(
                TicketModel.lifecycle == LifecycleStatus.EXECUTING.value,
                TicketModel.fund_state == TicketFundStatus.PENDING.value,
                TicketModel.updated_at < deadline_naive,
            )
        )
    )
    return Ok(
        data={
            "suspend_tickets": [
                {"ticket_id": t.ticket_id, "amount": str(t.approve_amount), "status": t.status}
                for t in suspend
            ],
            "overdue_funding": [
                {"ticket_id": t.ticket_id, "amount": str(t.approve_amount),
                 "updated_at": t.updated_at.isoformat()}
                for t in overdue
            ],
        }
    )


@router.post("/tickets/{ticket_id}/retry", response_model=Ok)
async def retry_fund(
    ticket_id: str,
    user: Annotated[Actor, Depends(_finance_write_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """悬单重试：FUND_FAILED → FUNDING，用同一 fund_id 幂等重发（资金侧按 fund_id 去重）"""
    from app.modules.fund.client import get_fund_client
    from app.modules.settlement.repository import SettlementRepository

    model = await session.get(TicketModel, ticket_id)
    if model is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    if model.status != TicketStatus.FUND_FAILED.value:
        raise HTTPException(status_code=400, detail=f"仅 FUND_FAILED 可重试，当前 {model.status}")
    fund = await session.scalar(
        select(FundRecordModel)
        .where(FundRecordModel.ticket_id == ticket_id)
        .order_by(FundRecordModel.created_at.desc())
    )
    if fund is None:
        raise HTTPException(status_code=400, detail="资金流水不存在")
    if fund.retry_count >= get_settings().fund.payout_max_retry:
        raise HTTPException(status_code=409, detail="出款重试次数已耗尽，请人工关闭后重新审批")
    reservation = await SettlementRepository().active_reservation(
        session, ticket_id, model.appeal_count or 0, fund.amount
    )
    if reservation.fund_id != fund.fund_id:
        raise HTTPException(status_code=409, detail="资金授权与流水不匹配，禁止重试")

    ticket = to_domain(model)
    before = ticket.snapshot()
    ticket.transition(TicketStatus.FUNDING, user.user_id, user.role)
    await TicketRepository().persist(session, ticket)
    await record_audit(
        session, ticket, "FUND_RETRY", Actor(user.user_id, user.role),
        before=before, note="财务人工重试悬单",
    )
    await session.flush()

    await get_fund_client().payout(
        fund.fund_id,
        fund.order_id,
        fund.amount,
        f"{get_settings().fund.callback_base_url}/api/v1/callback/fund",
    )
    fund.retry_count += 1
    fund.status = "PROCESSING"
    await session.flush()
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"ticket_id": ticket_id, "fund_id": fund.fund_id, "status": "PROCESSING"})


@router.post("/tickets/{ticket_id}/close", response_model=Ok)
async def close_suspend_ticket(
    ticket_id: str,
    user: Annotated[Actor, Depends(_finance_write_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    reason: Annotated[str | None, Query(max_length=200)] = None,
) -> Ok:
    """人工关闭悬单：FUND_FAILED → CLOSED（审计留痕，不再自动重试）"""
    model = await session.get(TicketModel, ticket_id)
    if model is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    ticket = to_domain(model)
    if ticket.status != TicketStatus.FUND_FAILED:
        raise HTTPException(status_code=400, detail=f"仅 FUND_FAILED 可关闭，当前 {ticket.status.value}")
    before = ticket.snapshot()
    ticket.transition(TicketStatus.MANUAL_CLOSED, user.user_id, user.role)
    await TicketRepository().persist(session, ticket)
    await SettlementRepository().release(
        session, ticket_id, model.appeal_count or 0, reason="悬单人工关闭，释放资金预占"
    )
    await record_audit(
        session, ticket, "FUND_CLOSED", Actor(user.user_id, user.role),
        before=before, note=reason or "财务人工关闭悬单",
    )
    await session.flush()
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"ticket_id": ticket_id, "status": ticket.status.value})


@router.get("/audit-logs", response_model=Ok)
async def audit_logs(
    user: Annotated[Actor, Depends(_finance_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    ticket_id: Annotated[str, Query(min_length=8, max_length=32)],
) -> Ok:
    rows = list(
        await session.scalars(
            select(AuditLogModel)
            .where(AuditLogModel.ticket_id == ticket_id)
            .order_by(AuditLogModel.id)
        )
    )
    return Ok(
        data={
            "ticket_id": ticket_id,
            "trail": [
                {
                    "action": a.action,
                    "from_status": a.from_status,
                    "to_status": a.to_status,
                    "operator_id": a.operator_id,
                    "operator_role": a.operator_role,
                    "note": a.note,
                    "created_at": a.created_at.isoformat(),
                }
                for a in rows
            ],
        }
    )
