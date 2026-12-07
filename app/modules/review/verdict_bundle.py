"""裁决快照包：裁决那一刻固化全部卷宗（不可修改），复审/申诉新增记录不覆盖旧包。

包内容：用户诉求、证据清单、订单快照、Agent 取证包、裁决结论（verdict_*）。
下游履约与复审只读此包 + verdict_* 结构化字段，不读用户自然语言。
"""
import logging
from datetime import UTC

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import (
    EvidenceModel,
    TicketAgentEvidenceModel,
    TicketRoundModel,
    TicketVerdictBundleModel,
)
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

log = logging.getLogger(__name__)


async def build_verdict_bundle(session: AsyncSession, ticket: Ticket) -> dict:
    snapshot = await OrderSnapshotRepository().get(session, ticket.ticket_id)
    evidences = list(
        await session.scalars(
            select(EvidenceModel)
            .where(EvidenceModel.ticket_id == ticket.ticket_id)
            .order_by(EvidenceModel.seq_no)
        )
    )
    agent = await session.get(
        TicketAgentEvidenceModel, (ticket.ticket_id, ticket.appeal_count or 0)
    )
    return {
        "ticket": {
            "ticket_id": ticket.ticket_id,
            "order_id": ticket.order_id,
            "claim_type": ticket.claim_type.value,
            "claim_amount": str(ticket.claim_amount),
            "subject": ticket.subject,
            "user_description": ticket.user_description,
            "expect_solution": ticket.expect_solution.value if ticket.expect_solution else None,
            "user_want_amount": str(ticket.user_want_amount) if ticket.user_want_amount is not None else None,
            "sku_id": ticket.sku_id,
            "sku_name": ticket.sku_name,
            "buy_time": ticket.buy_time.isoformat() if ticket.buy_time else None,
            "sign_time": ticket.sign_time.isoformat() if ticket.sign_time else None,
            "logistics_no": ticket.logistics_no,
            "is_manual_logistics": ticket.is_manual_logistics,
        },
        "evidence": [
            {
                "seq_no": e.seq_no,
                "type": e.type,
                "content": e.content,
                "file_urls": e.file_urls or [],
            }
            for e in evidences
        ],
        "order_snapshot": snapshot.order_json if snapshot else None,
        "agent_evidence_pack": agent.pack if agent else None,
        "verdict": {
            "verdict_solution": ticket.verdict_solution.value if ticket.verdict_solution else None,
            "verdict_by": ticket.verdict_by,
            "verdict_note": ticket.verdict_note,
            "verdict_at": ticket.verdict_at.isoformat() if ticket.verdict_at else None,
            "approve_amount": str(ticket.approve_amount),
            "freight_bear": ticket.freight_bear,
        },
        "bundled_at": utc_now().isoformat(),
    }


async def persist_verdict_bundle(session: AsyncSession, ticket: Ticket) -> None:
    bundle = await build_verdict_bundle(session, ticket)
    session.add(
        TicketVerdictBundleModel(
            ticket_id=ticket.ticket_id,
            round_no=ticket.appeal_count,
            bundle=bundle,
        )
    )


async def record_round(session: AsyncSession, ticket: Ticket) -> None:
    """裁决轮次落表：申诉重开 = 新增一轮，历史结论不覆盖（真相源）。

    幂等：同轮已存在则更新（升级后再裁决、重复裁决等场景不撞 uq_ticket_round_no）。
    """
    existing = await session.scalar(
        select(TicketRoundModel).where(
            TicketRoundModel.ticket_id == ticket.ticket_id,
            TicketRoundModel.round_no == ticket.appeal_count,
        )
    )
    if existing is not None:
        existing.verdict_solution = ticket.verdict_solution.value if ticket.verdict_solution else None
        existing.verdict_by = ticket.verdict_by
        existing.verdict_note = ticket.verdict_note
        existing.verdict_at = (
            ticket.verdict_at.astimezone(UTC).replace(tzinfo=None) if ticket.verdict_at else None
        )
        existing.approve_amount = ticket.approve_amount
        existing.fund_flow_id = ticket.fund_flow_id
        existing.freight_bear = ticket.freight_bear
        existing.final_result = ticket.final_result.value if ticket.final_result else None
        return
    session.add(
        TicketRoundModel(
            ticket_id=ticket.ticket_id,
            round_no=ticket.appeal_count,
            verdict_solution=ticket.verdict_solution.value if ticket.verdict_solution else None,
            verdict_by=ticket.verdict_by,
            verdict_note=ticket.verdict_note,
            verdict_at=ticket.verdict_at.astimezone(UTC).replace(tzinfo=None)
            if ticket.verdict_at
            else None,
            approve_amount=ticket.approve_amount,
            fund_flow_id=ticket.fund_flow_id,
            freight_bear=ticket.freight_bear,
            final_result=ticket.final_result.value if ticket.final_result else None,
        )
    )
