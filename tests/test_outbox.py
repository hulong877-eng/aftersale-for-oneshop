"""发件箱投递语义测试：失败不误标 / 死事件处置 / occurred_at 保真 / 托管列不重置"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.consumers.worker import build_specs  # noqa: F401  (确保 worker 模块可导入)
from app.domain.enums import EventType
from app.domain.events import DomainEvent
from app.infrastructure.models import TicketEventOutboxModel, TicketModel
from app.infrastructure.outbox import deliver_pending, stage_event
from app.infrastructure.repositories.ticket_repo import TicketRepository


class _OkPublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event, routing_key=None) -> None:
        self.events.append(event)


class _BrokenPublisher:
    async def publish(self, event, routing_key=None) -> None:
        raise ConnectionError("mq down")


async def test_deliver_failure_keeps_sent_at_null_then_succeeds(session):
    """MQ 失败不得误标已发送；恢复后同一事件可重投成功（含 occurred_at 保真）"""
    occurred = datetime.now(UTC) - timedelta(seconds=30)
    event = DomainEvent(EventType.INFO_VERIFY_SUCCESS, "AS1", payload={"k": 1}, occurred_at=occurred)
    stage_event(session, event)
    await session.commit()

    sent, pending, _dead = await deliver_pending(session, _BrokenPublisher())
    assert (sent, pending) == (0, 1)
    row = await session.scalar(select(TicketEventOutboxModel))
    assert row is not None and row.sent_at is None and row.attempts == 1
    # 指数退避：失败后写入下次重试时刻，退避窗口内不会被重复投递
    assert row.next_retry_at is not None
    sent, pending, _dead = await deliver_pending(session, _OkPublisher())
    assert sent == 0, "退避窗口内不应重投"

    # 模拟时间到点：清空退避时刻后再投递
    row.next_retry_at = None
    await session.commit()

    ok = _OkPublisher()
    sent, pending, _dead = await deliver_pending(session, ok)
    assert (sent, pending) == (1, 0)
    await session.refresh(row)
    assert row.sent_at is not None
    # 补投事件必须保留原始发生时间（晚到消息保护依赖它）
    assert ok.events[0].occurred_at.replace(microsecond=0) == occurred.replace(microsecond=0)


async def test_deliver_dead_letters_after_max_attempts(session):
    """重试耗尽 → 转死事件（不再自动重试，pending 不计入）"""
    stage_event(session, DomainEvent(EventType.TICKET_CREATED, "AS2", payload={}))
    await session.commit()
    row = await session.scalar(select(TicketEventOutboxModel))
    assert row is not None
    row.attempts = 9
    await session.commit()

    sent, pending, _dead = await deliver_pending(session, _BrokenPublisher())
    assert (sent, pending) == (0, 0)
    await session.refresh(row)
    assert row.dead_lettered_at is not None


async def test_persist_preserves_managed_archived_at(session):
    """persist 自动 values 不得重置托管列（archived_at 由归档任务管理）"""
    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        TicketModel(
            ticket_id="AS20261202ARC0001", apply_no="AP_ARC_1", order_id="ORD-9",
            buyer_id="buyer_1", claim_type="REFUND", claim_amount=Decimal("10.00"),
            status="FUNDING", risk_level="LOW", trace_id="t1", version=3,
            created_at=now, updated_at=now, archived_at=now,
        )
    )
    await session.commit()

    ticket = await TicketRepository().get(session, "AS20261202ARC0001")
    assert ticket is not None
    ticket.touch()  # 任意内容更新
    await TicketRepository().persist(session, ticket)
    await session.commit()

    row = await session.get(TicketModel, "AS20261202ARC0001")
    assert row is not None
    await session.refresh(row)
    assert row.archived_at is not None  # 托管列保持不变


async def test_admin_retry_dead_event(client, session_factory):
    """死事件人工重投：按 event_id 命中（不是主键 id），重置后回到可投递状态"""
    from tests.conftest import seed_staff, staff_token

    await seed_staff(session_factory, "admin_01", __import__("app.domain.enums", fromlist=["OperatorRole"]).OperatorRole.ADMIN)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with session_factory() as s:
        s.add(
            TicketEventOutboxModel(
                event_id="EVDEAD0001", event_type="ticket.created", ticket_id="AS9",
                payload={"payload": {}, "occurred_at": now.isoformat()},
                attempts=10, dead_lettered_at=now,
            )
        )
        await s.commit()
    headers = {"Authorization": f"Bearer {staff_token('admin_01', __import__('app.domain.enums', fromlist=['OperatorRole']).OperatorRole.ADMIN)}"}
    resp = await client.post("/api/v1/admin/outbox/EVDEAD0001/retry", headers=headers)
    assert resp.status_code == 200, resp.text
    async with session_factory() as s:
        row = await s.scalar(
            select(TicketEventOutboxModel).where(TicketEventOutboxModel.event_id == "EVDEAD0001")
        )
    assert row is not None and row.dead_lettered_at is None and row.attempts == 0


async def test_reconcile_requeues_funding_without_fund_record(session):
    """FUNDING 但无资金流水 → 对账直接补偿执行出款（幂等，不重发事件堆积）"""
    from app.infrastructure.models import FundRecordModel
    from app.modules.fund.reconcile import reconcile_once

    class StubFundClient:
        async def payout(self, *a, **k) -> None:
            return None

        async def query(self, fund_id):
            from app.modules.fund.client import PayoutStatus

            return PayoutStatus(fund_id=fund_id, status="PROCESSING", paid_at=None)

        async def close(self) -> None:
            return None

    now = datetime.now(UTC).replace(tzinfo=None)
    session.add(
        TicketModel(
            ticket_id="AS20261202RCV0001", apply_no="AP_RCV_1", order_id="ORD-7001",
            buyer_id="buyer_1", claim_type="REFUND", claim_amount=Decimal("20.00"),
            status="FUNDING", risk_level="LOW", approve_amount=Decimal("20.00"),
            final_result="APPROVE", trace_id="t1", version=4,
            created_at=now - timedelta(hours=2), updated_at=now - timedelta(hours=2),
        )
    )
    from tests.conftest import seed_reservation

    await seed_reservation(
        session,
        ticket_id="AS20261202RCV0001",
        order_id="ORD-7001",
        buyer_id="buyer_1",
        amount=Decimal("20.00"),
    )
    await session.commit()

    stats = await reconcile_once(session, _OkPublisher(), StubFundClient())  # type: ignore[arg-type]
    assert stats["requeued"] == 1
    fund = await session.scalar(
        select(FundRecordModel).where(FundRecordModel.ticket_id == "AS20261202RCV0001")
    )
    assert fund is not None and fund.status == "PROCESSING"

    # 第二轮：流水已存在 → 不再走「无流水补偿」分支（幂等，不无限堆积）
    stats2 = await reconcile_once(session, _OkPublisher(), StubFundClient())  # type: ignore[arg-type]
    assert stats2["requeued"] == 0
