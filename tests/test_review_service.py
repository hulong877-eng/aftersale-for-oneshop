"""人工复核服务测试：领取/权限/复核动作/金额管控/打标（docs/03 模块6 验收）"""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.domain.actor import Actor
from app.domain.enums import ClaimType, EventType, OperatorRole, RiskLevel, TicketStatus
from app.domain.exceptions import BusinessRuleViolation, ForbiddenException, PayoutGuardRejected
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import SampleLabelModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.review.service import ReviewService
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)


def cs(name: str) -> Actor:
    return Actor(user_id=name, role=OperatorRole.CS)


def risk(name: str) -> Actor:
    return Actor(user_id=name, role=OperatorRole.RISK)


def admin(name: str) -> Actor:
    return Actor(user_id=name, role=OperatorRole.ADMIN)


async def setup_reviewable(
    session,
    *,
    ticket_id="AS20261201REV00001",
    status=TicketStatus.PENDING_REVIEW,
    claim_amount=59.9,
    risk_level=RiskLevel.HIGH,
) -> str:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=claim_amount,
        trace_id="tr1",
        status_in=status,
        risk_level=risk_level,
        version=3,
    )
    await TicketRepository().add(session, t)
    await session.flush()  # MySQL 强制外键：先落工单行，再加快照/证据（SQLite 不查所以此前未暴露）
    await OrderSnapshotRepository().add(
        session,
        t.ticket_id,
        {"order_id": t.order_id, "paid_amount": 200.0},
        {"buyer_id": t.buyer_id, "blacklisted": False},
        {"passed": True},
    )
    await session.commit()
    return t.ticket_id


async def test_claim_and_permission(session):
    pub = FakePublisher()
    tid = await setup_reviewable(session)
    svc = ReviewService(session, pub)

    t = await svc.claim(tid, cs("cs_01"))
    assert t.assigned_cs_id == "cs_01"

    # 他人重复领取 → 冲突
    with pytest.raises(BusinessRuleViolation):
        await svc.claim(tid, cs("cs_02"))

    # 未分配的客服无权复核
    with pytest.raises(ForbiddenException):
        await svc.review(tid, cs("cs_02"), "reject", None, None, None)


async def test_review_approve_by_assignee(session):
    pub = FakePublisher()
    tid = await setup_reviewable(session)
    svc = ReviewService(session, pub)
    await svc.claim(tid, cs("cs_01"))
    t = await svc.review(tid, cs("cs_01"), "approve", Decimal("50.00"), "部分补偿", ["llm_misjudge"])
    assert t.status == TicketStatus.FUNDING
    assert t.approve_amount == 50.0
    assert t.final_result.value == "APPROVE"
    assert [e.event_type for e in (await outbox_events(session)) if e.event_type == EventType.TICKET_APPROVED]

    labels = list(await session.scalars(select(SampleLabelModel)))
    assert len(labels) == 1 and labels[0].label_type == "llm_misjudge"


async def test_review_reject_and_upgrade(session):
    pub = FakePublisher()
    tid = await setup_reviewable(session)
    svc = ReviewService(session, pub)
    await svc.claim(tid, cs("cs_01"))
    t = await svc.review(tid, cs("cs_01"), "reject", None, "证据不足", None)
    assert t.status == TicketStatus.REJECTED_CLOSED

    tid2 = await setup_reviewable(session, ticket_id="AS20261201REV00002")
    await svc.claim(tid2, cs("cs_01"))
    t2 = await svc.review(tid2, cs("cs_01"), "upgrade", None, "需要专家判断", None)
    assert t2.status == TicketStatus.EXPERT_REVIEW


async def test_over_limit_escalates_instead_of_rejecting(session):
    """超出客服单笔权限时：升级主管（允许全退），而不是拒绝退款"""
    tid = await setup_reviewable(session, claim_amount=150.0)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    t = await svc.review(tid, cs("cs_01"), "approve", Decimal("150.00"), "同意全额退款", None)
    assert t.status is TicketStatus.EXPERT_REVIEW, "应转主管审批，而不是报错"

    # 主管（风控）可以批，且不受客服单笔限额约束
    t2 = await svc.review(tid, risk("risk_01"), "approve", Decimal("150.00"), "专家复核同意全额", None)
    assert t2.status is not TicketStatus.PENDING_REVIEW


async def test_review_non_reviewable_state_rejected(session):
    pub = FakePublisher()
    tid = await setup_reviewable(session, status=TicketStatus.FUNDING)
    svc = ReviewService(session, pub)
    with pytest.raises(BusinessRuleViolation):
        await svc.review(tid, risk("risk_01"), "reject", None, None, None)


