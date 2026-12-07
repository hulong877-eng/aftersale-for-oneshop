"""Agent 取证服务（复杂纠纷单专用，低频高价值）。

形态：**预算化多步取证循环**（见 loop.py）——模型通过 function calling 自主决定
查物流 / 查历史 / 检索引擎知识库，最多 max_steps 步，每一步都持久化到
ticket_agent_step，可回放、可审计、重投不重复执行。

边界（不变）：
- 工具全只读，且只取本工单范围内的数据；
- 模型只产出受 schema 约束的裁决建议（recommend_*），最终放行仍由风控硬规则与人工；
- 预算/熔断/输出不合法 → 一律收敛 REVIEW 转人工，绝不卡链路。
"""
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now_naive
from app.domain.actor import SYSTEM
from app.domain.enums import EventType, RecommendAction, TicketStatus
from app.domain.events import DomainEvent
from app.domain.exceptions import TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import TicketAgentEvidenceModel
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.agent_repo import AgentRunRepository
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.agent.budget import AgentBudget
from app.modules.agent.clients import KnowledgeClient, LogisticsClient
from app.modules.agent.loop import run_loop, summarize
from app.modules.agent.tools import (
    TOOLS,
    ToolContext,
    ToolOutcome,
    args_fingerprint,
    execute,
)
from app.modules.aijudge.client import LLMClient
from app.modules.aijudge.prompts import DEFAULT_PROMPT_VERSION

log = logging.getLogger(__name__)
_SYSTEM = "system_agent"


