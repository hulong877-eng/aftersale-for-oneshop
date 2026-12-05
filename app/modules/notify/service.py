"""通知服务（docs/03 模块8 + 高并发章节「通知风暴治理」）：

- 弱一致性 + 幂等：同一工单同一通知类型只发一次，允许最终丢失（工单查询兜底）
- 批量合并（窗口化）：同一买家同一通知类型在合并窗口内的多条状态变更，
  只推「最后一条」——进程内定时器排定发送（窗口内持续覆盖内容）；
  worker 重启丢失的排定由 PENDING 记录清扫任务兜底重发
- 发送失败：标记 FAILED，由清扫任务周期性重试（有限次数语义由 retry_count 与告警承载）
"""
import asyncio
import logging
from collections.abc import Callable
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import EventType
from app.domain.events import DomainEvent
from app.domain.exceptions import ExternalDependencyException
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import NotifyRecordModel, TicketModel
from app.infrastructure.redis_store import RedisStore, get_redis_store
from app.modules.notify.client import NotifyClient

log = logging.getLogger(__name__)

_DEBOUNCE_TTL = 30  # 合并窗口（> 排定延迟，保证发送任务先落地）
DEFAULT_MERGE_DELAY = 5.0  # 排定发送延迟（窗口内合并）

_Template = Callable[[dict], tuple[str, str]]

# 事件 → 通知模板（buyer 视角文案）
_TEMPLATES: dict[EventType, _Template] = {
    EventType.INFO_VERIFY_FAILED: lambda p: ("核验未通过", f"您的售后申请未通过核验：{p.get('reason', '')}"),
    EventType.TICKET_PENDING_REVIEW: lambda p: (
        "进入人工复核",
        f"您的售后申请已进入人工复核（{p.get('risk_level', '')}），请耐心等待",
    ),
    EventType.TICKET_APPROVED: lambda p: ("审批通过", "您的售后申请已通过，赔付即将到账"),
    EventType.TICKET_RETURN_RECEIVED: lambda p: (
        "退货已签收", "您的退货已签收，退款将在 1-3 个工作日内到账"
    ),
    EventType.TICKET_REJECTED: lambda p: ("申请驳回", "您的售后申请未通过审核"),
    EventType.FUND_CALLBACK_RECEIVED: lambda p: (
        "赔付到账",
        f"赔付金额 {Decimal(str(p.get('amount', 0)))} 元已到账",
    )
    if p.get("status") == "SUCCESS"
    else ("赔付失败", "赔付执行失败，客服将为您跟进处理"),
    EventType.EVIDENCE_RESUBMITTED: lambda p: (
        "证据已收到",
        "您补充的证据已收到，工单已重新进入判定流程",
    ),
    EventType.TICKET_APPEALED: lambda p: (
        "申诉已受理",
        "您的申诉已受理，工单已重新进入处理流程" + ("（已升级专家）" if p.get("escalated") else ""),
    ),
    EventType.TICKET_TIMEOUT_ESCALATED: lambda p: (
        "工单升级",
        "您的售后工单已升级至专家处理，请耐心等待",
    ),
}


def template_event_types() -> set[EventType]:
    """通知模板覆盖的事件集合（供事件契约启动自检）"""
    return set(_TEMPLATES)


