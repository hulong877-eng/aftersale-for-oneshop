"""批次2 高并发治理测试：LLM 同工单合并锁 + 对账/超时任务分片"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import update

from app.domain.enums import ClaimType, EventType, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import TicketModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.aijudge.client import LLMClient
from app.modules.aijudge.service import JudgeService
from app.modules.fund.client import FundClient
from app.modules.fund.reconcile import reconcile_once
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        self.events.append(event)


class CountingLLM(LLMClient):
    """统计真实调用次数（绕过 Mock 模式的 Mock 结果，仅计数）"""

    def __init__(self) -> None:
        from app.core.config import LLMSettings

        super().__init__(LLMSettings(mock=True))
        self.calls = 0

    async def judge(self, *args, **kwargs):
        self.calls += 1
        return await super().judge(*args, **kwargs)


async def setup_processing(session, ticket_id="AS20261201MRG0001"):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
        status_in=TicketStatus.PROCESSING,
        version=2,
    )
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session, ticket_id, {"order_id": "ORD-1001", "paid_amount": 59.9},
        {"buyer_id": "buyer_1"}, {"passed": True},
    )
    await session.commit()


def judge_event(ticket_id="AS20261201MRG0001") -> DomainEvent:
    return DomainEvent(
        EventType.INFO_VERIFY_SUCCESS, ticket_id, payload={},
        occurred_at=datetime.now(UTC),
    )


async def test_judge_same_ticket_lock_skips_duplicate(session):
    """同工单请求合并：已有裁决任务在跑 → 重复事件跳过，不重复调用 LLM"""
    import fakeredis.aioredis

    from app.infrastructure.rate_limit import RedisLock
    from app.infrastructure.redis_store import RedisStore

    store = RedisStore("fake://", client=fakeredis.aioredis.FakeRedis(decode_responses=True))
    locker = RedisLock(store)

    await setup_processing(session)
    pub = FakePublisher()
    llm = CountingLLM()
    svc = JudgeService(session, pub, llm, locker=locker)

    # 模拟另一任务持有锁（进行中的裁决）
    token = await locker.acquire("judge:AS20261201MRG0001", ttl_seconds=90)
    assert token is not None
    await svc.judge(judge_event())
    await session.commit()
    assert llm.calls == 0  # 被合并锁拦截
    assert (await outbox_events(session)) == []

    # 释放后正常裁决
    await locker.release("judge:AS20261201MRG0001", token)
    await svc.judge(judge_event())
    assert llm.calls == 1
    assert [e.event_type for e in await outbox_events(session)] == [EventType.AI_JUDGE_FINISHED]


class QuerySuccessFundClient(FundClient):
    def __init__(self) -> None:
        super().__init__()
        self.queried: list[str] = []

    async def payout(self, fund_id, order_id, amount, notify_url) -> None:  # pragma: no cover
        pass

    async def query(self, fund_id):
        from app.modules.fund.client import PayoutStatus

        self.queried.append(fund_id)
        return PayoutStatus(fund_id=fund_id, status="SUCCESS", paid_at=None)


async def seed_funding_suspend(session, ticket_id: str):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=10.0,
        trace_id="tr1",
        status_in=TicketStatus.FUNDING,
        approve_amount=10.0,
        final_result="APPROVE",
        version=4,
    )
    await TicketRepository().add(session, t)
    from app.infrastructure.models import FundRecordModel
    from tests.conftest import seed_reservation

    await seed_reservation(
        session,
        ticket_id=ticket_id,
        order_id=t.order_id,
        buyer_id=t.buyer_id,
        amount=Decimal("10.0"),
    )

    session.add(
        FundRecordModel(
            fund_id=f"FD_{ticket_id}", ticket_id=ticket_id, order_id=t.order_id,
            amount=Decimal("10.0"), status="PROCESSING",
        )
    )
    await session.commit()
    await session.execute(
        update(TicketModel)
        .where(TicketModel.ticket_id == ticket_id)
        .values(updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2))
    )
    await session.commit()


async def test_reconcile_converges_all_suspend_tickets(session):
    """对账收敛：扫描 FUNDING 超时工单并全部收敛（乐观锁防并发，无需分片）"""
    pub = FakePublisher()
    ids = [
        "AS2026120100000000",
        "AS2026120100000001",
        "AS2026120100000002",
        "AS2026120100000003",
    ]
    for tid in ids:
        await seed_funding_suspend(session, tid)

    client = QuerySuccessFundClient()
    stats = await reconcile_once(session, pub, client)
    assert stats["resolved_success"] == 4
    assert set(client.queried) == {f"FD_{tid}" for tid in ids}

    for tid in ids:
        t = await TicketRepository().get(session, tid)
        assert t.status == TicketStatus.SUCCESS_CLOSED
