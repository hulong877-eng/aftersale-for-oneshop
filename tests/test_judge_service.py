"""AI 裁决服务测试：Mock 裁决、LLM 失败强制人工、审计留痕（docs/03 模块4 验收）"""
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import LLMSettings
from app.domain.enums import ClaimType, EventType, OperatorRole, RecommendAction, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.aijudge.client import JudgeFailed, LLMClient
from app.modules.aijudge.service import JudgeService
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


class FailingLLM(LLMClient):
    """强制失败的 LLM：验证降级强制人工路径"""

    def __init__(self) -> None:
        super().__init__(LLMSettings(mock=False))

    async def judge(self, *args, **kwargs):
        raise JudgeFailed("模拟 LLM 超时")


async def setup_processing_ticket(session) -> Ticket:
    repo = TicketRepository()
    t = Ticket(
        ticket_id="AS2026120100000001",
        apply_no="AP_JUDGE_1",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=59.9,
        trace_id="tr1",
        user_description="商品有划痕，与描述不符，申请退款",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    await repo.add(session, t)
    # 描述存于 CREATED 审计 note（裁决服务据此构造 prompt）
    session.add(
        AuditLogModel(
            ticket_id=t.ticket_id,
            action="CREATED",
            to_status=TicketStatus.INIT.value,
            operator_id="buyer_1",
            operator_role=OperatorRole.BUYER.value,
            note="商品有划痕，与描述不符，申请退款",
        )
    )
    from app.infrastructure.models import EvidenceModel

    session.add(
        EvidenceModel(
            ticket_id=t.ticket_id,
            seq_no=1,
            type="TEXT",
            content="收到的商品有明显划痕",
            created_by="buyer_1",
        )
    )
    await OrderSnapshotRepository().add(
        session,
        t.ticket_id,
        {"order_id": "ORD-1001", "paid_amount": 59.9},
        {"buyer_id": "buyer_1"},
        {"passed": True},
    )
    await session.commit()
    return t


def make_event() -> DomainEvent:
    return DomainEvent(
        EventType.INFO_VERIFY_SUCCESS,
        "AS2026120100000001",
        payload={},
        occurred_at=datetime.now(UTC),
    )


async def test_mock_judge_approve_and_audit(session):
    pub = FakePublisher()
    await setup_processing_ticket(session)
    svc = JudgeService(session, pub, LLMClient(LLMSettings(mock=True)))
    await svc.judge(make_event())

    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.recommend_result == RecommendAction.APPROVE
    from app.modules.aijudge.prompts import DEFAULT_PROMPT_VERSION

    assert t.prompt_version == DEFAULT_PROMPT_VERSION
    assert t.status == TicketStatus.PROCESSING  # 状态不变，风控阶段流转
    assert [e.event_type for e in await outbox_events(session)] == [EventType.AI_JUDGE_FINISHED]

    # 审计包含 LLM 原始输出（按 action 查询，避免依赖自增 id 顺序）
    audit = await session.scalar(
        select(AuditLogModel).where(AuditLogModel.action == "AI_JUDGED")
    )
    assert audit is not None
    assert audit.llm_raw_json["recommend_action"] == "APPROVE"
    assert audit.operator_role == "SYSTEM_AGENT"


async def test_llm_failure_forces_review(session):
    pub = FakePublisher()
    await setup_processing_ticket(session)
    svc = JudgeService(session, pub, FailingLLM())
    await svc.judge(make_event())

    t = await TicketRepository().get(session, "AS2026120100000001")
    assert t.recommend_result == RecommendAction.REVIEW  # 强制人工
    audit = await session.scalar(
        select(AuditLogModel).where(AuditLogModel.action == "AI_JUDGED")
    )
    assert "LLM 调用失败" in (audit.note or "")


async def test_judge_skips_non_processing_ticket(session):
    pub = FakePublisher()
    t = await setup_processing_ticket(session)
    # 工单已被人工处理过（模拟晚到事件/重复消费），裁决应跳过
    repo = TicketRepository()
    t.transition(TicketStatus.REJECTED_CLOSED, "cs_01", OperatorRole.CS)
    await repo.persist(session, t)
    await session.commit()

    svc = JudgeService(session, pub, LLMClient(LLMSettings(mock=True)))
    await svc.judge(make_event())
    assert (await outbox_events(session)) == []  # 未重复发布事件
