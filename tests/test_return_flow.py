"""退货履约闭环：寄回 → 签收 → 才打款（钱货两清）。

覆盖两条路径：
1. 签收通过 → 转资金执行，并发出「退货签收」与「审批通过」事件；
2. 拒收 → 释放审批额度并回到人工重判，绝不自动打款。
"""
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.actor import Actor
from app.domain.enums import OperatorRole, TicketStatus
from app.domain.exceptions import BusinessRuleViolation
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fulfillment.returns import RECEIVED, SHIPPED, ReturnService
from tests.conftest import outbox_events

TID = "AS20261203RET0001"
CS = Actor("cs_01", OperatorRole.CS)


async def _seed_return_pending(session) -> None:
    ticket = Ticket(
        ticket_id=TID,
        apply_no=f"AP_{TID}",
        order_id="ORD-9001",
        buyer_id="buyer_1",
        claim_type="REFUND",
        claim_amount=Decimal("59.90"),
        status_in=TicketStatus.RETURN_PENDING,
        approve_amount=Decimal("59.90"),
        final_result="APPROVE",
        trace_id="tr1",
        version=3,
        created_at=datetime.now(UTC).replace(tzinfo=None),
        updated_at=datetime.now(UTC).replace(tzinfo=None),
    )
    await TicketRepository().add(session, ticket)
    await session.flush()
    await ReturnService(session).ensure_pending(ticket, reason="裁决通过退货退款")
    await session.commit()


async def test_return_flow_accept_then_fund(session):
    await _seed_return_pending(session)
    svc = ReturnService(session)

    # 未寄回就签收：拒绝（防止「没收到货就退款」）
    with pytest.raises(BusinessRuleViolation):
        await svc.confirm_received(TID, CS, accepted=True, note="直接签收")

    await svc.submit_tracking(TID, CS, "顺丰", "SF123456789")
    row = await svc.get(TID, 0)
    assert row is not None and row.status == SHIPPED

    ticket = await svc.confirm_received(TID, CS, accepted=True, note="外观完好，可退款")
    assert ticket.status == TicketStatus.FUNDING
    assert (await svc.get(TID, 0)).status == RECEIVED

    events = [e.event_type.value for e in await outbox_events(session)]
    assert "ticket.return_received" in events
    assert "ticket.approved" in events  # 签收通过才触发资金执行

    # 已核验完成：重复签收被拒绝（幂等保护）
    with pytest.raises(BusinessRuleViolation):
        await svc.confirm_received(TID, CS, accepted=True, note="重复签收")


async def test_return_flow_reject_goes_back_to_review(session):
    await _seed_return_pending(session)
    svc = ReturnService(session)
    await svc.submit_tracking(TID, CS, "中通", "ZTO987654321")

    ticket = await svc.confirm_received(TID, CS, accepted=False, note="退回商品与订单不符")
    assert ticket.status == TicketStatus.PENDING_REVIEW  # 回人工重判，不自动打款

    events = [e.event_type.value for e in await outbox_events(session)]
    assert "ticket.approved" not in events  # 拒收不得触发打款


async def test_released_reservation_can_be_reauthorized(session):
    """退货被拒会释放额度；人工重判再次裁决必须能重新预占，否则永远无法再打款。"""
    from app.modules.settlement.repository import SettlementRepository

    repo = SettlementRepository()
    common = dict(
        ticket_id=TID, round_no=0, order_id="ORD-9001", buyer_id="buyer_1",
        amount=Decimal("59.90"), paid_amount=Decimal("59.90"), daily_max=Decimal("300"),
    )
    first = await repo.reserve(session, **common)
    assert first.status == "RESERVED"

    await repo.release(session, TID, 0, "退货被拒")
    assert (await repo.get_reservation(session, TID, 0)).status == "RELEASED"

    again = await repo.reserve(session, **common)
    assert again.status == "RESERVED"
    assert await repo.active_reservation(session, TID, 0, Decimal("59.90")) is not None
