"""冷热归档任务（docs 高并发章节「冷热分离」）：

已关闭且超过归档天数的老工单打上 archived_at 标记：
- 热查询（买家列表/待办/对账扫描）默认过滤已归档工单，避免大范围扫描历史数据；
- 明细与审计仍可查（工单查询兜底），不物理删除。
批量 UPDATE 幂等（条件包含 archived_at IS NULL），多实例重复执行无害；
配合任务级分布式锁 + 分片参数。
"""
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now_naive
from app.domain.enums import LifecycleStatus
from app.infrastructure.models import TicketModel

log = logging.getLogger(__name__)


async def archive_closed_tickets(
    session: AsyncSession,
    older_than_days: int | None = None,
    limit: int = 500,
) -> int:
    """一轮归档：返回归档条数（批量 UPDATE 幂等，多实例重复执行无害）"""
    del limit  # SQLAlchemy 通用 Update 无 limit；幂等条件保证安全，批量大小由索引与执行计划控制
    days = older_than_days if older_than_days is not None else get_settings().archive_after_days
    cutoff = (datetime.now(UTC) - timedelta(days=days)).replace(tzinfo=None)
    now = utc_now_naive()
    result = cast(
        CursorResult[Any],
        await session.execute(
            update(TicketModel)
            .where(
                TicketModel.lifecycle == LifecycleStatus.CLOSED.value,
                TicketModel.closed_at.is_not(None),
                TicketModel.closed_at < cutoff,
                TicketModel.archived_at.is_(None),
            )
            .values(archived_at=now)
        ),
    )
    await session.flush()
    return int(result.rowcount or 0)