class AgentService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher,
        llm: LLMClient,
        logistics: LogisticsClient | None = None,
        knowledge: KnowledgeClient | None = None,
        budget: AgentBudget | None = None,
    ) -> None:
        self.session = session
        self.publisher = publisher
        self.llm = llm
        self.logistics = logistics or LogisticsClient()
        self.knowledge = knowledge or KnowledgeClient()
        self.repo = TicketRepository()
        self.runs = AgentRunRepository()
        self.snapshot_repo = OrderSnapshotRepository()
        self.budget = budget  # 可注入（测试/预算定制）

    async def gather(self, event: DomainEvent) -> None:
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        if ticket.status != TicketStatus.PROCESSING:
            return
        # 结果幂等：已出过结论就不再重复取证（防重复消费重复烧钱）
        if ticket.recommend_result is not None:
            return

        budget = self.budget or AgentBudget(self.session)
        skip_reason = await budget.skip_reason(ticket)
        round_no = ticket.appeal_count or 0
        run = await self.runs.start(
            self.session,
            ticket.ticket_id,
            round_no,
            model=getattr(self.llm, "model", None),
            prompt_version=f"agent-{DEFAULT_PROMPT_VERSION}",
            deadline_at=utc_now_naive()
            + timedelta(seconds=budget.deadline_seconds),
        )
        if run.status in ("DONE", "FAILED", "SKIPPED"):
            return  # 这一轮已处理过（消息重投）
        if skip_reason:
            return await self._skip_with_review(ticket, run, skip_reason)

        snapshot = await self.snapshot_repo.get(self.session, ticket.ticket_id)
        order_pack: dict | None = snapshot.order_json if snapshot else None
        description = ticket.user_description or ""
        ctx = ToolContext(
            session=self.session,
            ticket=ticket,
            order=order_pack,
            description=description,
            logistics=self.logistics,
            knowledge=self.knowledge,
        )

        step_no = 0
        step_rows: list[dict] = []

        async def call_tool(name: str, args: dict) -> ToolOutcome:
            """执行一个工具并落一步明细；越权单独审计，失败由循环继续（证据缺失）"""
            nonlocal step_no
            step_no += 1
            outcome = await execute(ctx, name, args)
            await self.runs.add_step(
                self.session,
                run,
                step_no=step_no,
                tool=name,
                args_hash=args_fingerprint(args),
                args_json=args,
                result_json=(
                    outcome.result
                    if isinstance(outcome.result, dict | list)
                    else {"value": outcome.result}
                ),
                ok=outcome.ok,
                latency_ms=outcome.latency_ms,
                error=outcome.error,
            )
            if outcome.violation:
                await record_audit(
                    self.session,
                    ticket,
                    "TOOL_ARG_VIOLATION",
                    SYSTEM,
                    note=f"{name}: {outcome.error}",
                )
            step_rows.append(
                {"step_no": step_no, "tool": name, "ok": outcome.ok, "latency_ms": outcome.latency_ms}
            )
            return outcome

        # 初始证据：买家自己提交的材料（其余证据由模型按需取证）
        initial_evidence = await self._load_evidence(ticket.ticket_id)

        await budget.consume()
        loop_outcome = await run_loop(
            llm=self.llm,
            prompt_version=DEFAULT_PROMPT_VERSION,
            claim_type=ticket.claim_type.value,
            claim_amount=Decimal(str(ticket.claim_amount)),
            description=description,
            order=order_pack,
            evidence=initial_evidence,
            call_tool=call_tool,
            max_steps=budget.max_steps,
            max_tool_calls=budget.max_tool_calls,
            deadline_seconds=budget.deadline_seconds,
        )

        result = loop_outcome.result
        error_note = None if loop_outcome.stopped == "final" else loop_outcome.error
        assert result is not None  # 循环保证有结果（fallback 也是 JudgeResult）

        # 证据包保留稳定键（logistics/kb_hits/history）：卷宗与复盘模块按这些键读取
        pack = {
            "order": order_pack,
            "logistics": loop_outcome.tool_results.get("get_logistics_track"),
            "kb_hits": loop_outcome.tool_results.get("search_policy_kb"),
            "history": loop_outcome.tool_results.get("get_buyer_history"),
            "stopped": loop_outcome.stopped,
            "steps": step_rows,
            "tool_results": {
                k: v for k, v in list(loop_outcome.tool_results.items())[:10]
            },
            "summary": summarize(loop_outcome),
            "gathered_at": datetime.now(UTC).isoformat(),
        }

        # ---- 落库：推荐结果 + 证据包 + 审计 ----
        before = ticket.snapshot()
        ticket.recommend_result = result.recommend_action
        ticket.prompt_version = f"agent-{DEFAULT_PROMPT_VERSION}"
        ticket.touch()
        await self.repo.persist(self.session, ticket)
        # 证据包按工单唯一：重复取证（重投/人工重跑/appeal 后再派发）必须覆盖而不是插入，
        # 否则会撞主键 → 消费失败 → 事件进死信（工单反而没结论）。
        evidence_row = await self.session.get(
            TicketAgentEvidenceModel, (ticket.ticket_id, round_no)
        )
        if evidence_row is None:
            self.session.add(
                TicketAgentEvidenceModel(
                    ticket_id=ticket.ticket_id,
                    round_no=round_no,
                    pack=pack,
                    model=getattr(self.llm, "model", None),
                    prompt_version=DEFAULT_PROMPT_VERSION,
                )
            )
        else:
            # 同一轮重投：覆盖本轮证据包（不同轮次各自留档）
            evidence_row.pack = pack
            evidence_row.model = getattr(self.llm, "model", None)
            evidence_row.prompt_version = DEFAULT_PROMPT_VERSION
        await record_audit(
            self.session,
            ticket,
            "AI_JUDGED",
            SYSTEM,
            before=before,
            llm_raw_json=result.model_dump(mode="json"),
            note=(
                f"agent {loop_outcome.stopped}: steps={len(step_rows)} "
                f"tools={[s['tool'] for s in step_rows]}"
            ),
        )
        await self.runs.finish(
            self.session,
            run,
            status="DONE" if loop_outcome.stopped == "final" else "FAILED",
            error=error_note,
        )
        stage_event(
            self.session,
            DomainEvent(
                EventType.AI_JUDGE_FINISHED,
                ticket.ticket_id,
                payload={
                    "recommend_action": result.recommend_action.value,
                    "recommend_amount": str(result.recommend_amount),
                    "risk_tags": result.risk_tags,
                    "route": "COMPLEX",
                },
            ),
        )
        await self.session.flush()

    async def _skip_with_review(self, ticket: Ticket, run, reason: str) -> None:
        """预算/熔断触发：不调模型，直接产出 REVIEW 建议并留痕（不阻塞链路）"""
        before = ticket.snapshot()
        ticket.recommend_result = RecommendAction.REVIEW
        ticket.prompt_version = "agent-skipped"
        ticket.touch()
        await self.repo.persist(self.session, ticket)
        await record_audit(self.session, ticket, "AGENT_SKIPPED", SYSTEM, before=before, note=reason)
        await self.runs.finish(self.session, run, status="SKIPPED", error=reason)
        stage_event(
            self.session,
            DomainEvent(
                EventType.AI_JUDGE_FINISHED,
                ticket.ticket_id,
                payload={
                    "recommend_action": RecommendAction.REVIEW.value,
                    "recommend_amount": "0",
                    "risk_tags": ["agent_skipped"],
                    "route": "COMPLEX",
                },
            ),
        )
        await self.session.flush()

    async def _load_evidence(self, ticket_id: str) -> list[dict]:
        from sqlalchemy import select

        from app.infrastructure.models import EvidenceModel

        rows = list(
            await self.session.scalars(
                select(EvidenceModel).where(EvidenceModel.ticket_id == ticket_id)
            )
        )
        return [{"type": r.type, "content": r.content, "file_urls": r.file_urls or []} for r in rows]

    @staticmethod
    def tool_names() -> list[str]:
        """可用于观测/文档的工具清单（只读）"""
        return sorted(TOOLS)

