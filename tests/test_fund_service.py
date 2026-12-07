"""资金模块测试：发起幂等/回调验签幂等/收敛/对账（docs/03 模块7 验收）"""
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.domain.enums import ClaimType, EventType, OperatorRole, TicketStatus
from app.domain.events import DomainEvent
from app.domain.exceptions import BusinessRuleViolation
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import FundRecordModel, TicketModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fund.client import FundClient, PayoutStatus
from app.modules.fund.fund_repo import FundRepository
from app.modules.fund.reconcile import reconcile_once
from app.modules.fund.service import FundService
from app.modules.fund.signing import compute_sign
from app.modules.risk.user_risk_repo import UserRiskRepository
from tests.conftest import outbox_events, seed_reservation


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


class FakeFundClient(FundClient):
    """可编排的资金客户端：记录调用、模拟失败、配置查询结果"""

    def __init__(self) -> None:
        super().__init__()
        self.payout_calls: list[dict] = []
        self.query_status: str | None = None
        self.query_paid_at: str | None = None
        self.payout_fail = False

    async def payout(self, fund_id, order_id, amount, notify_url) -> None:
        self.payout_calls.append({"fund_id": fund_id, "amount": amount})
        if self.payout_fail:
            from app.domain.exceptions import ExternalDependencyException

            raise ExternalDependencyException("fund", "模拟资金系统不可用")

    async def query(self, fund_id) -> PayoutStatus:
        assert self.query_status is not None
        return PayoutStatus(fund_id=fund_id, status=self.query_status, paid_at=self.query_paid_at)


async def setup_funding_ticket(
    session, ticket_id="AS20261201FND0001", amount=59.9, buyer_id="buyer_1"
) -> None:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id="ORD-1001",
        buyer_id=buyer_id,
        claim_type=ClaimType.REFUND,
        claim_amount=amount,
        trace_id="tr1",
        status_in=TicketStatus.FUNDING,
        approve_amount=amount,
        final_result="APPROVE",
        version=4,
    )
    await TicketRepository().add(session, t)
    await seed_reservation(
        session,
        ticket_id=ticket_id,
        order_id="ORD-1001",
        buyer_id=buyer_id,
        amount=amount,
    )
    await session.commit()


async def seed_fund(
    session, fund_id="FD1", ticket_id="AS20261201FND0001", status="PROCESSING"
) -> FundRecordModel:
    fund = FundRecordModel(
        fund_id=fund_id, ticket_id=ticket_id, order_id="ORD-1001",
        amount=Decimal("59.9"), status=status,
    )
    await FundRepository().add(session, fund)
    await session.commit()
    return fund


def approved_event(ticket_id: str) -> DomainEvent:
    return DomainEvent(
        EventType.TICKET_APPROVED, ticket_id, payload={},
        occurred_at=datetime.now(UTC),
    )


async def test_exec_payout_and_idempotency(session):
    pub = FakePublisher()
    client = FakeFundClient()
    await setup_funding_ticket(session)
    svc = FundService(session, pub, client)

    await svc.exec_payout(approved_event("AS20261201FND0001"))
    fund = await FundRepository().get_by_ticket(session, "AS20261201FND0001")
    assert fund is not None and fund.status == "PROCESSING"
    assert len(client.payout_calls) == 1

    # 幂等：重复事件不重复发起
    await svc.exec_payout(approved_event("AS20261201FND0001"))
    assert len(client.payout_calls) == 1
    funds = list(await session.scalars(select(FundRecordModel)))
    assert len(funds) == 1


async def test_exec_payout_client_failure_defers(session):
    pub = FakePublisher()
    client = FakeFundClient()
    client.payout_fail = True
    await setup_funding_ticket(session)
    svc = FundService(session, pub, client)
    await svc.exec_payout(approved_event("AS20261201FND0001"))
    fund = await FundRepository().get_by_ticket(session, "AS20261201FND0001")
    assert fund.status == "INIT" and fund.retry_count == 1  # 留给对账任务幂等重试


def callback_payload(fund_id="FD1", status="SUCCESS", sign=True) -> dict:
    ts = int(time.time())
    callback_id = "CB0001"
    s = compute_sign(fund_id, callback_id, status, ts, "aftersale-demo-secret") if sign else "0" * 64
    return {
        "fund_id": fund_id, "callback_id": callback_id, "status": status,
        "paid_at": datetime.now(UTC).isoformat(), "timestamp": ts, "sign": s,
    }


async def test_callback_bad_sign_rejected(session):
    pub = FakePublisher()
    await setup_funding_ticket(session)
    await seed_fund(session)
    svc = FundService(session, pub, None)
    with pytest.raises(BusinessRuleViolation):
        await svc.receive_callback(callback_payload(sign=False))


