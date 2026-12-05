"""工单四层设计测试：用户诉求区 / 商品物流回填 / 裁决方案区 / 裁决快照包"""
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.domain.actor import Actor
from app.domain.enums import (
    ClaimType,
    FreightBear,
    OperatorRole,
    TicketStatus,
    VerdictSolution,
)
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import TicketModel, TicketVerdictBundleModel
from app.modules.risk.service import _auto_solution
from app.modules.verify.clients import OrderInfo
from app.modules.verify.service import VerifyService


class FakePublisher:
    def __init__(self) -> None:
        self.events = []

    async def publish(self, event, routing_key=None) -> None:
        self.events.append(event)


# ---------- 用户诉求区（受理） ----------

async def test_create_fills_user_request_fields(client, session):
    from tests.conftest import buyer_headers

    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": "AP_DESIGN_0001",
            "order_id": "ORD-1001",
            "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "89.00",
            "description": "收到保温杯外壳磕碰损坏",
            "subject": "收到保温杯外壳磕碰损坏",
            "expect_solution": "RETURN_REFUND",
            "user_want_amount": "89.00",
            "user_contact": "13812345678",
        },
        headers=buyer_headers("buyer_1"),
    )
    assert resp.status_code == 201
    ticket_id = resp.json()["data"]["ticket_id"]

    m = await session.get(TicketModel, ticket_id)
    assert m.user_description == "收到保温杯外壳磕碰损坏"
    assert m.subject.startswith("商品破损/包装问题")  # 标题由「原因 + 描述」派生
    # 结构化诉求落在子实体：类型/收货状态/原因/退款金额
    from app.domain.aftersale.reasons import AfterSaleReason, ReasonGroup
    from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository

    req = await AfterSaleRequestRepository().get(session, ticket_id)
    assert req is not None
    assert req.after_sale_type.value == "REFUND"
    assert req.goods_received is True
    assert req.reason is AfterSaleReason.DAMAGED
    assert req.fault_party is ReasonGroup.MERCHANT
    assert req.refund_amount == Decimal("89.00")
    assert m.user_contact == "138****5678"  # 脱敏
    assert m.source_channel == "FORM"


# ---------- 商品&物流回填（核验阶段） ----------

async def test_backfill_merchandise_from_order():
    svc = VerifyService(None, None, None, None)  # type: ignore[arg-type]
    t = Ticket(
        ticket_id="T1", apply_no="AP1", order_id="ORD-1001", buyer_id="buyer_1",
        claim_type=ClaimType.REFUND, claim_amount=89.0,
    )
    order = OrderInfo(
        order_id="ORD-1001", buyer_id="buyer_1", status="DELIVERED",
        paid_amount=89.0, created_at="2026-12-01T10:20:00+00:00",
        sku_id="SKU0086", sku_name="316不锈钢保温杯 500ml",
        sign_time="2026-12-02T09:15:00+00:00", logistics_no="SF1357924680",
    )
    svc._backfill_merchandise(t, order)
    assert t.sku_id == "SKU0086"
    assert t.sku_name == "316不锈钢保温杯 500ml"
    assert t.sign_time is not None
    assert t.logistics_no == "SF1357924680"
    assert t.is_manual_logistics is False


# ---------- 裁决方案区 + 裁决快照包（人工） ----------

async def seed_reviewable(session, ticket_id="AS20261202DSG0001"):
    session.add(
        TicketModel(
            ticket_id=ticket_id, apply_no=f"AP_{ticket_id}", order_id="ORD-1001",
            buyer_id="buyer_1", claim_type="REFUND", claim_amount=89.0,
            status=TicketStatus.PENDING_REVIEW.value, risk_level="LOW",
            subject="收到保温杯外壳磕碰损坏", user_description="磕碰损坏",
            expect_solution="RETURN_REFUND", user_want_amount=89.0,
            trace_id="tr1", version=3, created_at=datetime.now(UTC).replace(tzinfo=None),
            updated_at=datetime.now(UTC).replace(tzinfo=None),
        )
    )
    from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

    await OrderSnapshotRepository().add(
        session,
        ticket_id,
        {"order_id": "ORD-1001", "paid_amount": 89.0},
        {"buyer_id": "buyer_1", "blacklisted": False},
        {"passed": True},
    )
    await session.commit()


