"""数据保留（归档/清理）：防止 outbox 与 Agent 步骤表无限膨胀。

原则：
- **只删已经投递成功的事件**（`sent_at` 非空）：未投递/死信一律保留，避免把待处理事件清掉；
- **只删已结束的 Agent 运行**的步骤：RUNNING 的步骤在排查中还有用；
- 默认窗口不激进（outbox 7 天 / Agent 步骤 30 天），可在配置里覆盖；
- 审计日志**永不清理**（它是合规与复盘依据，只增不改）。
"""
import logging
from datetime import timedelta
from typing import Any, cast

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now_naive
from app.infrastructure.models import (
    TicketAgentRunModel,
    TicketAgentStepModel,
    TicketEventOutboxModel,
)

log = logging.getLogger(__name__)


async def purge_old_records(session: AsyncSession) -> dict[str, int]:
    """清理已投递的 outbox 与已结束运行的 Agent 步骤，返回删除行数"""
    settings = get_settings()
    now = utc_now_naive()
    outbox_days = int(getattr(settings, "retention_outbox_days", 7) or 7)
    step_days = int(getattr(settings, "retention_agent_step_days", 30) or 30)

    outbox_before = now - timedelta(days=outbox_days)
    outbox_res = cast(
        "CursorResult[Any]",
        await session.execute(
            delete(TicketEventOutboxModel).where(
                TicketEventOutboxModel.sent_at.is_not(None),
                TicketEventOutboxModel.created_at < outbox_before,
            )
        ),
    )

    step_before = now - timedelta(days=step_days)
    finished_runs = select(TicketAgentRunModel.id).where(
        TicketAgentRunModel.status.in_(("DONE", "FAILED", "SKIPPED"))
    )
    step_res = cast(
        "CursorResult[Any]",
        await session.execute(
            delete(TicketAgentStepModel).where(
                TicketAgentStepModel.created_at < step_before,
                TicketAgentStepModel.run_id.in_(finished_runs),
            )
        ),
    )
    stats = {
        "outbox_deleted": int(outbox_res.rowcount or 0),
        "agent_steps_deleted": int(step_res.rowcount or 0),
    }
    if any(stats.values()):
        log.info("retention purge: %s", stats)
    return stats
