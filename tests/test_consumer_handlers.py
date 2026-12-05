"""消费者处理层测试：事件解析、幂等去重（docs/03 §5.2 验收）"""
import json
from datetime import UTC, datetime

from app.consumers.handlers import handle_ticket_created, parse_event
from app.domain.enums import ClaimType, EventType, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.event_repo import DedupRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.verify.clients import OrderInfo, UserInfo
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


class FakeOrderClient:
    async def get_order(self, order_id: str) -> OrderInfo:
        return OrderInfo(
            order_id=order_id,
            buyer_id="buyer_1",
            status="DELIVERED",
            paid_amount=59.9,
            created_at="2026-11-28T00:00:00+00:00",
        )

    async def close(self) -> None:
        pass


class FakeUserClient:
    async def get_user(self, buyer_id: str) -> UserInfo:
        return UserInfo(buyer_id=buyer_id, registered_at="2024-01-01T00:00:00Z", blacklisted=False)

    async def close(self) -> None:
        pass


def make_event() -> DomainEvent:
    return DomainEvent(
        EventType.TICKET_CREATED,
        "AS2026120100000001",
        payload={},
        occurred_at=datetime.now(UTC),
    )


async def setup_init_ticket(session) -> None:
    t = Ticket(
        ticket_id="AS2026120100000001",
        apply_no="AP_HANDLER_1",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
    )
    await TicketRepository().add(session, t)
    await session.commit()


async def test_parse_event_roundtrip():
    event = make_event()
    parsed = parse_event(json.dumps(event.to_message(), ensure_ascii=False).encode())
    assert parsed.event_id == event.event_id
    assert parsed.event_type == event.event_type
    assert parsed.ticket_id == event.ticket_id


async def test_handler_dedup_second_delivery_skipped(session, monkeypatch):
    """同事件重复投递：业务只执行一次（dedup 表 + 主键兜底）"""
    await setup_init_ticket(session)
    pub = FakePublisher()
    event = make_event()

    from app.consumers import handlers as handler_module

    monkeypatch.setattr(handler_module, "get_order_client", lambda: FakeOrderClient())
    monkeypatch.setattr(handler_module, "get_user_client", lambda: FakeUserClient())

    await handle_ticket_created(session, pub, event)
    await handle_ticket_created(session, pub, event)  # 重复投递

    success = [e for e in (await outbox_events(session)) if e.event_type == EventType.INFO_VERIFY_SUCCESS]
    assert len(success) == 1

    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.PROCESSING


async def test_dedup_claim(session):
    """幂等语义：seen 只读判断、mark 幂等写入（标记发生在业务成功之后）"""
    repo = DedupRepository()
    assert await repo.seen(session, "evt_1", "consumer_a") is False
    await repo.mark(session, "evt_1", "consumer_a")
    assert await repo.seen(session, "evt_1", "consumer_a") is True
    # 不同消费者 fanout 互不影响
    assert await repo.seen(session, "evt_1", "consumer_b") is False
    # 重复 mark 不抛异常
    await repo.mark(session, "evt_1", "consumer_a")
    assert await repo.seen(session, "evt_2", "consumer_a") is False