async def test_callback_receive_idempotent(session):
    pub = FakePublisher()
    await setup_funding_ticket(session)
    await seed_fund(session)
    svc = FundService(session, pub, None)

    received = await svc.receive_callback(callback_payload())
    assert received is True
    assert len([e for e in (await outbox_events(session)) if e.event_type == EventType.FUND_CALLBACK_RECEIVED]) == 1

    # 重复推送 → 已处理，直接成功且不重复发事件
    received2 = await svc.receive_callback(callback_payload())
    assert received2 is False
    assert len([e for e in (await outbox_events(session)) if e.event_type == EventType.FUND_CALLBACK_RECEIVED]) == 1


async def test_callback_conflicting_second_callback_rejected(session):
    pub = FakePublisher()
    await setup_funding_ticket(session)
    await seed_fund(session)
    svc = FundService(session, pub, None)
    await svc.receive_callback(callback_payload())

    other = callback_payload()
    other["callback_id"] = "CB_OTHER"
    with pytest.raises(BusinessRuleViolation):
        await svc.receive_callback(other)


async def test_apply_callback_success_closes_and_accumulates(session):
    pub = FakePublisher()
    await setup_funding_ticket(session)
    await seed_fund(session, status="SUCCESS")
    svc = FundService(session, pub, None)
    await svc.apply_callback_by_fund_id("FD1", "SUCCESS")

    t = await TicketRepository().get(session, "AS20261201FND0001")
    assert t.status == TicketStatus.SUCCESS_CLOSED
    risk = await UserRiskRepository().get(session, "buyer_1")
    assert float(risk.today_payout) == 59.9
    assert float(risk.total_payout) == 59.9
    assert risk.last_payout_date == datetime.now(UTC).strftime("%Y-%m-%d")


async def test_apply_callback_failed_marks_suspend(session):
    pub = FakePublisher()
    await setup_funding_ticket(session)
    await seed_fund(session, status="FAILED")
    svc = FundService(session, pub, None)
    await svc.apply_callback_by_fund_id("FD1", "FAILED")
    t = await TicketRepository().get(session, "AS20261201FND0001")
    assert t.status == TicketStatus.FUND_FAILED


async def test_apply_callback_on_closed_ticket_noop(session):
    pub = FakePublisher()
    await setup_funding_ticket(session, ticket_id="AS20261201FND0002")
    await seed_fund(session, fund_id="FD2", ticket_id="AS20261201FND0002")
    t = await TicketRepository().get(session, "AS20261201FND0002")
    t.transition(TicketStatus.SUCCESS_CLOSED, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().persist(session, t)
    await session.commit()
    svc = FundService(session, pub, None)
    await svc.apply_callback_by_fund_id("FD2", "SUCCESS")  # 不抛异常、不重复变更
    t2 = await TicketRepository().get(session, "AS20261201FND0002")
    assert t2.status == TicketStatus.SUCCESS_CLOSED


async def test_reconcile_resolves_suspend_ticket(session):
    pub = FakePublisher()
    client = FakeFundClient()
    await setup_funding_ticket(session)
    await seed_fund(session, status="PROCESSING")
    # 把工单 updated_at 拨到 2 小时前（悬单）
    await session.execute(
        update(TicketModel)
        .where(TicketModel.ticket_id == "AS20261201FND0001")
        .values(updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2))
    )
    await session.commit()

    client.query_status = "SUCCESS"  # 资金侧真实状态：成功但回调丢了
    stats = await reconcile_once(session, pub, client)
    assert stats["resolved_success"] == 1
    t = await TicketRepository().get(session, "AS20261201FND0001")
    assert t.status == TicketStatus.SUCCESS_CLOSED


async def test_reconcile_defers_init_fund_to_retry_job(session):
    """对账不再重发 INIT 流水：发起侧重试已拆到 retry_due_payouts。"""
    pub = FakePublisher()
    client = FakeFundClient()
    await setup_funding_ticket(session)
    await seed_fund(session, status="INIT")
    await session.execute(
        update(TicketModel)
        .where(TicketModel.ticket_id == "AS20261201FND0001")
        .values(updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2))
    )
    await session.commit()
    stats = await reconcile_once(session, pub, client)
    assert stats["requeued"] == 0
    assert stats["skipped"] == 1
    assert stats["skip_reasons"].get("await_retry") == 1
    assert client.payout_calls == []  # 对账不再直接发起打款
    fund = await FundRepository().get_by_ticket(session, "AS20261201FND0001")
    assert fund.status == "INIT"