class NotifyService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher | None,
        client: NotifyClient | None,
        store: RedisStore | None = None,
        session_factory: async_sessionmaker | None = None,
        merge_delay_seconds: float = DEFAULT_MERGE_DELAY,
        client_factory: Callable[[], NotifyClient] | None = None,
    ) -> None:
        self.session = session
        self.publisher = publisher
        self.client = client
        self.store = store or get_redis_store()
        # 排定发送在独立会话中执行（请求会话在 handler 返回后即关闭）
        self.session_factory = session_factory
        self.merge_delay_seconds = merge_delay_seconds
        self.client_factory = client_factory or NotifyClient
        self._tasks: set[asyncio.Task] = set()

    async def handle_event(self, event: DomainEvent) -> None:
        template = _TEMPLATES.get(event.event_type)
        if template is None:
            return  # 不需要通知的事件类型（如内部流转）

        ticket = await self.session.get(TicketModel, event.ticket_id)
        if ticket is None:
            return

        notify_type, content = template(event.payload)
        buyer_id = ticket.buyer_id
        record = await self.session.scalar(
            select(NotifyRecordModel).where(
                NotifyRecordModel.ticket_id == event.ticket_id,
                NotifyRecordModel.type == notify_type,
            )
        )
        # 已发送的记录不得再被覆盖内容（审计保真）
        if record is not None and record.status == "SENT":
            return
        # 记录最新内容（合并窗口内持续覆盖 → 最终发送的即最后一条）
        if record is None:
            record = NotifyRecordModel(
                ticket_id=event.ticket_id, buyer_id=buyer_id,
                type=notify_type, content=content,
            )
            self.session.add(record)
        else:
            record.content = content

        # 窗口合并：窗口内已排定发送 → 本次只更新内容，静默返回
        if not await self._try_mark_debounce(buyer_id, event.ticket_id, notify_type):
            return

        # 排定合并发送（进程内定时器；worker 重启丢失由清扫任务兜底）
        task = asyncio.create_task(
            self._merged_send_after(buyer_id, event.ticket_id, notify_type)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _merged_send_after(self, buyer_id: str, ticket_id: str, notify_type: str) -> None:
        await asyncio.sleep(self.merge_delay_seconds)
        try:
            await self._clear_debounce(buyer_id, ticket_id, notify_type)
            if self.session_factory is None:
                return  # 测试等无独立会话场景：由清扫任务兜底
            from app.infrastructure.db import unit_of_work_from

            # 后台合并任务自己开会话，所以它也是一个独立用例边界：统一提交
            async with unit_of_work_from(self.session_factory) as session:
                await self._send_latest(session, buyer_id, ticket_id, notify_type)
        except Exception:
            log.exception("merged notify send failed buyer=%s type=%s", buyer_id, notify_type)

    async def _send_latest(
        self, session: AsyncSession, buyer_id: str, ticket_id: str, notify_type: str
    ) -> None:
        """发送该工单该类型的最新一条 PENDING 记录（工单级合并），并标记 SENT/FAILED"""
        rows = list(
            await session.scalars(
                select(NotifyRecordModel)
                .where(
                    NotifyRecordModel.buyer_id == buyer_id,
                    NotifyRecordModel.ticket_id == ticket_id,
                    NotifyRecordModel.type == notify_type,
                    NotifyRecordModel.status != "SENT",
                )
                .order_by(NotifyRecordModel.id.desc())
            )
        )
        if not rows:
            return
        latest = rows[0]
        client = self.client_factory()
        try:
            await client.send(buyer_id, notify_type, latest.content, ticket_id=latest.ticket_id)
            for row in rows:
                row.status = "SENT"
        except ExternalDependencyException:
            latest.status = "FAILED"
            latest.retry_count = (latest.retry_count or 0) + 1
        finally:
            await client.close()
        await session.flush()

    async def sweep_pending(self, session: AsyncSession, older_than_seconds: int = 60) -> int:
        """清扫任务：重发合并窗口内丢失排定/失败待重试的通知（按工单+类型合并）"""
        del older_than_seconds  # 当前实现按队列全量扫（LIMIT 200），参数保留为未来按时间过滤
        rows = list(
            await session.scalars(
                select(NotifyRecordModel)
                .where(NotifyRecordModel.status != "SENT")
                .order_by(NotifyRecordModel.id.desc())
                .limit(200)
            )
        )
        groups: dict[tuple[str, str, str], bool] = {}
        sent = 0
        for row in rows:
            key = (row.buyer_id, row.ticket_id, row.type)
            if key in groups:
                continue  # 同组只发最新一条
            groups[key] = True
            # 每组取最新内容发送
            group_rows = [
                r for r in rows if (r.buyer_id, r.ticket_id, r.type) == key
            ]
            latest = group_rows[0]
            client = self.client_factory()
            try:
                await client.send(
                    latest.buyer_id, latest.type, latest.content, ticket_id=latest.ticket_id
                )
                for r in group_rows:
                    r.status = "SENT"
                sent += 1
            except ExternalDependencyException:
                latest.status = "FAILED"
                latest.retry_count = (latest.retry_count or 0) + 1
            finally:
                await client.close()
        await session.flush()
        return sent

    async def _try_mark_debounce(self, buyer_id: str, ticket_id: str, notify_type: str) -> bool:
        try:
            return await self.store.set_nx_ex(
                f"notify:debounce:{buyer_id}:{ticket_id}:{notify_type}", "1", _DEBOUNCE_TTL
            )
        except Exception as exc:
            log.debug("notify debounce degraded: %s", exc)
            return True  # Redis 挂：不做合并，直接排定发送

    async def _clear_debounce(self, buyer_id: str, ticket_id: str, notify_type: str) -> None:
        try:
            await self.store.delete(f"notify:debounce:{buyer_id}:{ticket_id}:{notify_type}")
        except Exception as exc:
            log.debug("notify debounce clear degraded: %s", exc)
