"""工单应用服务：用例编排（受理/查询/补充证据）—— docs/03 §1.2 应用层。

事务边界：每个用例自含一次短事务（本地 DB 变更 + 事务外发布事件），
LLM/HTTP 等外部调用一律在事务外（后续里程碑消费端执行）。
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.application.commands import CreateTicketCommand, EvidenceItem
from app.core.config import get_settings
from app.domain.actor import Actor
from app.domain.enums import (
    ClaimType,
    EventType,
    LifecycleStatus,
    QueueStatus,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import BusinessRuleViolation, ForbiddenException
from app.domain.ticket.ticket import EXPERT_REVIEW_TIMEOUT, Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository
from app.infrastructure.repositories.evidence_repo import EvidenceRepository, EvidenceRow
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.review.repos import CsAssignRepository
from app.modules.settlement.repository import SettlementRepository


def gen_ticket_id() -> str:
    """业务唯一工单号：AS + 日期 + 8位随机hex（时间序嵌入，支持游标分页排序）"""
    from datetime import datetime as _dt

    return f"AS{_dt.now(UTC).strftime('%Y%m%d')}{uuid4().hex[:8].upper()}"


def _mask_contact(contact: str) -> str:
    """联系手机脱敏：保留前 3 + 后 4，中间打星（如 138****1234）"""
    if len(contact) < 7:
        return contact[0] + "*" * (len(contact) - 1)
    return contact[:3] + "*" * (len(contact) - 7) + contact[-4:]


class TicketService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher,
        rate_limiter=None,
        order_dedup=None,
    ) -> None:
        self.session = session
        self.repo = TicketRepository()
        self.publisher = publisher
        # 依赖必须由调用方显式注入（API 走 DI；worker/脚本自行构造），服务内部不再找单例
        self.rate_limiter = rate_limiter
        self.order_dedup = order_dedup
        self.evidence_repo = EvidenceRepository()

    # ---------- 审计 ----------

    async def write_audit(
        self,
        ticket: Ticket,
        action: str,
        operator: Actor,
        before: dict | None = None,
        note: str | None = None,
        event_id: str | None = None,
    ) -> None:
        await record_audit(
            self.session,
            ticket,
            action,
            Actor(operator.user_id, operator.role),
            before=before,
            note=note,
            event_id=event_id,
        )

    # ---------- 用例 ----------

    async def create(
        self, cmd: CreateTicketCommand, buyer: Actor, submit_ip: str | None = None
    ) -> tuple[Ticket, bool]:
        """创建工单：熔断检查 → 幂等 → 防重复 → 频率管控 → 聚合根落库 → 审计 → 发事件"""
        settings = get_settings()
        if self.rate_limiter is None or self.order_dedup is None:
            raise BusinessRuleViolation("限流/防重依赖未注入，拒绝创建工单（fail-closed）")

        # 0. 熔断等级 3 检查由接入层依赖完成（app.api.deps.require_circuit_closed），
        #    应用层不反向依赖运维模块，保持分层单向。

        # 1. 幂等：同一 apply_no 命中必须校验归属（防止用别人的幂等号窥探工单）
        existing = await self.repo.get_by_apply_no(self.session, cmd.apply_no)
        if existing:
            if existing.buyer_id != buyer.user_id:
                raise BusinessRuleViolation("申请号冲突，请更换后重试")
            return existing, True

        # 2. 漏斗第一层：用户级令牌桶限流（strict=True：Redis 不可用直接拒绝，DB 计数只是最后兜底）
        from app.domain.exceptions import RateLimitedException
        from app.infrastructure.rate_limit import build_bucket

        if not await self.rate_limiter.allow(
            f"rate:create:{buyer.user_id}", build_bucket(get_settings()), strict=True
        ):
            raise RateLimitedException(f"请求过于频繁（{buyer.user_id}）", detail="窗口内提交次数超限")

        # 3. 漏斗第二层：同订单短时防重（Redis SETNX，10 秒窗口；DB 未关闭工单规则兜底）
        if not await self.order_dedup.try_mark(cmd.order_id, strict=True):
            raise BusinessRuleViolation("同一订单短时间内已发起售后，请勿重复提交")

        # 4. 防重复工单：同一订单存在未关闭工单（强一致兜底）
        if await self.repo.count_open_for_order(self.session, cmd.order_id) > 0:
            raise BusinessRuleViolation("该订单已有处理中的售后工单")

        # 5. 提交频率管控（DB 计数，窗口内次数上限；Redis 桶的前置 + DB 的强一致背板）
        since = datetime.now(UTC) - timedelta(
            seconds=settings.risk.ticket_freq_window_seconds
        )
        if (
            await self.repo.count_recent_by_buyer(self.session, buyer.user_id, since)
            >= settings.risk.ticket_freq_max
        ):
            raise RateLimitedException(f"请求过于频繁（{buyer.user_id}）", detail="窗口内提交次数超限（DB 兜底）")

        # 4. 售后申请（结构化入口）先过领域不变式，再建聚合根
        request = cmd.request
        request.validate()  # 未收到不能退货 / 退货必须有寄件方案与协议 / 原因需匹配收货状态

        ticket = Ticket(
            ticket_id=gen_ticket_id(),
            apply_no=cmd.apply_no,
            order_id=cmd.order_id,
            buyer_id=buyer.user_id,
            # 资金语义上都是「退款」；是否退货属于流程类型，存在申请子实体里
            claim_type=ClaimType.REFUND,
            claim_amount=request.refund_amount,
            subject=f"{request.reason_label}：{request.description}"[:200],
            user_description=request.description,
            user_contact=_mask_contact(cmd.user_contact) if cmd.user_contact else None,
            source_channel=cmd.source_channel.value,
            submit_ip=submit_ip,
            trace_id=uuid4().hex,
        )
        if request.needs_return:
            # 运费默认由责任方承担（商家原因→商家；个人原因→用户），人工裁决可覆盖但需留原因
            ticket.freight_bear = request.default_freight_bear
        await self.repo.add(self.session, ticket)
        # 先落工单行：售后申请表对 ticket 有外键，同一批 flush 的插入顺序不可依赖
        await self.session.flush()
        await AfterSaleRequestRepository().save(self.session, request, ticket.ticket_id)
        await self.add_evidence_rows(ticket, cmd.evidence, buyer.user_id)
        await self.write_audit(
            ticket,
            "CREATED",
            buyer,
            note=(
                f"{request.after_sale_type.value} / {request.reason_label}"
                f" / 已收到={request.goods_received} / 退款 {request.refund_amount}"
            ),
        )
        event = DomainEvent(
            EventType.TICKET_CREATED,
            ticket.ticket_id,
            payload={"order_id": ticket.order_id, "buyer_id": ticket.buyer_id},
        )
        # 事务性发件箱：只登记事件（与工单同事务），投递由 worker 的唯一投递器负责
        stage_event(self.session, event)
        await self.session.flush()

        from app.infrastructure.metrics import ticket_created_total

        ticket_created_total.labels(claim_type=ticket.claim_type.value).inc()
        return ticket, False

    @staticmethod
    def _reset_verdict(ticket: Ticket) -> None:
        """申诉重开：清空上一轮裁决/履约结论（历史保留在审计与快照包中）"""
        ticket.verdict_solution = None
        ticket.verdict_by = None
        ticket.verdict_note = None
        ticket.verdict_at = None
        ticket.final_result = None
        ticket.approve_amount = Decimal("0")
        ticket.fund_flow_id = None
        ticket.freight_bear = None
        ticket.closed_at = None

    async def list_by_buyer(
        self, buyer_id: str, cursor: str | None, limit: int, include_archived: bool = False
    ) -> tuple[list[Ticket], bool]:
        return await self.repo.list_by_buyer(
            self.session, buyer_id, cursor, limit, include_archived=include_archived
        )

    async def get_for_buyer(self, ticket_id: str, buyer: Actor) -> Ticket:
        ticket = await self.repo.get_or_raise(self.session, ticket_id)
        # 越权防护：买家强制校验工单归属（docs/03 §8.1）
        if ticket.buyer_id != buyer.user_id:
            raise ForbiddenException("无权查看该工单")
        return ticket

    async def add_evidence(
        self, ticket_id: str, buyer: Actor, items: list[EvidenceItem]
    ) -> int:
        from app.domain.exceptions import OptimisticLockException

        # 与客服领取/裁决并发时 touch() 可能撞乐观锁：短重试一次，避免给买家抛 409
        for attempt in range(2):
            ticket = await self.get_for_buyer(ticket_id, buyer)
            if ticket.lifecycle is LifecycleStatus.CLOSED:
                raise BusinessRuleViolation("工单已关闭，无法补充证据，请走申诉通道")
            before = ticket.snapshot()
            # 乐观锁重试必须隔离在 SAVEPOINT 内：失败只回滚本次尝试，
            # 不把请求边界事务里已经做的事（幂等记录等）一起 rollback。
            try:
                async with self.session.begin_nested():
                    added = await self.add_evidence_rows(ticket, items, buyer.user_id)
                    # 「客服队列里有待办」才需要重新判定；专家队列由专家自己处理
                    resubmitted = ticket.queue is QueueStatus.CS
                    if resubmitted:
                        # 根因修复：补证据是「重新判定」命令，不是静默版本递增。
                        ticket.transition(
                            TicketStatus.PROCESSING,
                            buyer.user_id,
                            buyer.role,
                            assigned_cs_id=None,
                            risk_level=ticket.risk_level,
                        )
                        await CsAssignRepository().release(self.session, ticket_id)
                    else:
                        ticket.touch()
                    await self.repo.persist(self.session, ticket)
            except OptimisticLockException:
                if attempt == 0:
                    continue  # 重新取最新版本再试一次
                raise BusinessRuleViolation("工单正在被其他人处理，请稍后重试") from None
            await self.write_audit(
                ticket, "EVIDENCE_ADDED", buyer, before=before,
                note="补充证据，重新进入判定流程" if resubmitted else None,
            )
            if resubmitted:
                stage_event(
                    self.session,
                    DomainEvent(
                        EventType.EVIDENCE_RESUBMITTED,
                        ticket_id,
                        payload={"reason": "买家补充证据后重新判定"},
                    ),
                )
            await self.session.flush()
            from app.infrastructure.cache import get_ticket_cache

            await get_ticket_cache().invalidate(ticket.buyer_id, ticket_id)
            return added
        raise BusinessRuleViolation("补充证据失败，请稍后重试")

    async def add_evidence_rows(
        self, ticket: Ticket, items: list[EvidenceItem], created_by: str
    ) -> int:
        """证据只增不改：每次补充新增记录，seq_no 递增；文件 URL 全局唯一（防一图多赔）。"""
        if not items:
            return 0
        incoming_urls = {url for item in items for url in (item.file_urls or [])}
        if incoming_urls:
            await self.evidence_repo.claim_file_urls(
                self.session, ticket.ticket_id, incoming_urls
            )
        start = await self.evidence_repo.max_seq_no(self.session, ticket.ticket_id)
        return await self.evidence_repo.add_items(
            self.session,
            ticket.ticket_id,
            [
                {"type": item.type.value, "content": item.content, "file_urls": item.file_urls}
                for item in items
            ],
            created_by,
            start,
        )

    async def list_evidence(self, ticket_id: str) -> list[EvidenceRow]:
        return await self.evidence_repo.list_by_ticket(self.session, ticket_id)

    # ---------- 申诉（docs/03 模块2/6：频次管控 + 超限升级专家） ----------

    async def appeal(self, ticket_id: str, buyer: Actor, reason: str) -> Ticket:
        ticket = await self.get_for_buyer(ticket_id, buyer)
        from app.domain.enums import CloseResult

        if (ticket.lifecycle is not LifecycleStatus.CLOSED
                or ticket.close_result is CloseResult.MANUAL):
            raise BusinessRuleViolation(f"当前状态不可申诉: {ticket.status.value}")

        settings = get_settings()
        before = ticket.snapshot()
        new_count = ticket.appeal_count + 1
        if new_count > settings.risk.appeal_max:
            # 超过申诉次数阈值：升级专家，不再回流普通复核队列（专家复核同样受 SLA 约束）
            ticket.transition(
                TicketStatus.EXPERT_REVIEW,
                buyer.user_id,
                buyer.role,
                appeal_count=new_count,
                assigned_cs_id=None,
                expire_time=datetime.now(UTC) + EXPERT_REVIEW_TIMEOUT,
            )
            await self.write_audit(ticket, "APPEAL_ESCALATED", buyer, before=before, note=reason)
            # 打标风险：骚扰式申诉
            from app.modules.risk.user_risk_repo import UserRiskRepository

            await UserRiskRepository().update_stats(
                self.session, buyer.user_id, tags=["appeal_abuse"]
            )
            await SettlementRepository().release(
                self.session, ticket_id, ticket.appeal_count - 1, "申诉重开，释放上一轮未结算授权"
            )
            self._reset_verdict(ticket)
            await self.repo.persist(self.session, ticket)
            stage_event(
                self.session,
                DomainEvent(
                    EventType.TICKET_APPEALED,
                    ticket_id,
                    payload={"escalated": True, "appeal_count": new_count},
                ),
            )
            await self.session.flush()
            return ticket

        # 次数内：重新进入人工复核队列（必须释放原处理人：申诉的意义是换人复核，
        # 否则原客服占着工单，其他客服领不到，申诉形同虚设）
        ticket.transition(
            TicketStatus.PENDING_REVIEW,
            buyer.user_id,
            buyer.role,
            appeal_count=new_count,
            assigned_cs_id=None,
            expire_time=datetime.now(UTC) + timedelta(hours=4),
        )
        # 申诉重开：释放上一轮仍在途的授权（已确认的结算不可释放），再清空当前结论投影
        await SettlementRepository().release(
            self.session, ticket_id, ticket.appeal_count - 1, "申诉重开，释放上一轮未结算授权"
        )
        self._reset_verdict(ticket)
        await self.repo.persist(self.session, ticket)
        await self.write_audit(ticket, "APPEALED", buyer, before=before, note=reason)
        stage_event(
            self.session,
            DomainEvent(
                EventType.TICKET_PENDING_REVIEW,
                ticket_id,
                payload={"reason": f"买家申诉: {reason}", "risk_level": ticket.risk_level.value},
            ),
        )
        await self.session.flush()
        from app.infrastructure.cache import get_ticket_cache

        await get_ticket_cache().invalidate(ticket.buyer_id, ticket_id)
        return ticket
