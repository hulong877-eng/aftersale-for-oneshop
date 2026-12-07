"""发起侧重试状态机：指数退避 + 到期补发 + 超限转人工（与对账查询拆开）。"""
from datetime import timedelta
from decimal import Decimal

from app.core.time import utc_now_naive
from app.infrastructure.models import FundRecordModel
from app.modules.fund.reconcile import retry_due_payouts
from app.modules.fund.service import backoff_delay
from tests.test_fund_service import FakeFundClient, setup_funding_ticket


def test_backoff_is_exponential() -> None:
    assert backoff_delay(1) == timedelta(seconds=5)
    assert backoff_delay(2) == timedelta(seconds=10)
    assert backoff_delay(3) == timedelta(seconds=20)
    assert backoff_delay(4) == timedelta(seconds=40)


async def test_retry_due_resends_only_due_init(session):
    await setup_funding_ticket(session, ticket_id="AS20261201RTY0001", amount=59.9)
    fund = FundRecordModel(
        fund_id="FD-RTY-DUE",
        ticket_id="AS20261201RTY0001",
        order_id="ORD-1001",
        appeal_seq=0,
        amount=Decimal("59.9"),
        status="INIT",
        retry_count=1,
        next_retry_at=utc_now_naive() - timedelta(seconds=1),  # 已到期
    )
    # 未到期的另一条：不应被扫描
    future = FundRecordModel(
        fund_id="FD-RTY-FUTURE",
        ticket_id="AS20261201RTY0001",
        order_id="ORD-1001",
        appeal_seq=1,
        amount=Decimal("59.9"),
        status="INIT",
        retry_count=0,
        next_retry_at=utc_now_naive() + timedelta(seconds=3600),
    )
    session.add_all([fund, future])
    await session.commit()

    client = FakeFundClient()
    stats = await retry_due_payouts(session, client)
    await session.commit()

    assert stats["due"] == 1
    assert stats["requeued"] == 1
    assert len(client.payout_calls) == 1
    await session.refresh(fund)
    assert fund.status == "PROCESSING"
    assert fund.retry_count == 1  # 成功发出不算失败，不累加
    assert fund.next_retry_at is None
    await session.refresh(future)
    assert future.status == "INIT"  # 未到期不动


async def test_retry_backoff_on_persistent_failure(session):
    await setup_funding_ticket(session, ticket_id="AS20261201RTY0002", amount=59.9)
    fund = FundRecordModel(
        fund_id="FD-RTY-FAIL",
        ticket_id="AS20261201RTY0002",
        order_id="ORD-1001",
        appeal_seq=0,
        amount=Decimal("59.9"),
        status="INIT",
        retry_count=0,
        next_retry_at=utc_now_naive() - timedelta(seconds=1),
    )
    session.add(fund)
    await session.commit()

    client = FakeFundClient()
    client.payout_fail = True  # 持续失败：应退避到下一次，而不是反复同周期重试
    stats = await retry_due_payouts(session, client)
    await session.commit()

    assert stats["failed"] == 1
    await session.refresh(fund)
    assert fund.status == "INIT"
    assert fund.retry_count == 1
    # 退避时间 = 5·2^(1-1)=5s，落到未来
    assert fund.next_retry_at is not None
    assert fund.next_retry_at >= utc_now_naive()