async def test_submit_verdict_writes_verdict_and_bundle(session):
    from app.modules.review.service import ReviewService

    await seed_reviewable(session)
    cs = Actor("cs_01", OperatorRole.RISK)  # 风控角色豁免分配校验
    svc = ReviewService(session, FakePublisher())
    ticket = await svc.submit_verdict(
        "AS20261202DSG0001", cs,
        VerdictSolution.APPROVE_RETURN_REFUND,
        "开箱举证有效，商品到货破损，同意退货退款",
        freight_bear=FreightBear.MERCHANT,
        amount=None,
    )
    # 退货退款：裁决后进入退货履约（等寄回/签收），签收通过才转资金执行
    assert ticket.status == TicketStatus.RETURN_PENDING
    from app.modules.fulfillment.returns import PENDING, ReturnService

    ret = await ReturnService(session).get("AS20261202DSG0001", 0)
    assert ret is not None and ret.status == PENDING
    assert ticket.verdict_solution == VerdictSolution.APPROVE_RETURN_REFUND
    assert ticket.verdict_by == "human_expert"
    assert ticket.freight_bear == "MERCHANT"
    assert ticket.verdict_note.startswith("开箱举证有效")

    bundle = await session.scalar(
        select(TicketVerdictBundleModel).where(
            TicketVerdictBundleModel.ticket_id == "AS20261202DSG0001"
        )
    )
    assert bundle is not None
    assert bundle.bundle["verdict"]["verdict_solution"] == "APPROVE_RETURN_REFUND"
    assert bundle.bundle["ticket"]["expect_solution"] == "RETURN_REFUND"


# ---------- 自动裁决方案映射（规则引擎） ----------

async def test_auto_solution_mapping():
    t = Ticket(
        ticket_id="T1", apply_no="AP1", order_id="ORD", buyer_id="b",
        claim_type=ClaimType.REFUND, claim_amount=10.0,
    )
    assert _auto_solution(t, "APPROVE") == VerdictSolution.APPROVE_REFUND_ONLY
    assert _auto_solution(t, "REJECT") == VerdictSolution.REJECT
    t2 = Ticket(
        ticket_id="T2", apply_no="AP2", order_id="ORD", buyer_id="b",
        claim_type=ClaimType.CONSULT, claim_amount=0.0,
    )
    assert _auto_solution(t2, "APPROVE") == VerdictSolution.CONSULT_ANSWER


async def test_rounds_accumulate_across_appeal(client, session_factory):
    """裁决轮次实体：申诉重开 = 新增一轮，历史结论保留、不互相覆盖"""
    from sqlalchemy import select

    from app.infrastructure.models import TicketModel, TicketRoundModel
    from tests.conftest import buyer_headers, seed_staff, staff_token

    await seed_staff(session_factory, "cs_10", OperatorRole.CS)
    now = datetime.now(UTC).replace(tzinfo=None)
    tid = "AS20261202RND0001"
    async with session_factory() as s:
        s.add(
            TicketModel(
                ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-6001", buyer_id="buyer_1",
                claim_type="REFUND", claim_amount=Decimal("30.00"), status="PENDING_REVIEW",
                risk_level="LOW", trace_id="t1", version=3, created_at=now, updated_at=now,
            )
        )
        from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

        await OrderSnapshotRepository().add(
            s,
            tid,
            {"order_id": "ORD-6001", "paid_amount": 30.0},
            {"buyer_id": "buyer_1", "blacklisted": False},
            {"passed": True},
        )
        await s.commit()

    headers = {"Authorization": f"Bearer {staff_token('cs_10', OperatorRole.CS)}"}
    await client.post(f"/api/v1/cs/tickets/{tid}/assign", headers=headers)
    r = await client.post(
        f"/api/v1/cs/tickets/{tid}/verdict",
        json={"verdict_solution": "REJECT", "verdict_note": "证据不足，第一轮驳回"},
        headers=headers,
    )
    assert r.status_code == 200, r.text

    # 买家申诉（重开）→ 重新裁决为第二轮
    r2 = await client.post(f"/api/v1/buyer/tickets/{tid}/appeals", json={"reason": "补充说明"}, headers=buyer_headers())
    assert r2.status_code == 200, r2.text
    await client.post(f"/api/v1/cs/tickets/{tid}/assign", headers=headers)  # 申诉重开会清空分配，需重新领取
    r3 = await client.post(
        f"/api/v1/cs/tickets/{tid}/verdict",
        json={"verdict_solution": "APPROVE_REFUND_ONLY", "verdict_note": "复核通过", "amount": "30.00"},
        headers=headers,
    )
    assert r3.status_code == 200, r3.text

    async with session_factory() as s:
        rounds = list(
            await s.scalars(
                select(TicketRoundModel).where(TicketRoundModel.ticket_id == tid).order_by(TicketRoundModel.round_no)
            )
        )
    assert [r.round_no for r in rounds] == [0, 1]
    assert rounds[0].verdict_solution == "REJECT"
    assert rounds[1].verdict_solution == "APPROVE_REFUND_ONLY"
