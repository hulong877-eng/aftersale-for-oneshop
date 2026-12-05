"""根因修复回归测试：资金边界统一、补证据重判、SLA 与降级边界。"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.domain.actor import Actor
from app.domain.enums import (
    ClaimType,
    EventType,
    OperatorRole,
    RiskLevel,
    TicketStatus,
    VerdictSolution,
)
from app.domain.exceptions import (
    BusinessRuleViolation,
    ExternalDependencyException,
    PayoutGuardRejected,
)
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel, TicketModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.review.service import ReviewService
from app.modules.risk.rule_config_repo import RiskRuleRepository
from app.modules.settlement.guard import PayoutGuard
from tests.conftest import outbox_events, seed_reservation


class FakePublisher:
    async def publish(self, event, routing_key=None) -> None:
        return None


def _risk_actor() -> Actor:
    return Actor("risk_01", OperatorRole.RISK)


async def _seed_ticket(session, *, ticket_id: str, status: TicketStatus, amount: Decimal,
                       paid: Decimal, buyer_id: str = "buyer_1", order_id: str = "ORD-1") -> Ticket:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=order_id,
        buyer_id=buyer_id,
        claim_type=ClaimType.REFUND,
        claim_amount=amount,
        status_in=status,
        risk_level=RiskLevel.LOW,
        version=3,
    )
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session,
        ticket_id,
        {"order_id": order_id, "paid_amount": float(paid)},
        {"buyer_id": buyer_id, "blacklisted": False},
        {"passed": True},
    )
    return t


async def test_paid_ticket_cannot_be_paid_twice_after_appeal(session):
    from app.application.ticket_service import TicketService

    tid = "AS20261202ROOT0001"
    t = await _seed_ticket(
        session, ticket_id=tid, status=TicketStatus.SUCCESS_CLOSED,
        amount=Decimal("50"), paid=Decimal("50"), order_id="ORD-ROOT-1",
    )
    await seed_reservation(
        session, ticket_id=tid, order_id=t.order_id, buyer_id=t.buyer_id,
        amount=Decimal("50"), status="CONFIRMED", paid_amount=Decimal("50"),
    )
    await session.commit()

    reopened = await TicketService(session, FakePublisher()).appeal(
        tid, Actor("buyer_1", OperatorRole.BUYER), "已到账但仍要求二次补偿"
    )
    assert reopened.status == TicketStatus.PENDING_REVIEW
    assert reopened.appeal_count == 1

    with pytest.raises(PayoutGuardRejected):
        await ReviewService(session, FakePublisher()).submit_verdict(
            tid, _risk_actor(), VerdictSolution.APPROVE_REFUND_ONLY,
            "重复补偿", amount=Decimal("50"),
        )


async def test_manual_verdict_cannot_exceed_paid_amount(session):
    tid = "AS20261202ROOT0002"
    await _seed_ticket(
        session, ticket_id=tid, status=TicketStatus.PENDING_REVIEW,
        amount=Decimal("100"), paid=Decimal("10"), order_id="ORD-ROOT-2",
    )
    await session.commit()

    with pytest.raises(PayoutGuardRejected):
        await ReviewService(session, FakePublisher()).submit_verdict(
            tid, _risk_actor(), VerdictSolution.APPROVE_REFUND_ONLY,
            "人工越权超额", amount=Decimal("20"),
        )


async def test_daily_limit_counts_other_tickets_settled_amount(session):
    tid = "AS20261202ROOT0003"
    await _seed_ticket(
        session, ticket_id=tid, status=TicketStatus.PENDING_REVIEW,
        amount=Decimal("30"), paid=Decimal("100"), order_id="ORD-ROOT-3",
    )
    await seed_reservation(
        session, ticket_id="OTHER", order_id="ORD-SETTLED", buyer_id="buyer_1",
        amount=Decimal("280"), status="CONFIRMED", paid_amount=Decimal("1000"),
    )
    await session.commit()

    with pytest.raises(PayoutGuardRejected):
        await ReviewService(session, FakePublisher()).submit_verdict(
            tid, _risk_actor(), VerdictSolution.APPROVE_REFUND_ONLY,
            "日累计超限", amount=Decimal("30"),
        )


async def test_settlement_guard_rejects_blacklist_even_manual(session):
    tid = "AS20261202ROOT0004"
    await _seed_ticket(
        session, ticket_id=tid, status=TicketStatus.PENDING_REVIEW,
        amount=Decimal("10"), paid=Decimal("100"), order_id="ORD-ROOT-4",
    )
    snapshot = await OrderSnapshotRepository().get(session, tid)
    snapshot.user_json = {"buyer_id": "buyer_1", "blacklisted": True}
    await session.commit()

    guard = PayoutGuard(session)
    ticket = await TicketRepository().get(session, tid)
    hits = await guard.evaluate(ticket, Decimal("10"), channel="MANUAL", actor_role=OperatorRole.RISK)
    assert any(h.code == "R3_BLACKLIST" for h in hits)


async def test_red_line_rules_cannot_be_disabled(session):
    RiskRuleRepository.clear_cache()
    with pytest.raises(BusinessRuleViolation):
        await RiskRuleRepository().upsert(session, "R2_OVER_PAID", enabled=False)
    with pytest.raises(BusinessRuleViolation):
        await RiskRuleRepository().upsert(session, "R3_BLACKLIST", enabled=False)
    RiskRuleRepository.clear_cache()


async def test_strict_limiter_fails_closed_on_redis_outage():
    from app.infrastructure.rate_limit import Bucket, TokenBucketLimiter

    class BrokenStore:
        async def eval(self, *args):
            raise ConnectionError("down")

    limiter = TokenBucketLimiter(BrokenStore())  # type: ignore[arg-type]
    with pytest.raises(ExternalDependencyException):
        await limiter.allow("rate:strict", Bucket(1, 1), strict=True)


async def test_sla_alert_covers_funding_state(session):
    from app.modules.ops.escalation import escalate_timeouts

    tid = "AS20261202ROOT0005"
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        TicketModel(
            ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-ROOT-5", buyer_id="buyer_1",
            claim_type=ClaimType.REFUND.value, claim_amount=Decimal("10"), status=TicketStatus.FUNDING.value,
            risk_level=RiskLevel.LOW.value, approve_amount=Decimal("10"), final_result="APPROVE",
            trace_id="t1", version=1, created_at=now, updated_at=now,
            expire_time=now - timedelta(minutes=1),
        )
    )
    await session.commit()

    await escalate_timeouts(session, FakePublisher())  # type: ignore[arg-type]
    alert = await session.scalar(
        select(AuditLogModel).where(
            AuditLogModel.ticket_id == tid, AuditLogModel.action == "SLA_TIMEOUT_ALERT"
        )
    )
    assert alert is not None
    row = await session.get(TicketModel, tid)
    assert row.expire_time > now


async def test_evidence_resubmit_event_is_registered(session):
    from app.application.ticket_service import TicketService

    tid = "AS20261202ROOT0006"
    await _seed_ticket(
        session, ticket_id=tid, status=TicketStatus.PENDING_REVIEW,
        amount=Decimal("20"), paid=Decimal("20"), order_id="ORD-ROOT-6",
    )
    await session.commit()
    from app.application.commands import EvidenceItem
    from app.domain.enums import EvidenceType

    await TicketService(session, FakePublisher()).add_evidence(
        tid,
        Actor("buyer_1", OperatorRole.BUYER),
        [EvidenceItem(type=EvidenceType.TEXT, content="补充说明", file_urls=[])],
    )
    assert EventType.EVIDENCE_RESUBMITTED in [e.event_type for e in await outbox_events(session)]


async def test_daily_cap_holds_under_concurrent_reservations(session_factory):
    """并发授权不得突破当日上限：两笔 250 打在 300 的额度上，只能成功一笔。"""
    import asyncio

    from app.domain.exceptions import PayoutGuardRejected
    from app.infrastructure.db import unit_of_work_from
    from app.infrastructure.models import SettlementLedgerModel
    from app.modules.settlement.repository import (
        BUYER_DAY_SCOPE,
        SettlementRepository,
        buyer_day_key,
    )

    async def reserve(ticket_id: str, amount: str):
        async with unit_of_work_from(session_factory) as s:
            await SettlementRepository().reserve(
                s,
                ticket_id=ticket_id,
                round_no=0,
                order_id=f"ORD-CAP-{ticket_id}",
                buyer_id="buyer_concurrent",
                amount=Decimal(amount),
                paid_amount=Decimal("1000"),
                daily_max=Decimal("300"),
            )

    results = await asyncio.gather(
        reserve("AS-CAP-A", "250"), reserve("AS-CAP-B", "250"), return_exceptions=True
    )
    assert sum(r is None for r in results) == 1
    assert any(isinstance(r, PayoutGuardRejected) for r in results)

    async with session_factory() as s:
        row = await s.get(
            SettlementLedgerModel,
            (BUYER_DAY_SCOPE, buyer_day_key("buyer_concurrent")),
        )
    assert row is not None
    assert row.reserved_amount <= Decimal("300")
