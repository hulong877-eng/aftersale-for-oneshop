"""消费者：消息 → 用例编排的粘合层（不含业务逻辑）

统一消费流程（docs/03 §5.2）：
1. 事件幂等：去重键 = (event_id, consumer)（同事件 fanout 到多队列互不影响）
2. 晚到消息防护：事件时间早于工单最近变更 → 丢弃
3. 业务处理（验证服务/裁决服务）
4. 提交事务；不可恢复领域异常 → 记日志后确认（不重试）；其余异常上抛 → 有限重试
"""
import json
import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now
from app.domain.actor import SYSTEM
from app.domain.enums import EventType, OperatorRole
from app.domain.events import DomainEvent
from app.domain.exceptions import DomainException, TicketNotFoundException
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.event_repo import DedupRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.aijudge.client import LLMClient
from app.modules.aijudge.service import JudgeService
from app.modules.fund.client import get_fund_client
from app.modules.fund.service import FundService
from app.modules.notify.client import get_notify_client
from app.modules.notify.service import NotifyService
from app.modules.risk.service import RiskService
from app.modules.verify.clients import get_order_client, get_user_client
from app.modules.verify.service import VerifyService

log = logging.getLogger(__name__)


def parse_event(body: bytes) -> DomainEvent:
    data = json.loads(body)
    return DomainEvent(
        event_type=EventType(data["event_type"]),
        ticket_id=data["ticket_id"],
        payload=data.get("payload", {}),
        event_id=data["event_id"],
        occurred_at=datetime.fromisoformat(data["occurred_at"]),
        trace_id=data.get("trace_id"),
    )


async def _guard(session: AsyncSession, event: DomainEvent, consumer: str) -> bool:
    """返回 False 表示应跳过处理（重复投递），True 表示首次处理。

    注意：这里只**读**，幂等标记由 worker 在处理成功后统一写入（见 process_message），
    这样「处理失败」不会把事件永久吞掉。
    """
    return not await DedupRepository().seen(session, event.event_id, consumer)


async def handle_ticket_created(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "info_verify"
) -> None:
    """TICKET_CREATED → 信息核验（核验通过自动进入 PROCESSING）"""
    if not await _guard(session, event, consumer):
        return
    await VerifyService(session, publisher, get_order_client(), get_user_client()).verify(event)


async def handle_triage(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "triage"
) -> None:
    """INFO_VERIFY_SUCCESS → 分诊路由（零 LLM）→ 按路由分流：
    SIMPLE → 模板化决策；GREY → 直接轻人工；COMPLEX → Agent 队列；
    shadow 模式 → 只记录路由，仍走旧 LLM 单步（灰度评估用）。
    """
    if not await _guard(session, event, consumer):
        return
    from app.domain.enums import RouteDecision, TicketStatus
    from app.modules.triage.config_repo import RouteConfigRepository
    from app.modules.triage.service import TriageService
    from app.modules.triage.template_decision import TemplateDecision

    result = await TriageService(session, publisher).route(event)
    params = await RouteConfigRepository().get(session)
    if params.get("mode") == "shadow":
        stage_event(
            session,
            DomainEvent(
                EventType.TICKET_LEGACY_JUDGE,
                event.ticket_id,
                payload={"route": result.route.value},
            ),
        )
        return

    ticket = await TicketRepository().get(session, event.ticket_id)
    if ticket is None or ticket.status != TicketStatus.PROCESSING:
        return

    if result.route == RouteDecision.SIMPLE:
        from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

        snapshot = await OrderSnapshotRepository().get(session, ticket.ticket_id)
        action, amount, note = await TemplateDecision().decide(
            session, ticket, snapshot.order_json if snapshot else None
        )
        before = ticket.snapshot()
        ticket.recommend_result = action
        ticket.prompt_version = "template-v1"
        ticket.touch()
        await TicketRepository().persist(session, ticket)
        await record_audit(
            session, ticket, "AUTO_DECIDED", SYSTEM,
            before=before, note=f"模板决策: {note}；route={result.route.value}",
        )
        stage_event(
            session,
            DomainEvent(
                EventType.AI_JUDGE_FINISHED,
                ticket.ticket_id,
                payload={
                    "recommend_action": action.value,
                    "recommend_amount": str(amount),
                    "risk_tags": ["template"],
                    "route": result.route.value,
                },
            ),
        )
    elif result.route == RouteDecision.GREY:
        from datetime import timedelta

        before = ticket.snapshot()
        ticket.transition(
            TicketStatus.PENDING_REVIEW,
            "system_agent",
            OperatorRole.SYSTEM_AGENT,
            risk_level="MEDIUM",
            expire_time=utc_now() + timedelta(hours=4),
        )
        await TicketRepository().persist(session, ticket)
        await record_audit(
            session, ticket, "ROUTE_GREY", SYSTEM,
            before=before, note=f"分诊灰区转轻人工；score={result.score}",
        )
        stage_event(
            session,
            DomainEvent(
                EventType.TICKET_PENDING_REVIEW,
                ticket.ticket_id,
                payload={"reason": "分诊灰区-轻人工", "risk_level": "MEDIUM"},
            ),
        )
    else:
        # COMPLEX：进 Agent 取证队列（低频高价值，独立队列不占主链路）
        stage_event(
            session,
            DomainEvent(
                EventType.TICKET_AGENT_DISPATCHED,
                ticket.ticket_id,
                payload={"route": result.route.value, "score": result.score},
            ),
        )


