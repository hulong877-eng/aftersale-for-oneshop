"""Agent 运行与步骤的持久化仓储。

幂等约定：
- (ticket_id, round_no) 唯一：同一条消息重投只会复用同一个 run；
- (run_id, step_no) 唯一：同一轮的同一步骤不会被重复写入；
- 这两条是「重投不重复执行/不重复计费」的落地点。
"""
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.models import TicketAgentRunModel, TicketAgentStepModel

MAX_RESULT_CHARS = 16_000  # 单步结果上限：超出只留摘要（原文仍可从业务表/上游取）


def _shrink(result: object) -> object:
    if result is None:
        return None
    try:
        size = len(json.dumps(result, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return {"truncated": True, "reason": "unserializable"}
    if size <= MAX_RESULT_CHARS:
        return result
    return {"truncated": True, "size": size}


class AgentRunRepository:
    async def get(self, session: AsyncSession, run_id: int) -> TicketAgentRunModel | None:
        return await session.get(TicketAgentRunModel, run_id)

    async def get_by_ticket(
        self, session: AsyncSession, ticket_id: str, round_no: int
    ) -> TicketAgentRunModel | None:
        return await session.scalar(
            select(TicketAgentRunModel).where(
                TicketAgentRunModel.ticket_id == ticket_id,
                TicketAgentRunModel.round_no == round_no,
            )
        )

    async def start(
        self,
        session: AsyncSession,
        ticket_id: str,
        round_no: int,
        *,
        model: str | None,
        prompt_version: str | None,
        deadline_at=None,
    ) -> TicketAgentRunModel:
        """开启（或复用）一轮 Agent 运行。已存在则原样返回，绝不新建第二条。"""
        existing = await self.get_by_ticket(session, ticket_id, round_no)
        if existing is not None:
            return existing
        row = TicketAgentRunModel(
            ticket_id=ticket_id,
            round_no=round_no,
            status="RUNNING",
            step_count=0,
            model=model,
            prompt_version=prompt_version,
            deadline_at=deadline_at,
        )
        session.add(row)
        await session.flush()
        return row

    async def add_step(
        self,
        session: AsyncSession,
        run: TicketAgentRunModel,
        *,
        step_no: int,
        tool: str,
        args_hash: str | None,
        args_json: dict | None,
        result_json: dict | list | None,
        ok: bool,
        latency_ms: int,
        error: str | None = None,
    ) -> TicketAgentStepModel | None:
        """写一步。同 (run, step_no) 已存在时直接返回 None（幂等，不重复执行）。"""
        exists = await session.scalar(
            select(TicketAgentStepModel.id).where(
                TicketAgentStepModel.run_id == run.id,
                TicketAgentStepModel.step_no == step_no,
            )
        )
        if exists is not None:
            return None
        row = TicketAgentStepModel(
            run_id=run.id,
            step_no=step_no,
            tool=tool,
            args_hash=args_hash,
            args_json=args_json,
            result_json=_shrink({"ok": True, "data": result_json}) if ok else result_json,
            ok=ok,
            latency_ms=latency_ms,
            error=(error or "")[:255] or None,
        )
        session.add(row)
        run.step_count = max(run.step_count or 0, step_no)
        await session.flush()
        return row

    async def finish(
        self,
        session: AsyncSession,
        run: TicketAgentRunModel,
        *,
        status: str,
        error: str | None = None,
        finished_at=None,
    ) -> None:
        from datetime import UTC, datetime

        run.status = status
        run.error = (error or "")[:255] or None
        run.finished_at = finished_at or datetime.now(UTC).replace(tzinfo=None)
        await session.flush()

    async def steps(
        self, session: AsyncSession, run_id: int
    ) -> list[TicketAgentStepModel]:
        return list(
            await session.scalars(
                select(TicketAgentStepModel)
                .where(TicketAgentStepModel.run_id == run_id)
                .order_by(TicketAgentStepModel.step_no)
            )
        )
