"""客服端路由：待办/领取/聚合详情/复核/打标（docs/03 §7.1）"""
import dataclasses
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_publisher, require_roles
from app.api.schemas import (
    CcTodoItem,
    CcTodoResponse,
    LabelRequest,
    LogisticsWaiveRequest,
    Ok,
    ReturnCheckRequest,
    ReviewRequest,
    VerdictRequest,
)
from app.domain.actor import Actor
from app.domain.enums import ClaimType, OperatorRole, RiskLevel, TicketStatus
from app.domain.exceptions import BusinessRuleViolation
from app.infrastructure.db import get_session
from app.infrastructure.events import EventPublisher
from app.modules.review.service import ReviewService

router = APIRouter(prefix="/cs")
_cs_roles = require_roles(OperatorRole.CS, OperatorRole.RISK, OperatorRole.ADMIN)


@router.get("/todos", response_model=Ok)
async def todos(
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
    status: Annotated[TicketStatus | None, Query()] = None,
    risk_level: Annotated[RiskLevel | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Ok:
    svc = ReviewService(session, publisher)
    items, has_more = await svc.todos(user.user_id, user.role, status, risk_level, cursor, limit)
    resp = CcTodoResponse(
        items=[
            CcTodoItem(
                ticket_id=t.ticket_id,
                order_id=t.order_id,
                claim_type=ClaimType(t.claim_type),
                claim_amount=Decimal(str(t.claim_amount)),
                status=TicketStatus(t.status),
                risk_level=RiskLevel(t.risk_level),
                assigned_cs_id=t.assigned_cs_id,
                expire_time=t.expire_time,
                created_at=t.created_at,
                updated_at=t.updated_at,
            )
            for t in items
        ],
        next_cursor=items[-1].ticket_id if has_more and items else None,
    )
    return Ok(data=resp.model_dump(mode="json"))


@router.post("/tickets/{ticket_id}/assign", response_model=Ok)
async def assign(
    ticket_id: str,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = ReviewService(session, publisher)
    ticket = await svc.claim(ticket_id, user)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"ticket_id": ticket.ticket_id, "assigned_cs_id": ticket.assigned_cs_id})


@router.get("/tickets/{ticket_id}", response_model=Ok)
async def aggregate_detail(
    ticket_id: str,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = ReviewService(session, publisher)
    detail = await svc.aggregate(ticket_id, user)
    # dataclass 的 property 不参与 JSON 序列化：在 API 边界显式补 status，
    # 否则前端拿不到状态、会把裁决区误禁用。
    ticket = detail["ticket"]
    payload = dataclasses.asdict(ticket)
    payload["status"] = ticket.status.value
    detail["ticket"] = payload

    # 结构化售后申请（类型/是否收到/原因分组/退货件数/寄件方案）：
    # 卷宗不能只靠「期望方案/期望金额」这类已废弃字段判断责任归属。
    from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository

    req = await AfterSaleRequestRepository().get(session, ticket_id)
    detail["after_sale"] = (
        {
            "type": req.after_sale_type.value,
            "goods_received": req.goods_received,
            "reason": req.reason.value,
            "reason_label": req.reason_label,
            "fault_party": req.fault_party.value,
            "refund_amount": str(req.refund_amount),
            "return_quantity": req.return_quantity,
            "refund_channel": req.refund_channel,
            "shipping": req.shipment_payload(),
        }
        if req
        else None
    )
    # Agent 取证过程（只读展示：让客服看见「它查了什么、花了多久、为什么这么判」）
    from sqlalchemy import select as _select

    from app.infrastructure.models import AuditLogModel
    from app.infrastructure.repositories.agent_repo import AgentRunRepository

    run = await AgentRunRepository().get_by_ticket(session, ticket_id, ticket.appeal_count or 0)
    agent_block = None
    if run is not None:
        steps = await AgentRunRepository().steps(session, run.id)
        audit_row = await session.scalar(
            _select(AuditLogModel)
            .where(
                AuditLogModel.ticket_id == ticket_id,
                AuditLogModel.action.in_(("AI_JUDGED", "AGENT_SKIPPED")),
            )
            .order_by(AuditLogModel.id.desc())
            .limit(1)
        )
        agent_block = {
            "run": {
                "status": run.status,
                "step_count": run.step_count,
                "model": run.model,
                "prompt_version": run.prompt_version,
                "error": run.error,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            },
            "steps": [
                {
                    "step_no": s.step_no,
                    "tool": s.tool,
                    "ok": s.ok,
                    "latency_ms": s.latency_ms,
                    "error": s.error,
                }
                for s in steps
            ],
            "note": audit_row.note if audit_row else None,
            "verdict": audit_row.llm_raw_json if audit_row else None,
        }
    detail["agent"] = agent_block

    # 审批/裁决留痕：谁在什么时候、以什么理由批了这笔钱（主管复核与事后追溯都要看）
    trail_rows = list(
        await session.scalars(
            _select(AuditLogModel)
            .where(AuditLogModel.ticket_id == ticket_id)
            .order_by(AuditLogModel.seq_no.desc())
            .limit(30)
        )
    )
    # 高危/专家标记（托管列，实体不带，直接读模型）
    from app.infrastructure.models import TicketModel as _TM2

    row = await session.get(_TM2, ticket_id)
    detail["risk_flags"] = {
        "is_high_risk": bool(getattr(row, "is_high_risk", 0)),
        "risk_source": getattr(row, "risk_source", None),
        "expert_flag": bool(getattr(row, "expert_flag", 0)),
    }
    detail["audit_trail"] = [
        {
            "seq": row.seq_no,
            "action": row.action,
            "actor": row.operator_id,
            "role": row.operator_role,
            "note": row.note,
            "at": row.created_at.isoformat() if row.created_at else None,
            "approval": row.action
            in ("APPROVAL_ESCALATED", "VERDICT_SUBMITTED", "MANUAL_REVIEW", "APPEAL_ESCALATED"),
        }
        for row in trail_rows
    ]

    # 退货履约（仅退货退款）
    from app.modules.fulfillment.returns import ReturnService

    ret = await ReturnService(session).get(ticket_id, ticket.appeal_count or 0)
    detail["return_shipment"] = (
        {
            "status": ret.status,
            "carrier": ret.carrier,
            "tracking_no": ret.tracking_no,
            "check_note": ret.check_note,
        }
        if ret
        else None
    )
    return Ok(data=detail)


@router.post("/tickets/{ticket_id}/review", response_model=Ok)
async def review(
    ticket_id: str,
    payload: ReviewRequest,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = ReviewService(session, publisher)
    ticket = await svc.review(ticket_id, user, payload.action, payload.amount, payload.note, payload.labels)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(
        data={
            "ticket_id": ticket.ticket_id,
            "status": ticket.status.value,
            "approve_amount": str(ticket.approve_amount),
        }
    )


@router.post("/tickets/{ticket_id}/verdict", response_model=Ok)
async def submit_verdict(
    ticket_id: str,
    payload: VerdictRequest,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    """裁决提交：写 verdict_* + 生成裁决快照包 + 审计 + 状态流转（客服工作台唯一交互入口）"""
    svc = ReviewService(session, publisher)
    ticket = await svc.submit_verdict(
        ticket_id, user, payload.verdict_solution, payload.verdict_note,
        freight_bear=payload.freight_bear, amount=payload.amount, labels=payload.labels,
    )
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(
        data={
            "ticket_id": ticket.ticket_id,
            "status": ticket.status.value,
            "verdict_solution": ticket.verdict_solution.value if ticket.verdict_solution else None,
            "approve_amount": str(ticket.approve_amount),
            "freight_bear": ticket.freight_bear,
        }
    )


@router.post("/tickets/{ticket_id}/labels", response_model=Ok)
async def label(
    ticket_id: str,
    payload: LabelRequest,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = ReviewService(session, publisher)
    await svc.label(ticket_id, user, payload.label_type, payload.note)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"labeled": True})


@router.post("/tickets/{ticket_id}/return-check", response_model=Ok)
async def return_check(
    ticket_id: str,
    payload: ReturnCheckRequest,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """退货签收核验：通过 → 进入打款；拒收 → 释放额度回人工重判"""
    from app.modules.fulfillment.returns import ReturnService

    ticket = await ReturnService(session).confirm_received(
        ticket_id, user, payload.accepted, payload.note
    )
    await session.commit()
    return Ok(data={"ticket_id": ticket.ticket_id, "status": ticket.status.value})


@router.post("/tickets/{ticket_id}/logistics-waive", response_model=Ok)
async def logistics_waive(
    ticket_id: str,
    payload: LogisticsWaiveRequest,
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    """人工放行未完成的物流动作（如确认包裹丢失），放行后才允许关闭为退款成功"""
    from app.infrastructure.audit import record_audit
    from app.infrastructure.repositories.ticket_repo import TicketRepository
    from app.modules.fulfillment.logistics import LogisticsTaskService

    ticket = await TicketRepository().get_or_raise(session, ticket_id)
    before = ticket.snapshot()
    rows = await LogisticsTaskService(session).waive(
        ticket_id, payload.note, ticket.appeal_count or 0
    )
    if not rows:
        raise BusinessRuleViolation("没有待放行的物流动作")
    await record_audit(
        session, ticket, "LOGISTICS_WAIVED", user, before=before, note=payload.note
    )
    await session.commit()
    return Ok(data={"ticket_id": ticket_id, "waived": len(rows)})


@router.get("/high-risk", response_model=Ok)
async def high_risk_list(
    user: Annotated[Actor, Depends(_cs_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Ok:
    """高危复核清单：按标记筛选（数据仍在主表，不复制）"""
    from sqlalchemy import select as _select

    from app.infrastructure.models import TicketModel as _TM

    rows = list(
        await session.scalars(
            _select(_TM)
            .where(_TM.is_high_risk == 1)
            .order_by(_TM.updated_at.desc())
            .limit(limit)
        )
    )
    return Ok(
        data={
            "items": [
                {
                    "ticket_id": r.ticket_id,
                    "order_id": r.order_id,
                    "buyer_id": r.buyer_id,
                    "claim_amount": str(r.claim_amount),
                    "status": r.lifecycle,
                    "risk_source": r.risk_source,
                    "expert_flag": bool(r.expert_flag),
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
                for r in rows
            ]
        }
    )
