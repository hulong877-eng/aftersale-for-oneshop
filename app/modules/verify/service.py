"""信息核验服务：第一道拦截（docs/03 模块3）

硬校验（不能交给 LLM）：
  订单存在、归属买家、订单状态可售后、售后时效内、无历史赔付、买家未拉黑
降级策略：
  核心字段缺失/失败 → 驳回；非核心（用户画像）超时 → 风险升高强制人工
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now
from app.domain.actor import SYSTEM
from app.domain.aftersale.fulfillment import (
    OrderFulfillment,
    claims_conflict,
    combination_error,
    logistics_action_for,
    resolve_fulfillment,
    window_start,
)
from app.domain.enums import (
    ClaimType,
    EventType,
    LifecycleStatus,
    OperatorRole,
    RiskLevel,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import ExternalDependencyException, TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fulfillment.logistics import LogisticsTaskService
from app.modules.verify.clients import (
    OrderClient,
    OrderInfo,
    OrderNotFound,
    UserClient,
    UserInfo,
    UserNotFound,
)

# 允许售后的订单状态（Mock 上游语义：PAID 未履约完 → 可售后咨询/投诉但赔付需谨慎，由风控兜底）
_AFTERSALE_OK_STATUSES = {"PAID", "DELIVERED", "COMPLETED"}

_SYSTEM = "system_agent"


class VerifyOutcome:
    def __init__(self, passed: bool, degraded: bool = False, reason: str = "") -> None:
        self.passed = passed
        self.degraded = degraded
        self.reason = reason


class VerifyService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher,
        order_client: OrderClient,
        user_client: UserClient,
    ) -> None:
        self.session = session
        self.publisher = publisher
        self.order_client = order_client
        self.user_client = user_client
        self.repo = TicketRepository()
        self.snapshot_repo = OrderSnapshotRepository()

    async def verify(self, event: DomainEvent) -> VerifyOutcome:
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        # 晚到保护只对「已经动过的工单」生效。
        # 曾经的坑：SLA 任务每轮都会 touch 工单（updated_at 前移），于是重投的核验事件
        # 被判成 stale 静默丢弃，工单永久卡在 INIT——INIT 单还没被任何流程处理过，
        # 它的 created 事件在语义上不可能是「过期消息」。
        if ticket.lifecycle is not LifecycleStatus.NEW and ticket.is_stale_event(
            event.occurred_at
        ):
            # 静默跳过 = 事后无法复盘：留一条审计说明「这条晚到消息被丢弃」
            before = ticket.snapshot()
            await self._audit(
                ticket,
                "STALE_EVENT_SKIPPED",
                before,
                note=f"事件时间 {event.occurred_at.isoformat()} 早于工单最近变更，按晚到消息丢弃",
            )
            await self.session.flush()
            return VerifyOutcome(passed=False, reason="stale_event")

        # 状态机：INIT → INFO_VERIFY（核验阶段开始）；重试/重复投递时保持
        if ticket.lifecycle == LifecycleStatus.NEW:
            before = ticket.snapshot()
            ticket.transition(TicketStatus.INFO_VERIFY, _SYSTEM, OperatorRole.SYSTEM_AGENT)
            await self.repo.persist(self.session, ticket)
            await self._audit(ticket, "VERIFY_STARTED", before)
            await self.session.flush()
        elif ticket.status != TicketStatus.INFO_VERIFY:
            # 已被后续流程处理过（晚到/重复事件）：不再核验
            return VerifyOutcome(passed=False, reason="invalid_state")

        order: OrderInfo | None = None
        user: UserInfo | None = None

        # ---- 核心依赖：订单（失败 → 直接驳回）----
        try:
            order = await self.order_client.get_order(ticket.order_id)
        except OrderNotFound:
            return await self._reject(ticket, "订单不存在")
        except ExternalDependencyException:
            return await self._reject(ticket, "订单服务不可用")

        # ---- 非核心依赖：用户画像（失败 → 降级强制人工）----
        try:
            user = await self.user_client.get_user(ticket.buyer_id)
        except (ExternalDependencyException, UserNotFound, OrderNotFound) as exc:
            # 用户画像属于非核心依赖：查无此人/上游抖动都降级转人工，绝不因它把工单卡死在 INIT
            # （历史 bug：UserClient 抛的是 OrderNotFound，未捕获 → 消息重试耗尽进死信 → 工单永久 INIT）
            return await self._degrade(ticket, order, None, f"用户画像不可用: {exc}")

        # ---- 硬校验清单 ----
        fulfillment = self._fulfillment(order)
        request = await AfterSaleRequestRepository().get(self.session, ticket.ticket_id)
        paid_amount = Decimal(str(order.paid_amount))
        already_paid = await self.repo.sum_paid_for_order(self.session, ticket.order_id)

        if request is not None:
            # 类型 × 履约状态：未发货/在途不允许退货退款（无货可退）
            conflict = combination_error(fulfillment, request.after_sale_type)
            if conflict:
                return await self._reject(ticket, conflict, order, user)
            # 用户自述与订单事实冲突 → 人工核实（防骗仅退款 / 防误判）
            mismatch = claims_conflict(fulfillment, request.goods_received)
            if mismatch:
                return await self._degrade(ticket, order, user, mismatch)

        checks: list[tuple[bool, str]] = [
            (order.buyer_id == ticket.buyer_id, "订单归属与买家不符"),
            (order.status in _AFTERSALE_OK_STATUSES, f"订单状态不可售后: {order.status}"),
            (self._within_window(order, fulfillment, ticket.claim_type), "超出售后时效"),
            (
                ticket.claim_amount <= paid_amount * Decimal(
                    str(get_settings().aftersale.max_claim_ratio)
                ),
                "申请金额超过订单可赔上限",
            ),
            (already_paid < paid_amount, "该订单已全额赔付"),
            (not user.blacklisted, "买家在黑名单"),
        ]
        failed = next((reason for ok, reason in checks if not ok), None)
        if failed:
            return await self._reject(ticket, failed, order, user)

        # ---- 退款前的物流动作：未发货取消发货 / 在途拦截；失败必须转人工 ----
        if request is not None:
            action = logistics_action_for(
                fulfillment, request.after_sale_type, request.goods_received
            )
            if action is not None:
                ok, note = await self._apply_logistics_action(ticket, order, action)
                if not ok:
                    return await self._degrade(ticket, order, user, note)

        # ---- 核验通过 → PROCESSING + 快照 + 事件 ----
        self._backfill_merchandise(ticket, order)
        before = ticket.snapshot()
        ticket.transition(
            TicketStatus.PROCESSING,
            _SYSTEM,
            OperatorRole.SYSTEM_AGENT,
            risk_level=RiskLevel.LOW,
        )
        await self.repo.persist(self.session, ticket)
        await self.snapshot_repo.add(
            self.session,
            ticket.ticket_id,
            order.model_dump(mode="json"),
            user.model_dump(mode="json"),
            {"passed": True},
        )
        await self._audit(ticket, "VERIFY_PASSED", before)
        stage_event(
            self.session,
            DomainEvent(
                EventType.INFO_VERIFY_SUCCESS,
                ticket.ticket_id,
                payload={"order_id": ticket.order_id, "buyer_id": ticket.buyer_id},
            ),
        )
        await self.session.flush()
        return VerifyOutcome(passed=True)

    def _fulfillment(self, order: OrderInfo) -> OrderFulfillment:
        return resolve_fulfillment(order.status, order.fulfillment_status, order.sign_time)

    async def _apply_logistics_action(
        self, ticket: Ticket, order: OrderInfo, action
    ) -> tuple[bool, str]:
        """退款前置物流动作：未发货取消发货 / 在途拦截；不成功则转人工，不放款。"""
        tasks = LogisticsTaskService(self.session)
        round_no = ticket.appeal_count or 0
        await tasks.request(
            ticket.ticket_id, action, note=f"退款前置动作：{action.value}", round_no=round_no
        )
        # 只登记「放款前必须完成的物流动作」，真正执行放到放款决定之后（见 execute_pending）
        _ = tasks  # noqa: F841 - 已在上方 request() 登记
        return True, ""

    def _within_window(
        self, order: OrderInfo, fulfillment: OrderFulfillment, claim_type: ClaimType
    ) -> bool:
        # 时效起算：未发货豁免；在途从发货时间；已签收从签收时间（缺省下单时间）
        basis = window_start(fulfillment, order.created_at, order.sign_time, order.ship_time)
        if basis is None:
            return True  # 未发货 / 缺发货时间：不设时效门槛
        try:
            dt = datetime.fromisoformat(basis)
        except (ValueError, TypeError):
            return False  # 时间戳缺失/非法：保守驳回（不因解析异常误判为通过）
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)  # 上游无时区 ISO 串 → 按 UTC 处理（不再抛 TypeError）
        policy = get_settings().aftersale
        days = policy.window_days_by_claim.get(claim_type.value, policy.default_window_days)
        return utc_now() - dt <= timedelta(days=days)

    def _backfill_merchandise(self, ticket: Ticket, order: OrderInfo) -> None:
        """核验通过后从订单快照回填商品/物流字段（系统采信，优先于用户手填）"""

        ticket.sku_id = order.sku_id or ticket.sku_id
        ticket.sku_name = order.sku_name or ticket.sku_name
        ticket.buy_time = self._to_naive(order.created_at) or ticket.buy_time
        ticket.sign_time = self._to_naive(order.sign_time) or ticket.sign_time
        ticket.logistics_no = order.logistics_no or ticket.logistics_no
        ticket.is_manual_logistics = False  # 系统订单同步，可信度最高

    @staticmethod
    def _to_naive(iso: str | None) -> datetime | None:
        """上游 ISO 串 → naive UTC（与 DB 存储约定一致，统一 remove tz 而非混用 aware）"""
        if not iso:
            return None
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        return dt.astimezone(UTC).replace(tzinfo=None)

    async def _reject(
        self,
        ticket: Ticket,
        reason: str,
        order: OrderInfo | None = None,
        user: UserInfo | None = None,
    ) -> VerifyOutcome:
        before = ticket.snapshot()
        ticket.transition(
            TicketStatus.REJECTED_CLOSED,
            _SYSTEM,
            OperatorRole.SYSTEM_AGENT,
            risk_level=RiskLevel.BLOCK,
        )
        await self.repo.persist(self.session, ticket)
        await self.snapshot_repo.add(
            self.session,
            ticket.ticket_id,
            order.model_dump(mode="json") if order else None,
            user.model_dump(mode="json") if user else None,
            {"passed": False, "reason": reason},
        )
        await self._audit(ticket, "VERIFY_REJECTED", before, note=reason)
        stage_event(
            self.session,
            DomainEvent(
                EventType.INFO_VERIFY_FAILED,
                ticket.ticket_id,
                payload={"reason": reason},
            ),
        )
        await self.session.flush()
        return VerifyOutcome(passed=False, reason=reason)

    async def _degrade(
        self,
        ticket: Ticket,
        order: OrderInfo | None,
        user: UserInfo | None,
        reason: str,
    ) -> VerifyOutcome:
        """非核心依赖失败：风险升高 + 强制人工，不直接驳回（docs/03 模块3）"""
        before = ticket.snapshot()
        ticket.transition(
            TicketStatus.PENDING_REVIEW,
            _SYSTEM,
            OperatorRole.SYSTEM_AGENT,
            risk_level=RiskLevel.MEDIUM,
            expire_time=utc_now() + timedelta(hours=4),
        )
        await self.repo.persist(self.session, ticket)
        await self.snapshot_repo.add(
            self.session,
            ticket.ticket_id,
            order.model_dump(mode="json") if order else None,
            user.model_dump(mode="json") if user else None,
            {"passed": False, "degraded": True, "reason": reason},
        )
        await self._audit(ticket, "VERIFY_DEGRADED", before, note=reason)
        stage_event(
            self.session,
            DomainEvent(
                EventType.TICKET_PENDING_REVIEW,
                ticket.ticket_id,
                payload={"reason": reason},
            ),
        )
        await self.session.flush()
        return VerifyOutcome(passed=False, degraded=True, reason=reason)

    async def _audit(self, ticket: Ticket, action: str, before: dict, note: str | None = None) -> None:
        await record_audit(self.session, ticket, action, SYSTEM, before=before, note=note)
