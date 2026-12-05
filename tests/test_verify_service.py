"""信息核验服务测试：硬校验清单 + 降级策略（docs/03 模块3 验收）"""
import json
from datetime import UTC, datetime, timedelta

import httpx

from app.domain.enums import ClaimType, EventType, RiskLevel, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.verify.clients import OrderClient, UserClient
from app.modules.verify.service import VerifyService
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


ORDER_OK = {
    "order_id": "ORD-1001",
    "buyer_id": "buyer_1",
    "status": "DELIVERED",
    "paid_amount": 59.9,
    "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat(),
}
ORDER_OLD = dict(ORDER_OK, created_at=(datetime.now(UTC) - timedelta(days=60)).isoformat())
USER_OK = {"buyer_id": "buyer_1", "registered_at": "2024-01-01T00:00:00Z", "blacklisted": False}
USER_BLACK = dict(USER_OK, blacklisted=True)


def transport_for(order_status: int | None, user_status: int | None):
    """构造 MockTransport：order_status=None 表示网络超时（httpx.ConnectError）"""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/orders/"):
            if order_status is None:
                raise httpx.ConnectError("order timeout", request=request)
            if order_status == 404:
                return httpx.Response(404, json={"detail": "not found"})
            if order_status == 503:
                return httpx.Response(503, json={"detail": "busy"})
            return httpx.Response(200, json=ORDER_OK)
        if path.startswith("/users/"):
            if user_status is None:
                raise httpx.ConnectError("user timeout", request=request)
            if user_status == 503:
                return httpx.Response(503, json={"detail": "busy"})
            return httpx.Response(200, json=USER_OK)
        return httpx.Response(404, json={"detail": "unknown"})

    return httpx.MockTransport(handler)


def make_event(ticket_id: str, occurred_at=None) -> DomainEvent:
    return DomainEvent(
        EventType.TICKET_CREATED,
        ticket_id,
        payload={},
        occurred_at=occurred_at or datetime.now(UTC),
    )


async def setup_ticket(session, **kwargs) -> Ticket:
    repo = TicketRepository()
    t = Ticket(
        ticket_id="AS2026120100000001",
        apply_no="AP_VERIFY_1",
        order_id=kwargs.get("order_id", "ORD-1001"),
        buyer_id=kwargs.get("buyer_id", "buyer_1"),
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
    )
    await repo.add(session, t)
    await session.commit()
    return t


def make_service(session, pub, order_status=200, user_status=200) -> VerifyService:
    transport = transport_for(order_status, user_status)
    return VerifyService(
        session,
        pub,
        OrderClient(transport=transport),
        UserClient(transport=transport),
    )


async def test_verify_pass(session):
    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub)
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert outcome.passed is True
    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.PROCESSING
    assert [e.event_type for e in await outbox_events(session)] == [EventType.INFO_VERIFY_SUCCESS]


async def test_verify_order_not_found_rejects(session):
    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub, order_status=404)
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert outcome.passed is False and "订单不存在" in outcome.reason
    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.REJECTED_CLOSED
    assert t.risk_level == RiskLevel.BLOCK


async def test_verify_order_service_down_rejects(session):
    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub, order_status=None)  # 核心依赖超时 → 驳回
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert outcome.passed is False
    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.REJECTED_CLOSED


async def test_verify_user_timeout_degrades_to_review(session):
    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub, order_status=200, user_status=None)  # 非核心超时 → 强制人工
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert outcome.passed is False and outcome.degraded is True
    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.risk_level == RiskLevel.MEDIUM
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_PENDING_REVIEW]


async def test_verify_blacklisted_rejects(session):
    pub = FakePublisher()
    await setup_ticket(session)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=USER_BLACK)
        if req.url.path.startswith("/users/")
        else httpx.Response(200, json=ORDER_OK)
    )
    svc = VerifyService(session, pub, OrderClient(transport=transport), UserClient(transport=transport))
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert "黑名单" in outcome.reason
    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.status == TicketStatus.REJECTED_CLOSED


async def test_verify_unshipped_is_window_exempt(session):
    """未发货退款不设时效门槛（预售/长尾单不该被「超出售后时效」误驳）"""
    pub = FakePublisher()
    await setup_ticket(session)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=ORDER_OLD)  # 下单很久以前，但 status=PAID（未发货）
        if req.url.path.startswith("/orders/")
        else httpx.Response(200, json=USER_OK)
    )
    svc = VerifyService(session, pub, OrderClient(transport=transport), UserClient(transport=transport))
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert "时效" not in outcome.reason, outcome.reason


async def test_verify_out_of_window_rejects(session):
    pub = FakePublisher()
    await setup_ticket(session)
    old = datetime.now(UTC) - timedelta(days=60)
    delivered_old = dict(
        ORDER_OK, status="DELIVERED",
        created_at=old.isoformat(), sign_time=old.isoformat(),
    )
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=delivered_old)
        if req.url.path.startswith("/orders/")
        else httpx.Response(200, json=USER_OK)
    )
    svc = VerifyService(session, pub, OrderClient(transport=transport), UserClient(transport=transport))
    outcome = await svc.verify(make_event("AS2026120100000001"))
    assert "时效" in outcome.reason


async def test_verify_stale_event_skipped(session):
    """晚到消息保护只对「已经动过的工单」生效：INIT 单不适用（否则会被 SLA touch 饿死）"""
    from app.domain.enums import OperatorRole, TicketStatus
    from app.infrastructure.repositories.ticket_repo import TicketRepository

    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub)

    # 把工单推进到核验中（已经动过），此时晚到事件应被丢弃
    ticket = await TicketRepository().get(session, "AS2026120100000001")
    assert ticket is not None
    ticket.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().persist(session, ticket)
    await session.commit()

    old = datetime.now(UTC) - timedelta(hours=2)
    outcome = await svc.verify(make_event("AS2026120100000001", occurred_at=old))
    assert outcome.reason == "stale_event"


async def test_verify_snapshot_persisted(session):
    pub = FakePublisher()
    await setup_ticket(session)
    svc = make_service(session, pub)
    await svc.verify(make_event("AS2026120100000001"))
    from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

    snap = await OrderSnapshotRepository().get(session, "AS2026120100000001")
    assert snap is not None
    assert json.loads(json.dumps(snap.order_json))["buyer_id"] == "buyer_1"
