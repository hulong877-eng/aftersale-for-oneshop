"""申诉闭环测试：状态校验/频次管控/超限升级专家（docs/03 模块2 验收）"""
import pytest

from app.application.ticket_service import TicketService
from app.domain.actor import Actor
from app.domain.enums import ClaimType, EventType, OperatorRole, TicketStatus
from app.domain.exceptions import BusinessRuleViolation
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.risk.user_risk_repo import UserRiskRepository
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


BUYER = Actor(user_id="buyer_1", role=OperatorRole.BUYER)


async def setup_closed_ticket(session, status=TicketStatus.REJECTED_CLOSED, appeals=0) -> str:
    t = Ticket(
        ticket_id="AS20261201APL0001",
        apply_no="AP_APL_1",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
        status_in=status,
        appeal_count=appeals,
        version=3,
    )
    await TicketRepository().add(session, t)
    await session.commit()
    return t.ticket_id


async def test_appeal_reopens_to_review(session):
    pub = FakePublisher()
    tid = await setup_closed_ticket(session)
    svc = TicketService(session, pub)
    t = await svc.appeal(tid, BUYER, "对驳回结果不满意")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.appeal_count == 1
    assert t.assigned_cs_id is None
    assert [e.event_type for e in (await outbox_events(session))] == [EventType.TICKET_PENDING_REVIEW]


async def test_appeal_exceed_limit_escalates_to_expert(session):
    pub = FakePublisher()
    tid = await setup_closed_ticket(session, appeals=2)  # 阈值 2，第 3 次申诉超限
    svc = TicketService(session, pub)
    t = await svc.appeal(tid, BUYER, "再次申诉")
    assert t.status == TicketStatus.EXPERT_REVIEW
    assert t.appeal_count == 3
    risk = await UserRiskRepository().get(session, "buyer_1")
    assert "appeal_abuse" in (risk.tags or [])
    assert [e.event_type for e in (await outbox_events(session))] == [EventType.TICKET_APPEALED]


async def test_appeal_on_open_ticket_rejected(session):
    pub = FakePublisher()
    tid = await setup_closed_ticket(session, status=TicketStatus.PROCESSING)
    svc = TicketService(session, pub)
    with pytest.raises(BusinessRuleViolation):
        await svc.appeal(tid, BUYER, "不该能申诉")


async def test_appeal_other_buyer_forbidden(session):
    pub = FakePublisher()
    tid = await setup_closed_ticket(session)
    svc = TicketService(session, pub)
    other = Actor(user_id="buyer_evil", role=OperatorRole.BUYER)
    from app.domain.exceptions import ForbiddenException

    with pytest.raises(ForbiddenException):
        await svc.appeal(tid, other, "越权申诉")
