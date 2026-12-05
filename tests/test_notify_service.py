"""通知模块测试：模板映射/幂等/窗口合并/失败重试/清扫兜底（docs 模块8 + 通知风暴治理）"""
import asyncio

import httpx
from sqlalchemy import select

from app.domain.enums import ClaimType, EventType, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import NotifyRecordModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.notify.client import NotifyClient
from app.modules.notify.service import NotifyService


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        self.events.append(event)


class CountingNotifyClient(NotifyClient):
    """统计发送次数的通知客户端（经 client_factory 为排定任务提供新实例）"""

    shared_sent: list[tuple[str, str, str]] = []

    def __init__(self, fail: bool = False) -> None:
        super().__init__(transport=httpx.MockTransport(lambda req: httpx.Response(503 if fail else 202)))
        self.fail = fail

    async def send(self, user_id, notify_type, content, ticket_id=None) -> None:
        CountingNotifyClient.shared_sent.append((user_id, notify_type, content))
        await super().send(user_id, notify_type, content, ticket_id=ticket_id)


async def setup_ticket(session, ticket_id="AS20261201NTF0001"):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
        status_in=TicketStatus.PENDING_REVIEW,
        version=1,
    )
    await TicketRepository().add(session, t)
    await session.commit()


def event(event_type: EventType, ticket_id="AS20261201NTF0001", payload=None) -> DomainEvent:
    return DomainEvent(event_type, ticket_id, payload=payload or {})


def make_svc(session, session_factory, fail=False):
    CountingNotifyClient.shared_sent.clear()
    return NotifyService(
        session,
        FakePublisher(),
        CountingNotifyClient(fail=fail),
        session_factory=session_factory,
        merge_delay_seconds=0.05,
        client_factory=lambda: CountingNotifyClient(fail=fail),
    )


async def test_notify_merge_window_sends_once_with_latest(session, session_factory):
    """窗口合并：同买家同类型多条状态变更 → 只推最后一条（进程内排定发送）"""
    await setup_ticket(session)
    svc = make_svc(session, session_factory)
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW))
    await session.commit()
    # 窗口内第二条：只更新内容
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW, payload={"risk_level": "HIGH"}))
    await session.commit()
    # 等排定发送落地
    await asyncio.sleep(0.15)
    assert len(CountingNotifyClient.shared_sent) == 1
    assert CountingNotifyClient.shared_sent[0][2] == "您的售后申请已进入人工复核（HIGH），请耐心等待"

    rows = list(await session.scalars(select(NotifyRecordModel)))
    assert len(rows) == 1 and rows[0].status == "SENT"

    # 已 SENT：再触发不重发
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW, payload={"risk_level": "LOW"}))
    await session.commit()
    await asyncio.sleep(0.15)
    assert len(CountingNotifyClient.shared_sent) == 1


async def test_notify_failure_marks_failed(session, session_factory):
    """发送失败：记录 FAILED + retry_count，由清扫任务兜底重试"""
    await setup_ticket(session)
    svc = make_svc(session, session_factory, fail=True)
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW))
    await session.commit()
    await asyncio.sleep(0.15)
    record = await session.scalar(select(NotifyRecordModel))
    assert record is not None
    assert record.status == "FAILED"
    assert record.retry_count == 1


async def test_notify_sweep_resends_pending(session, session_factory):
    """清扫兜底：PENDING/FAILED 记录被重发（同买家同类型合并为一条）"""
    await setup_ticket(session)
    svc = make_svc(session, session_factory, fail=True)
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW))
    await session.commit()
    await asyncio.sleep(0.15)  # 排定发送失败 → FAILED

    # 切到成功客户端做清扫
    svc_ok = make_svc(session, session_factory, fail=False)
    n = await svc_ok.sweep_pending(session, older_than_seconds=-1)
    assert n == 1
    record = await session.scalar(select(NotifyRecordModel))
    assert record.status == "SENT"


async def test_unmapped_event_ignored(session, session_factory):
    await setup_ticket(session)
    svc = make_svc(session, session_factory)
    await svc.handle_event(event(EventType.TICKET_CREATED))
    await session.commit()
    assert list(await session.scalars(select(NotifyRecordModel))) == []


async def test_fund_callback_success_template(session, session_factory):
    await setup_ticket(session)
    svc = make_svc(session, session_factory)
    await svc.handle_event(
        event(EventType.FUND_CALLBACK_RECEIVED, payload={"status": "SUCCESS", "amount": "59.9"})
    )
    await session.commit()
    await asyncio.sleep(0.15)
    record = await session.scalar(select(NotifyRecordModel))
    assert "59.9" in record.content
    assert record.type == "赔付到账"


async def test_notify_two_tickets_same_buyer_both_sent(session, session_factory):
    """同买家两张工单的同类通知不得互相吞并（合并粒度 = 工单级）"""
    await setup_ticket(session, "AS20261201NTF0001")
    await setup_ticket(session, "AS20261201NTF0002")
    svc = make_svc(session, session_factory)
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW, "AS20261201NTF0001"))
    await svc.handle_event(event(EventType.TICKET_PENDING_REVIEW, "AS20261201NTF0002"))
    await session.commit()
    await asyncio.sleep(0.2)
    assert len(CountingNotifyClient.shared_sent) == 2
    rows = list(await session.scalars(select(NotifyRecordModel)))
    assert {r.ticket_id for r in rows} == {"AS20261201NTF0001", "AS20261201NTF0002"}
    assert all(r.status == "SENT" for r in rows)
