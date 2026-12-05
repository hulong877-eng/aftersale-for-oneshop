"""AI 裁决服务：编排 LLM 判定并落库（docs/03 模块4）

要点：
- LLM 原始输出、prompt 版本写入审计（错判复盘可复现）
- LLM 失败/输出非法 → recommend_action=REVIEW 强制人工，绝不吞异常
- 裁决结果持久化后发布 AI_JUDGE_FINISHED（风控消费）
"""
import logging
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.actor import SYSTEM
from app.domain.enums import (
    EventType,
    RecommendAction,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import EvidenceModel
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.aijudge.client import JudgeFailed, LLMClient
from app.modules.aijudge.prompts import DEFAULT_PROMPT_VERSION
from app.modules.aijudge.schema import JudgeResult

_SYSTEM = "system_agent"
log = logging.getLogger(__name__)


class JudgeService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher,
        llm: LLMClient,
        rate_limiter=None,
        locker=None,
    ) -> None:
        self.session = session
        self.publisher = publisher
        self.llm = llm
        if rate_limiter is None:
            from app.infrastructure.rate_limit import TokenBucketLimiter

            rate_limiter = TokenBucketLimiter()
        if locker is None:
            from app.infrastructure.rate_limit import RedisLock

            locker = RedisLock()
        self.rate_limiter = rate_limiter
        self.locker = locker
        self.repo = TicketRepository()
        self.snapshot_repo = OrderSnapshotRepository()

    async def judge(self, event: DomainEvent) -> None:
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        if ticket.is_stale_event(event.occurred_at):
            return
        # 防并发重复裁决：只允许 PROCESSING 状态工单被裁决（状态机白名单天然兜底）
        if ticket.status != TicketStatus.PROCESSING:
            return
        # 结果幂等：裁决不改状态，重复投递时状态仍是 PROCESSING，
        # 仅靠 Redis 锁只能防并发、防不住重放 —— 已出过结论就直接跳过，避免重复烧钱
        if ticket.recommend_result is not None:
            return

        snapshot = await self.snapshot_repo.get(self.session, ticket.ticket_id)
        evidence = await self._load_evidence(ticket.ticket_id)

        # 同工单请求合并：只允许一个进行中的裁决任务（重复事件直接跳过，防重复花钱调 LLM）
        judge_lock = await self.locker.acquire(f"judge:{ticket.ticket_id}", ttl_seconds=90)
        if judge_lock is None:
            log.info("judge skipped: another task is judging ticket=%s", ticket.ticket_id)
            return
        try:
            await self._do_judge(ticket, event, snapshot, evidence)
        finally:
            await self.locker.release(f"judge:{ticket.ticket_id}", judge_lock)

    async def _do_judge(
        self,
        ticket: Ticket,
        event: DomainEvent,
        snapshot,
        evidence: list[dict],
    ) -> None:
        prompt_version = DEFAULT_PROMPT_VERSION
        result: JudgeResult | None = None
        error_note: str | None = None
        try:
            # LLM 调用配额：全局 QPS + 单用户分钟限额（防羊毛党薅模型费用，docs 高并发章节）
            from app.core.config import get_settings
            from app.infrastructure.rate_limit import build_llm_buckets

            global_bucket, user_bucket = build_llm_buckets(get_settings())
            allowed = await self.rate_limiter.allow("rate:llm:global", global_bucket)
            if allowed:
                allowed = await self.rate_limiter.allow(
                    f"rate:llm:{ticket.buyer_id}", user_bucket, window=120
                )
            if not allowed:
                raise JudgeFailed("LLM 调用限流，强制人工")
            result = await self.llm.judge(
                prompt_version,
                ticket.claim_type.value,
                Decimal(str(ticket.claim_amount)),
                await self._load_description(ticket),
                snapshot.order_json if snapshot else None,
                evidence,
            )
        except JudgeFailed as exc:
            # LLM 失败 → 强制人工（不无限重试，消费端有限重试后进 DLX）
            error_note = f"LLM 调用失败，强制人工: {exc}"
            result = JudgeResult(
                claim_type=ticket.claim_type,
                evidence_score=0.0,
                recommend_amount=Decimal("0"),
                recommend_action=RecommendAction.REVIEW,
                risk_reason=error_note,
                risk_tags=["llm_failed"],
                summary="LLM 调用失败，转人工复核",
            )

        before = ticket.snapshot()
        ticket.recommend_result = result.recommend_action
        ticket.prompt_version = prompt_version
        ticket.touch()  # 无状态变更的内容更新：乐观锁版本保护
        # 状态不变（仍 PROCESSING），统一 persist 通道落库
        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "AI_JUDGED", before, result, error_note)
        stage_event(
            self.session,
            DomainEvent(
                EventType.AI_JUDGE_FINISHED,
                ticket.ticket_id,
                payload={
                    "recommend_action": result.recommend_action.value,
                    "recommend_amount": str(result.recommend_amount),
                    "risk_tags": result.risk_tags,
                },
            ),
        )
        await self.session.flush()

    async def _load_evidence(self, ticket_id: str) -> list[dict]:
        """证据结构化传入 prompt：类型 + 内容 + 附件 URL（真实模型据此评估可信度）"""
        rows = await self.session.scalars(
            select(EvidenceModel).where(EvidenceModel.ticket_id == ticket_id)
        )
        return [
            {
                "type": r.type,
                "content": r.content,
                "file_urls": r.file_urls or [],
            }
            for r in rows
        ]

    async def _load_description(self, ticket: Ticket) -> str:
        """工单描述：读工单主表字段（审计只追加，不作为业务数据源）"""
        return ticket.user_description or ""

    async def _audit(
        self,
        ticket: Ticket,
        action: str,
        before: dict,
        result: JudgeResult,
        error_note: str | None,
    ) -> None:
        await record_audit(
            self.session,
            ticket,
            action,
            SYSTEM,
            before=before,
            llm_raw_json=result.model_dump(mode="json") if not error_note else None,
            note=error_note or ticket.prompt_version,
        )