async def handle_agent_dispatched(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "agent_complex"
) -> None:
    """复杂纠纷单：Agent 多步取证（订单/物流/历史/知识库）→ 证据包 + 裁决建议"""
    if not await _guard(session, event, consumer):
        return
    llm = LLMClient(get_settings().llm)
    try:
        from app.modules.agent.service import AgentService

        await AgentService(session, publisher, llm).gather(event)
    finally:
        await llm.close()


async def handle_legacy_judge(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "ai_judge"
) -> None:
    """shadow 模式：旧的 LLM 单步裁决（灰度评估路由准确率用）"""
    if not await _guard(session, event, consumer):
        return
    llm = LLMClient(get_settings().llm)
    try:
        await JudgeService(session, publisher, llm).judge(event)
    finally:
        await llm.close()


async def handle_ai_judged(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "risk_eval"
) -> None:
    """AI_JUDGE_FINISHED → 风控硬规则评估（资损守门员，独立于 LLM）"""
    if not await _guard(session, event, consumer):
        return
    await RiskService(session, publisher).evaluate(event)


async def handle_ticket_approved(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "fund_exec"
) -> None:
    """TICKET_APPROVED（自动审批/人工同意）→ 发起赔付（fund_id 幂等）"""
    if not await _guard(session, event, consumer):
        return
    await FundService(session, publisher, get_fund_client()).exec_payout(event)


async def handle_fund_callback(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "fund_callback"
) -> None:
    """FUND_CALLBACK_RECEIVED → 收敛工单状态（SUCCESS→SUCCESS_CLOSED / FAILED→FUND_FAILED）"""
    if not await _guard(session, event, consumer):
        return
    await FundService(session, publisher, get_fund_client()).apply_callback(event)


async def handle_notify(
    session: AsyncSession, publisher: EventPublisher, event: DomainEvent, consumer: str = "notify"
) -> None:
    """各类状态事件 → 通知买家（弱一致，失败有限重试；窗口合并排定发送）"""
    if not await _guard(session, event, consumer):
        return
    from app.infrastructure.db import SessionLocal

    await NotifyService(
        session, publisher, get_notify_client(), session_factory=SessionLocal
    ).handle_event(event)


def is_unrecoverable(exc: Exception) -> bool:
    """不可恢复异常（工单不存在/非法状态/领域规则）：直接确认不重试，避免毒消息循环"""
    return isinstance(exc, (DomainException, TicketNotFoundException))
