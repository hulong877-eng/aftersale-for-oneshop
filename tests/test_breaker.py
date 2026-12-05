"""熔断开关 + 超时升级测试（docs/03 §7 验收）"""
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.domain.enums import ClaimType, EventType, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.ops import breaker
from app.modules.ops.escalation import escalate_timeouts
from app.modules.risk.service import RiskService
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


async def setup_processing(session, ticket_id="AS20261201BRK0001", recommend="APPROVE", amount=10.0):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=amount,
        trace_id="tr1",
        status_in=TicketStatus.PROCESSING,
        recommend_result=recommend,
        version=2,
    )
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session, ticket_id, {"order_id": "ORD-1001", "paid_amount": 100.0},
        {"buyer_id": "buyer_1", "blacklisted": False}, {"passed": True},
    )
    await session.commit()


def event(ticket_id: str) -> DomainEvent:
    return DomainEvent(
        EventType.AI_JUDGE_FINISHED, ticket_id,
        payload={"recommend_amount": "10"},
        occurred_at=datetime.now(UTC),
    )


async def test_circuit_level2_forces_review(session):
    breaker.clear_cache()
    await breaker.set_level(session, 2)
    pub = FakePublisher()
    await setup_processing(session)
    await RiskService(session, pub).evaluate(event("AS20261201BRK0001"))
    t = await TicketRepository().get(session, "AS20261201BRK0001")
    assert t.status == TicketStatus.PENDING_REVIEW  # 自动赔付被关闭
    # 审计包含熔断规则命中
    audit = await session.scalar(
        select(AuditLogModel).where(AuditLogModel.action == "RISK_EVALUATED")
    )
    assert "R0_CIRCUIT" in [h["code"] for h in (audit.rule_hits_json or [])]
    await breaker.set_level(session, 0)
    breaker.clear_cache()


async def test_circuit_level3_rejects_creation(client, session_factory):
    breaker.clear_cache()
    from app.domain.enums import OperatorRole as R
    from app.infrastructure.security import create_access_token
    from app.modules.ops.breaker import set_level as setlvl

    async with session_factory() as s:
        await setlvl(s, 3)
    token = create_access_token("buyer_1", R.BUYER)
    headers = {"Authorization": f"Bearer {token}"}
    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": "AP_BRK_0001", "order_id": "ORD-1001",
            "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "10.00",
            "description": "测试", "evidence": [],
        },
        headers=headers,
    )
    assert resp.status_code == 503
    assert resp.json()["code"] == "CIRCUIT_OPEN"
    async with session_factory() as s:
        await setlvl(s, 0)
    breaker.clear_cache()


async def test_timeout_escalation(session):
    pub = FakePublisher()
    t = Ticket(
        ticket_id="AS20261201TMO0001",
        apply_no="AP_TMO_1",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=10.0,
        trace_id="tr1",
        status_in=TicketStatus.PENDING_REVIEW,
        expire_time=datetime.now(UTC) - timedelta(minutes=10),  # 已超时
        version=1,
    )
    await TicketRepository().add(session, t)
    await session.commit()

    n = await escalate_timeouts(session, pub)
    assert n == 1
    t2 = await TicketRepository().get(session, "AS20261201TMO0001")
    assert t2.status == TicketStatus.EXPERT_REVIEW
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_TIMEOUT_ESCALATED]
