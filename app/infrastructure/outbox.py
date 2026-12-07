"""事务性发件箱：业务只登记事件（与业务写同事务），投递由唯一投递器负责。

约定（防止误标 sent_at）：
- 业务层不得调用 publisher；只调用 `stage_event(session, event)`；
- 投递器 `deliver_pending` 使用不带降级的 raw publisher：发送失败必须抛异常，
  失败累加 attempts；达到上限转死事件（dead_lettered_at），由管理端人工重投；
- MQ 关闭环境下不投递、不置 sent_at（避免"没发"被标成"已发"）。
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now_naive
from app.domain.enums import EventType
from app.domain.events import DomainEvent
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import TicketEventOutboxModel

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 10
# 指数退避：5s,10s,20s…最多 5 分钟。避免 MQ 抖动一分钟就把整批事件打成死信。
BACKOFF_BASE_SECONDS = 5
BACKOFF_MAX_SECONDS = 300


def _next_retry_at(attempts: int) -> datetime:
    delay = min(BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0)), BACKOFF_MAX_SECONDS)
    return utc_now_naive() + timedelta(seconds=delay)


def stage_event(session: AsyncSession, event: DomainEvent) -> None:
    """在业务事务内登记事件（不发送）。"""
    session.add(
        TicketEventOutboxModel(
            event_id=event.event_id,
            event_type=event.event_type.value,
            ticket_id=event.ticket_id,
            routing_key=None,
            payload=event.to_message(),
        )
    )


async def deliver_pending(
    session: AsyncSession, publisher: EventPublisher, limit: int = 100
) -> tuple[int, int, int]:
    """投递未发送事件（唯一投递入口）：返回 (成功数, 剩余可重试数, 死事件数)。

    失败的行保留 sent_at=NULL 供下一轮重试；达到 MAX_ATTEMPTS 的转死事件。
    """
    rows = list(
        await session.scalars(
            select(TicketEventOutboxModel)
            .where(
                TicketEventOutboxModel.sent_at.is_(None),
                TicketEventOutboxModel.dead_lettered_at.is_(None),
                or_(
                    TicketEventOutboxModel.next_retry_at.is_(None),
                    TicketEventOutboxModel.next_retry_at <= utc_now_naive(),
                ),
            )
            .order_by(TicketEventOutboxModel.id)
            .limit(limit)
        )
    )
    sent = 0
    now = utc_now_naive()
    for row in rows:
        try:
            message = row.payload or {}
            try:
                occurred = datetime.fromisoformat(message["occurred_at"])
            except (KeyError, ValueError):
                # occurred_at 缺失/非法：若用 now() 兜底，晚到消息保护会失效，
                # 可能把已复核的工单打回旧状态。直接死信，人工排查重投。
                row.attempts += 1
                row.dead_lettered_at = now
                from app.infrastructure.metrics import dead_letter_total

                dead_letter_total.labels(source="outbox_invalid").inc()
                log.error("outbox row has invalid occurred_at, dead-lettered event=%s", row.event_id)
                continue
            event = DomainEvent(
                EventType(row.event_type),
                row.ticket_id,
                event_id=row.event_id,
                payload=message.get("payload", {}),
                trace_id=message.get("trace_id"),
                occurred_at=occurred,
            )
            await publisher.publish(event, routing_key=row.routing_key)
        except Exception as exc:
            # 逐行隔离：脏枚举/脏 payload 只死这一行，不影响整轮投递
            row.attempts += 1
            row.next_retry_at = _next_retry_at(row.attempts)
            log.warning(
                "outbox deliver failed event=%s attempts=%s err=%s", row.event_id, row.attempts, exc
            )
            if row.attempts >= MAX_ATTEMPTS:
                from app.infrastructure.metrics import dead_letter_total

                row.dead_lettered_at = now  # 转死事件：等人工重投，不再自动重试
                dead_letter_total.labels(source="outbox").inc()
                log.error("outbox event dead-lettered event=%s ticket=%s", row.event_id, row.ticket_id)
            continue
        row.sent_at = now
        sent += 1
    await session.flush()
    from sqlalchemy import func

    pending = int(
        (
            await session.scalar(
                select(func.count()).where(
                    TicketEventOutboxModel.sent_at.is_(None),
                    TicketEventOutboxModel.dead_lettered_at.is_(None),
                )
            )
        )
        or 0
    )
    dead = int(
        (
            await session.scalar(
                select(func.count()).where(TicketEventOutboxModel.dead_lettered_at.is_not(None))
            )
        )
        or 0
    )
    return sent, pending, dead
