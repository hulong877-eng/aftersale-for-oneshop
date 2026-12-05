"""超时工单自动升级（docs/03 模块10）：PENDING_REVIEW 超时未处理 → 升级专家，防工单饿死"""
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.actor import SYSTEM
from app.domain.enums import (
    EventType,
    LifecycleStatus,
    OperatorRole,
    QueueStatus,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import OptimisticLockException
from app.domain.ticket.ticket import SLA_BY_STATUS
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import (
    AuditLogModel,
    TicketAgentRunModel,
    TicketModel,
)
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.ticket_repo import TicketRepository, to_domain

log = logging.getLogger(__name__)
_SYSTEM = "system_agent"


async def escalate_timeouts(
    session: AsyncSession,
    publisher: EventPublisher,
    limit: int = 100,
) -> int:
    """超时 SLA 扫描（乐观锁防并发）：

    - PENDING_REVIEW 超时 → 升级专家（重新设专家 SLA）；
    - EXPERT_REVIEW 超时 → 已无更高层可升级，仅审计 + 指标告警，防专家挂起饿死。
    """
    from app.infrastructure.metrics import expert_review_timeout_total

    now_naive = datetime.now(UTC).replace(tzinfo=None)
    rows = list(
        (
            await session.scalars(
                select(TicketModel)
                .where(
                    TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
                    TicketModel.queue == QueueStatus.CS.value,
                    TicketModel.expire_time.is_not(None),
                    TicketModel.expire_time < now_naive,
                )
                .order_by(TicketModel.ticket_id)
                .limit(limit)
            )
        ).all()
    )
    repo = TicketRepository()
    escalated = 0
    for model in rows:
        ticket = to_domain(model)
        before = ticket.snapshot()
        # 逐单 SAVEPOINT：并发冲突只跳过这一单，不回滚整轮扫描
        try:
            async with session.begin_nested():
                ticket.enter_expert_review(_SYSTEM, OperatorRole.SYSTEM_AGENT)
                await repo.persist(session, ticket)
                await record_audit(
                    session, ticket, "TIMEOUT_ESCALATED", SYSTEM,
                    before=before, note="工单超时未处理，自动升级专家",
                )
                stage_event(
                    session,
                    DomainEvent(EventType.TICKET_TIMEOUT_ESCALATED, ticket.ticket_id, payload={}),
                )
        except OptimisticLockException:
            continue
        escalated += 1

    # 专家复核超时：仅告警（最高层，不再升级）
    expert_rows = list(
        (
            await session.scalars(
                select(TicketModel)
                .where(
                    TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
                    TicketModel.queue == QueueStatus.EXPERT.value,
                    TicketModel.expire_time.is_not(None),
                    TicketModel.expire_time < now_naive,
                )
                .order_by(TicketModel.ticket_id)
                .limit(limit)
            )
        ).all()
    )
    for model in expert_rows:
        ticket = to_domain(model)
        ticket.expire_time = datetime.now(UTC) + SLA_BY_STATUS[ticket.status]
        ticket.touch()
        async with session.begin_nested():
            await repo.persist(session, ticket)
            await record_audit(
                session, ticket, "EXPERT_TIMEOUT_ALERT", SYSTEM,
                note="专家复核超时未处理，请人工跟进",
            )
            stage_event(session, DomainEvent(EventType.TICKET_TIMEOUT_ESCALATED,
                                             ticket.ticket_id,
                                             payload={"stage": ticket.status.value,
                                                      "alert": True}))
        expert_review_timeout_total.inc()

    # 其它非终态（INIT/核验/判定/资金）同样有 SLA：超时先告警并重置下一轮提醒，
    # 不让工单在「处理中」状态下静默饿死；资金悬单仍由对账任务做状态收敛。
    other_lifecycles = (
        LifecycleStatus.NEW.value,
        LifecycleStatus.VERIFYING.value,
        LifecycleStatus.EXECUTING.value,
    )
    other_rows = list(
        await session.scalars(
            select(TicketModel)
            .where(
                TicketModel.lifecycle.in_(other_lifecycles),
                TicketModel.expire_time.is_not(None),
                TicketModel.expire_time < now_naive,
            )
            .order_by(TicketModel.ticket_id)
            .limit(limit)
        )
    )
    alert_window = now_naive - timedelta(hours=6)
    for model in other_rows:
        ticket = to_domain(model)
        stage = ticket.status.value
        # 告警去重：同一工单同一阶段 6 小时内只推一次，避免卡单把告警渠道刷爆
        already = await session.scalar(
            select(AuditLogModel.id)
            .where(
                AuditLogModel.ticket_id == ticket.ticket_id,
                AuditLogModel.action == "SLA_TIMEOUT_ALERT",
                AuditLogModel.note.like(f"{stage} 状态超时%"),
                AuditLogModel.created_at >= alert_window,
            )
            .limit(1)
        )
        ticket.expire_time = datetime.now(UTC) + SLA_BY_STATUS[ticket.status]
        ticket.touch()
        async with session.begin_nested():
            await repo.persist(session, ticket)
            if already is None:
                await record_audit(
                    session, ticket, "SLA_TIMEOUT_ALERT", SYSTEM,
                    note=f"{stage} 状态超时，请人工跟进",
                )
                stage_event(session, DomainEvent(EventType.TICKET_TIMEOUT_ESCALATED,
                                                 ticket.ticket_id,
                                                 payload={"stage": stage, "alert": True}))
    return escalated


INIT_REDISPATCH_LIMIT = 3
INIT_STUCK_MINUTES = 10


async def rescue_stuck_new_tickets(
    session: AsyncSession,
    publisher: EventPublisher,
    *,
    older_than_minutes: int = INIT_STUCK_MINUTES,
    limit: int = 100,
) -> dict[str, int]:
    """INIT 滞留看门狗：核验事件可能因消费失败/环境串扰而丢失，这里把工单救回来。

    - 滞留 < 上限：重新投递一条新的 TICKET_CREATED（新事件 id，避免被去重挡住）；
    - 超过上限：转人工（PENDING_REVIEW），保证「最坏也能被人看到」，绝不无限重投。
    """
    now_naive = datetime.now(UTC).replace(tzinfo=None)
    deadline = now_naive - timedelta(minutes=older_than_minutes)
    rows = list(
        await session.scalars(
            select(TicketModel)
            .where(
                TicketModel.lifecycle == LifecycleStatus.NEW.value,
                TicketModel.created_at < deadline,
            )
            .order_by(TicketModel.created_at)
            .limit(limit)
        )
    )
    repo = TicketRepository()
    stats = {"redelivered": 0, "escalated": 0, "skipped": 0}
    for model in rows:
        # 会话内模型可能已被上一轮审计/其它任务改写：刷新后再转领域对象，避免乐观锁误判
        await session.refresh(model)
        ticket = to_domain(model)
        redirected = int(
            await session.scalar(
                select(func.count(AuditLogModel.id)).where(
                    AuditLogModel.ticket_id == ticket.ticket_id,
                    AuditLogModel.action == "INIT_REDISPATCH",
                )
            )
            or 0
        )
        try:
            async with session.begin_nested():
                if redirected < INIT_REDISPATCH_LIMIT:
                    await record_audit(
                        session,
                        ticket,
                        "INIT_REDISPATCH",
                        SYSTEM,
                        note=f"工单滞留 INIT 超过 {older_than_minutes} 分钟，重新投递核验（第 {redirected + 1} 次）",
                    )
                    stage_event(
                        session,
                        DomainEvent(EventType.TICKET_CREATED, ticket.ticket_id, payload={"reason": "init_stuck"}),
                    )
                    stats["redelivered"] += 1
                else:
                    before = ticket.snapshot()
                    # 走合法路径：INIT → 核验中 → 人工复核（状态机不允许 NEW 直达 CS 队列）。
                    # 每次 transition 都会 version+1，所以必须「转一次、落一次」，否则乐观锁算错版本。
                    ticket.transition(
                        TicketStatus.INFO_VERIFY, _SYSTEM, OperatorRole.SYSTEM_AGENT
                    )
                    await repo.persist(session, ticket)
                    ticket.transition(
                        TicketStatus.PENDING_REVIEW,
                        _SYSTEM,
                        OperatorRole.SYSTEM_AGENT,
                        expire_time=datetime.now(UTC) + timedelta(hours=4),
                    )
                    await repo.persist(session, ticket)
                    await record_audit(
                        session,
                        ticket,
                        "INIT_STUCK_ESCALATED",
                        SYSTEM,
                        before=before,
                        note=f"工单连续 {redirected} 次重投仍未进入核验，转人工兜底",
                    )
                    stage_event(
                        session,
                        DomainEvent(
                            EventType.TICKET_PENDING_REVIEW,
                            ticket.ticket_id,
                            payload={"reason": "init_stuck"},
                        ),
                    )
                    stats["escalated"] += 1
        except OptimisticLockException:
            stats["skipped"] += 1
            continue
    return stats


PROCESSING_STUCK_MINUTES = 15


async def rescue_stuck_processing_tickets(
    session: AsyncSession,
    publisher: EventPublisher,
    *,
    older_than_minutes: int = PROCESSING_STUCK_MINUTES,
    limit: int = 100,
) -> dict[str, int]:
    """PROCESSING 滞留看门狗：分诊/Agent 消费端崩溃会让工单停在 ADJUDICATING/NONE，
    既不进 CS 队列也不在其它 SLA 分支里 —— 这里补上兜底（重投分诊 → 上限后转人工）。

    同时把超时仍 RUNNING 的 Agent 运行标记为 FAILED，避免前端一直显示"取证中"。
    """
    now_naive = datetime.now(UTC).replace(tzinfo=None)
    deadline = now_naive - timedelta(minutes=older_than_minutes)
    stats = {"redelivered": 0, "escalated": 0, "skipped": 0, "stale_runs": 0}

    # 1) 超时的 Agent run 标 FAILED（只是展示态，重派会重新开一轮）
    stale_runs = list(
        await session.scalars(
            select(TicketAgentRunModel).where(
                TicketAgentRunModel.status == "RUNNING",
                TicketAgentRunModel.started_at < deadline,
            )
        )
    )
    for run in stale_runs:
        run.status = "FAILED"
        run.error = "运行超时未完成（看门狗标记）"
        stats["stale_runs"] += 1

    # 2) PROCESSING（ADJUDICATING/NONE）滞留：重投分诊，超过 3 次转人工
    rows = list(
        await session.scalars(
            select(TicketModel)
            .where(
                TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
                TicketModel.queue == QueueStatus.NONE.value,
                TicketModel.created_at < deadline,
            )
            .order_by(TicketModel.created_at)
            .limit(limit)
        )
    )
    repo = TicketRepository()
    for model in rows:
        await session.refresh(model)
        ticket = to_domain(model)
        redirected = int(
            await session.scalar(
                select(func.count(AuditLogModel.id)).where(
                    AuditLogModel.ticket_id == ticket.ticket_id,
                    AuditLogModel.action == "PROCESSING_REDISPATCH",
                )
            )
            or 0
        )
        try:
            async with session.begin_nested():
                if redirected < INIT_REDISPATCH_LIMIT:
                    await record_audit(
                        session,
                        ticket,
                        "PROCESSING_REDISPATCH",
                        SYSTEM,
                        note=(
                            f"工单滞留 PROCESSING 超过 {older_than_minutes} 分钟，"
                            f"重新投递分诊（第 {redirected + 1} 次）"
                        ),
                    )
                    stage_event(
                        session,
                        DomainEvent(
                            EventType.INFO_VERIFY_SUCCESS,
                            ticket.ticket_id,
                            payload={"reason": "processing_stuck"},
                        ),
                    )
                    stats["redelivered"] += 1
                else:
                    before = ticket.snapshot()
                    ticket.transition(
                        TicketStatus.PENDING_REVIEW,
                        _SYSTEM,
                        OperatorRole.SYSTEM_AGENT,
                        expire_time=datetime.now(UTC) + timedelta(hours=4),
                    )
                    await repo.persist(session, ticket)
                    await record_audit(
                        session,
                        ticket,
                        "PROCESSING_STUCK_ESCALATED",
                        SYSTEM,
                        before=before,
                        note=f"工单连续 {redirected} 次重投仍未完成分诊/取证，转人工兜底",
                    )
                    stage_event(
                        session,
                        DomainEvent(
                            EventType.TICKET_PENDING_REVIEW,
                            ticket.ticket_id,
                            payload={"reason": "processing_stuck"},
                        ),
                    )
                    stats["escalated"] += 1
        except OptimisticLockException:
            stats["skipped"] += 1
            continue
    return stats
