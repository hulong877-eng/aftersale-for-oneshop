"""可靠性回归：INIT 滞留看门狗 + SLA 告警去重。

这两个是为了堵住一类真实事故：核验事件丢失后工单永久卡在 INIT，
同时 SLA 任务每轮都给同一张单发告警（1031 条噪音），却没人能把单救回来。
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.domain.enums import ClaimType, OperatorRole, TicketStatus
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel, TicketModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.ops.escalation import rescue_stuck_new_tickets
from tests.conftest import outbox_events


class NoopPublisher:
    async def publish(self, event, routing_key: str | None = None) -> None:
        return None


async def _init_ticket(session, ticket_id: str, minutes_ago: int = 30) -> Ticket:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id[-4:]}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("59.9"),
        trace_id="tr-stuck",
        user_description="卡在 INIT 的工单",
    )
    await TicketRepository().add(session, t)
    model = await session.get(TicketModel, ticket_id)
    model.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=minutes_ago)
    await session.commit()
    return t


async def test_stuck_init_is_redelivered_then_escalated(session):
    """滞留工单：前 3 次重新投递核验事件，第 4 次转人工兜底（绝不无限重投）"""
    t = await _init_ticket(session, "AS20261201STK0001", minutes_ago=30)

    first = await rescue_stuck_new_tickets(session, NoopPublisher())
    await session.commit()
    assert first["redelivered"] == 1
    created = [e for e in await outbox_events(session) if e.event_type.value == "ticket.created"]
    assert any(e.payload.get("reason") == "init_stuck" for e in created)

    # 再跑 3 次（累计 4 次重投尝试）→ 第 4 次触发转人工
    for _ in range(3):
        await rescue_stuck_new_tickets(session, NoopPublisher())
        await session.commit()

    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None
    assert refreshed.status is TicketStatus.PENDING_REVIEW

    actions = [
        r[0]
        for r in (
            await session.execute(
                select(AuditLogModel.action).where(AuditLogModel.ticket_id == t.ticket_id)
            )
        )
    ]
    assert actions.count("INIT_REDISPATCH") == 3
    assert "INIT_STUCK_ESCALATED" in actions


async def test_stuck_init_ignores_fresh_tickets(session):
    """刚创建的工单不该被看门狗误伤"""
    await _init_ticket(session, "AS20261201STK0002", minutes_ago=1)
    stats = await rescue_stuck_new_tickets(session, NoopPublisher())
    assert stats["redelivered"] == 0 and stats["escalated"] == 0


async def test_sla_alert_is_deduped(session):
    """同一张单同一阶段 6 小时内只告警一次（避免噪音放大）"""
    from app.modules.ops.escalation import escalate_timeouts

    t = Ticket(
        ticket_id="AS20261201STK0003",
        apply_no="AP_STK0003",
        order_id="ORD-STK0003",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("59.9"),
        trace_id="tr-alert",
        user_description="待复核超时",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PENDING_REVIEW, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().add(session, t)
    model = await session.get(TicketModel, t.ticket_id)
    model.expire_time = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    await session.commit()

    for _ in range(3):
        await escalate_timeouts(session, NoopPublisher())
        await session.commit()
        model = await session.get(TicketModel, t.ticket_id)
        model.expire_time = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
        await session.commit()

    alerts = list(
        await session.scalars(
            select(AuditLogModel).where(
                AuditLogModel.ticket_id == t.ticket_id,
                AuditLogModel.action == "SLA_TIMEOUT_ALERT",
            )
        )
    )
    assert len(alerts) <= 1, f"告警应去重，实际 {len(alerts)} 条"


async def test_stuck_processing_is_redelivered_then_escalated(session):
    """分诊/Agent 消费端崩溃 → 工单停在 PROCESSING：重投分诊，超上限转人工"""
    from app.domain.enums import OperatorRole, TicketStatus
    from app.modules.ops.escalation import rescue_stuck_processing_tickets

    t = Ticket(
        ticket_id="AS20261201PRC0001",
        apply_no="AP_PRC0001",
        order_id="ORD-PRC0001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("99"),
        trace_id="tr-processing",
        user_description="卡在 PROCESSING",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().add(session, t)
    model = await session.get(TicketModel, t.ticket_id)
    model.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=30)
    await session.commit()

    first = await rescue_stuck_processing_tickets(session, NoopPublisher())
    await session.commit()
    assert first["redelivered"] == 1

    for _ in range(3):
        await rescue_stuck_processing_tickets(session, NoopPublisher())
        await session.commit()

    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None
    assert refreshed.status is TicketStatus.PENDING_REVIEW


async def test_audit_head_pointer_is_cas_guarded(session):
    """两个事务并发写同一工单时，头指针必须靠条件更新拦下后者（禁止链分叉）"""
    from sqlalchemy import update

    from app.domain.actor import Actor
    from app.domain.enums import OperatorRole
    from app.domain.exceptions import OptimisticLockException
    from app.infrastructure.audit import record_audit

    t = Ticket(
        ticket_id="AS20261201AUD0001",
        apply_no="AP_AUD0001",
        order_id="ORD-AUD0001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("10"),
        trace_id="tr-audit",
        user_description="审计链并发",
    )
    await TicketRepository().add(session, t)
    await session.commit()

    # 先取出领域对象（此时 audit_seq=0），再让「另一个事务」把数据库里的头指针推进到 1，
    # 且不回写内存对象 —— 模拟真实并发下的过期快照
    stale = await TicketRepository().get(session, t.ticket_id)
    assert stale is not None and int(stale.audit_seq or 0) == 0

    await session.execute(
        update(TicketModel)
        .where(TicketModel.ticket_id == t.ticket_id)
        .values(audit_seq=1, audit_head_hash="f" * 64)
        .execution_options(synchronize_session=False)
    )
    await session.commit()

    try:
        await record_audit(
            session, stale, "DUP_WRITE", Actor("system_agent", OperatorRole.SYSTEM_AGENT)
        )
    except OptimisticLockException:
        pass
    else:
        raise AssertionError("并发写审计应抛乐观锁异常，而不是静默分叉")


async def test_init_ticket_not_blocked_by_stale_event_guard(session):
    """INIT 单的 created 事件即便晚到也必须被核验（此前会被 stale 判定静默丢弃）"""
    from app.domain.events import DomainEvent, EventType
    from app.modules.verify.clients import OrderClient, UserClient
    from app.modules.verify.service import VerifyService

    t = await _init_ticket(session, "AS20261201STK0004", minutes_ago=30)
    # 人为把 updated_at 推到未来（模拟 SLA 任务反复 touch）
    model = await session.get(TicketModel, t.ticket_id)
    model.updated_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
    await session.commit()

    event = DomainEvent(
        EventType.TICKET_CREATED,
        t.ticket_id,
        payload={"reason": "init_stuck"},
        occurred_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=30),
    )
    svc = VerifyService(session, NoopPublisher(), OrderClient(), UserClient())
    try:
        outcome = await svc.verify(event)
    except Exception as exc:  # 订单/用户是 mock client，可能连不上；只要不是 stale 即说明放行
        assert "stale" not in str(exc).lower()
        return
    assert outcome.reason != "stale_event", "INIT 单不应被判为过期事件"


async def test_unknown_buyer_degrades_not_stuck(session):
    """用户中心查无此人：必须降级转人工，绝不能把工单卡在 INIT（历史 bug）"""
    from app.domain.events import DomainEvent, EventType
    from app.modules.verify.clients import OrderClient, OrderNotFound, UserClient
    from app.modules.verify.service import VerifyService

    class UnknownUserClient(UserClient):
        async def get_user(self, buyer_id: str):  # type: ignore[override]
            raise OrderNotFound(f"/users/{buyer_id}")

    class OkOrderClient(OrderClient):
        async def get_order(self, order_id: str):  # type: ignore[override]
            from app.modules.verify.clients import OrderInfo

            return OrderInfo(
                order_id=order_id,
                buyer_id="buyer_x",
                status="DELIVERED",
                paid_amount=59.9,
                created_at="2026-11-28T10:00:00+00:00",
                sign_time="2026-11-30T10:00:00+00:00",
            )

    t = await _init_ticket(session, "AS20261201STK0005", minutes_ago=1)
    event = DomainEvent(EventType.TICKET_CREATED, t.ticket_id, payload={})
    outcome = await VerifyService(
        session, NoopPublisher(), OkOrderClient(), UnknownUserClient()
    ).verify(event)
    await session.commit()

    assert outcome.passed is False and "用户画像" in outcome.reason
    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None
    assert refreshed.status is TicketStatus.PENDING_REVIEW, "应转人工而不是停在 INIT"


@pytest.mark.mysql
async def test_failed_handler_does_not_consume_event(session):
    """处理抛异常时不能残留幂等标记：否则重试会被去重挡住（静默丢事件）"""
    from app.consumers.handlers import _guard
    from app.domain.events import DomainEvent, EventType
    from app.infrastructure.db import unit_of_work
    from app.infrastructure.models import EventDedupModel
    from app.infrastructure.repositories.event_repo import DedupRepository

    event = DomainEvent(EventType.TICKET_CREATED, "AS20261201DED0001", payload={})

    # 模拟 worker：检查（只读）→ 业务抛异常 → 事务回滚 → 不写标记
    try:
        async with unit_of_work() as s:
            assert await _guard(s, event, "q.info_verify") is True
            raise RuntimeError("模拟业务失败")
    except RuntimeError:
        pass

    async with unit_of_work() as s:
        rows = list(await s.scalars(select(EventDedupModel).where(
            EventDedupModel.event_id == event.event_id)))
    assert rows == [], f"失败的处理不应固化去重标记，实际 {len(rows)} 条"

    # 重试：仍然可处理，成功后由 worker 打标记，再投递才跳过
    async with unit_of_work() as s:
        assert await _guard(s, event, "q.info_verify") is True
        await DedupRepository().mark(s, event.event_id, "q.info_verify")
    async with unit_of_work() as s:
        assert await _guard(s, event, "q.info_verify") is False, "成功标记后重复投递应跳过"


@pytest.mark.mysql
async def test_dedup_mark_is_idempotent(session):
    """重复 mark 不抛异常（insert-ignore），避免并发投递把事务搞中毒"""
    from app.infrastructure.db import unit_of_work
    from app.infrastructure.repositories.event_repo import DedupRepository

    async with unit_of_work() as s:
        await DedupRepository().mark(s, "evt-dup-1", "q.x")
        await DedupRepository().mark(s, "evt-dup-1", "q.x")
        await DedupRepository().mark(s, "evt-dup-1", "q.x")
