"""风控服务测试：硬规则矩阵 + 决策落地（docs/03 模块5 验收）"""
from datetime import UTC, datetime
from decimal import Decimal

from app.domain.enums import (
    ClaimType,
    EventType,
    OperatorRole,
    RecommendAction,
    RiskLevel,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.risk.service import RiskService
from app.modules.risk.user_risk_repo import UserRiskRepository
from tests.conftest import outbox_events, seed_reservation


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


async def setup_processing_ticket(
    session,
    *,
    buyer_id="buyer_1",
    claim_amount=59.9,
    recommend=RecommendAction.APPROVE,
    recommend_amount=59.9,
    blacklisted=False,
    paid_amount=59.9,
    today_payout=0.0,
) -> str:
    repo = TicketRepository()
    ticket_id = "AS20261201CASE0001"
    t = Ticket(
        ticket_id=ticket_id,
        apply_no="AP_RISK_1",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id=buyer_id,
        claim_type=ClaimType.REFUND,
        claim_amount=claim_amount,
        trace_id="tr1",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.recommend_result = recommend
    await repo.add(session, t)
    await OrderSnapshotRepository().add(
        session,
        t.ticket_id,
        {"order_id": "ORD-1001", "paid_amount": paid_amount},
        {"buyer_id": buyer_id, "blacklisted": blacklisted},
        {"passed": True},
    )
    if today_payout:
        await seed_reservation(
            session,
            ticket_id=ticket_id,
            order_id="ORD-SETTLED",
            buyer_id=buyer_id,
            amount=today_payout,
            status="CONFIRMED",
            paid_amount=1000.0,
        )
    await session.commit()
    return t.ticket_id


def make_event(ticket_id: str, recommend_amount=59.9) -> DomainEvent:
    return DomainEvent(
        EventType.AI_JUDGE_FINISHED,
        ticket_id,
        payload={"recommend_amount": str(recommend_amount)},
        occurred_at=datetime.now(UTC),
    )


async def run(session, pub, recommend_amount=59.9):
    await RiskService(session, pub).evaluate(make_event("AS20261201CASE0001", recommend_amount))


async def test_low_risk_approve_auto_funding(session):
    pub = FakePublisher()
    await setup_processing_ticket(session)
    await run(session, pub)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.FUNDING
    assert t.risk_level == RiskLevel.LOW
    assert t.approve_amount == Decimal("59.9")
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_APPROVED]


async def test_single_amount_threshold_forces_review(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, recommend_amount=150.0)
    await run(session, pub, recommend_amount=150.0)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.risk_level == RiskLevel.HIGH
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_PENDING_REVIEW]


async def test_overpaid_recommendation_forces_review(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, recommend_amount=80.0, paid_amount=59.9)
    await run(session, pub, recommend_amount=80.0)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.risk_level == RiskLevel.HIGH


async def test_blacklist_auto_reject(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, blacklisted=True)
    await run(session, pub)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.REJECTED_CLOSED
    assert t.risk_level == RiskLevel.BLOCK
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_REJECTED]


async def test_daily_limit_forces_review(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, today_payout=250.0, recommend_amount=60.0)
    await run(session, pub, recommend_amount=60.0)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.risk_level == RiskLevel.HIGH  # 250 + 60 > 300


async def test_llm_reject_no_hits_auto_reject(session):
    """小额（≤ auto_reject_max）自动驳回仍允许；大额驳回走人工（见下一个用例）"""
    pub = FakePublisher()
    await setup_processing_ticket(
        session, recommend=RecommendAction.REJECT, recommend_amount=0, claim_amount=30.0
    )
    await run(session, pub, recommend_amount=0)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.REJECTED_CLOSED
    assert t.risk_level == RiskLevel.LOW


async def test_llm_reject_large_amount_forces_review(session):
    """「LLM 只是推荐」护栏：大额自动驳回必须人工复核，避免误杀买家"""
    pub = FakePublisher()
    await setup_processing_ticket(
        session, recommend=RecommendAction.REJECT, recommend_amount=0, claim_amount=80.0
    )
    await run(session, pub, recommend_amount=0)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_PENDING_REVIEW]


async def test_complex_route_forces_review(session):
    """复杂纠纷单（Agent 建议）不自动放行/自动驳回，一律人工"""
    pub = FakePublisher()
    await setup_processing_ticket(session)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    t.route = "COMPLEX"
    t.touch()
    await TicketRepository().persist(session, t)
    await session.commit()
    await run(session, pub)
    ticket = await TicketRepository().get(session, "AS20261201CASE0001")
    assert ticket.status == TicketStatus.PENDING_REVIEW


async def test_llm_review_forces_manual(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, recommend=RecommendAction.REVIEW)
    await run(session, pub)
    t = await TicketRepository().get(session, "AS20261201CASE0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.risk_level == RiskLevel.MEDIUM


async def test_rule_hits_audited_and_risk_profile_updated(session):
    pub = FakePublisher()
    await setup_processing_ticket(session, recommend_amount=150.0)
    await run(session, pub, recommend_amount=150.0)

    from sqlalchemy import select

    from app.infrastructure.models import AuditLogModel

    audit = await session.scalar(
        select(AuditLogModel).where(AuditLogModel.action == "RISK_EVALUATED")
    )
    assert audit is not None
    codes = [h["code"] for h in (audit.rule_hits_json or [])]
    assert "R1_NEEDS_SUPERVISOR" in codes  # R1 现在是「需主管审批」而不是硬拒绝
    assert "R2_OVER_PAID" in codes  # 150 > 59.9 双命中

    risk = await UserRiskRepository().get(session, "buyer_1")
    assert risk is not None
    assert risk.risk_level == RiskLevel.HIGH.value
    assert risk.total_appeal_count == 1