async def test_aggregate_contains_full_chain(session):
    pub = FakePublisher()
    tid = await setup_reviewable(session)
    svc = ReviewService(session, pub)
    await svc.claim(tid, cs("cs_01"))
    detail = await svc.aggregate(tid, cs("cs_01"))
    assert detail["ticket"].ticket_id == tid
    assert "audit_trail" in detail


async def test_cs_cannot_bypass_limit_by_discounting(session):
    """诉求超客服额度时，降额不能绕过审批（19 元放行 199 单是漏洞）"""
    tid = await setup_reviewable(session, claim_amount=199.0)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    with pytest.raises(BusinessRuleViolation):
        await svc.review(tid, cs("cs_01"), "approve", Decimal("19.00"), "降到 19 试试", None)


async def test_cs_cannot_approve_expert_ticket(session):
    """升级到主管的单，客服只读"""
    tid = await setup_reviewable(session, claim_amount=50.0)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    await svc.review(tid, cs("cs_01"), "upgrade", None, "需要专家判断", None)
    with pytest.raises(ForbiddenException):
        await svc.review(tid, cs("cs_01"), "approve", Decimal("50.00"), "客服想自己批", None)


async def test_discount_over_30_percent_needs_reason(session):
    """降额超过 30% 必须写清理由，否则拒绝"""
    tid = await setup_reviewable(session, claim_amount=100.0)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    with pytest.raises(BusinessRuleViolation):
        await svc.review(tid, cs("cs_01"), "approve", Decimal("50.00"), "少了点", None)
    t = await svc.review(tid, cs("cs_01"), "approve", Decimal("50.00"), "商品有使用痕迹，折旧 50 元", None)
    assert t.status is not TicketStatus.PENDING_REVIEW


async def test_admin_can_approve_over_cs_limit(session):
    """主管可以批准超出客服权限的金额（199 全退是业务常态，不应被系统禁止）"""
    tid = await setup_reviewable(session, claim_amount=199.0)
    svc = ReviewService(session, FakePublisher())
    t = await svc.review(tid, admin("admin_01"), "approve", Decimal("199.00"), "主管复核同意全额退款", None)
    assert t.status is not TicketStatus.PENDING_REVIEW


async def test_payout_above_order_paid_is_still_rejected(session):
    """真正的硬边界：不能超过订单实付（防多退）"""
    tid = await setup_reviewable(session, claim_amount=260.0)
    svc = ReviewService(session, FakePublisher())
    with pytest.raises(PayoutGuardRejected):
        await svc.review(tid, admin("admin_01"), "approve", Decimal("260.00"), "主管想多退", None)


async def test_discount_below_half_requires_supervisor(session):
    """199 降到 19 这种"改判级"降额，写理由也不行，必须主管"""
    tid = await setup_reviewable(session, claim_amount=199.0)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    with pytest.raises(BusinessRuleViolation):
        await svc.review(tid, cs("cs_01"), "approve", Decimal("19.00"), "客户同意只退 19 元，剩余视为折旧", None)


async def test_closed_ticket_rejects_any_verdict(session):
    """终态互斥：已关单的工单，任何审批动作都要被拒绝（不依赖前端禁用按钮）"""
    tid = await setup_reviewable(session, claim_amount=59.9)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    await svc.review(tid, cs("cs_01"), "reject", None, "证据不足", None)  # 关单
    with pytest.raises(BusinessRuleViolation):
        await svc.review(tid, cs("cs_01"), "approve", Decimal("10.00"), "想再批一次", None)


async def test_large_amount_marks_high_risk(session):
    """大额审批自动打高危标记（来源可追溯）"""
    from sqlalchemy import select

    from app.core.config import get_settings
    from app.infrastructure.models import TicketModel

    object.__setattr__(get_settings().risk, "high_risk_amount", 100.0)  # 测试用低阈值
    tid = await setup_reviewable(session, claim_amount=199.0)
    svc = ReviewService(session, FakePublisher())
    await svc.review(tid, admin("admin_01"), "approve", Decimal("199.00"), "主管复核同意全额", None)
    row = await session.scalar(select(TicketModel).where(TicketModel.ticket_id == tid))
    assert row.is_high_risk == 1
    assert row.risk_source == "LARGE_AMOUNT"


async def test_expert_flag_action(session):
    """主管可标记待专家，不改变裁决结论"""
    from sqlalchemy import select

    from app.infrastructure.models import TicketModel

    tid = await setup_reviewable(session, claim_amount=59.9)
    svc = ReviewService(session, FakePublisher())
    await svc.claim(tid, cs("cs_01"))
    await svc.review(tid, admin("admin_01"), "expert", None, "疑难争议，请资深复核", None)
    row = await session.scalar(select(TicketModel).where(TicketModel.ticket_id == tid))
    assert row.expert_flag == 1
