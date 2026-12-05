"""退货履约：寄回 → 签收 → 核验，签收通过才允许打款（钱货两清）。

为什么单独成模块：退货是**物流履约**，不是工单判定；把它塞进裁决服务会让
「钱」和「货」两条流程黏在一起。这里只做三件事：
1. 裁决通过退货退款时建「待寄回」履约单（ensure_pending）；
2. 买家/客服回填寄回单号（submit_tracking）；
3. 仓库签收核验（confirm_received）：通过 → 转资金执行；拒收 → 回人工重判并释放额度。

签收通过才会 stage TICKET_APPROVED，因此结构上不存在「货没回来就打款」。
"""
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.actor import Actor
from app.domain.enums import EventType, OperatorRole, TicketStatus
from app.domain.events import DomainEvent
from app.domain.exceptions import BusinessRuleViolation, TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.models import TicketReturnShipmentModel
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.settlement.repository import SettlementRepository

log = logging.getLogger(__name__)

PENDING = "PENDING"    # 待寄回
SHIPPED = "SHIPPED"    # 已寄出（有单号）
RECEIVED = "RECEIVED"  # 签收通过
REJECTED = "REJECTED"  # 拒收（货不对板/影响二次销售）


class ReturnService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = TicketRepository()
        self.settlement = SettlementRepository()

    # ---------- 查询 ----------

    async def get(self, ticket_id: str, round_no: int = 0) -> TicketReturnShipmentModel | None:
        return await self.session.scalar(
            select(TicketReturnShipmentModel).where(
                TicketReturnShipmentModel.ticket_id == ticket_id,
                TicketReturnShipmentModel.round_no == round_no,
            )
        )

    async def ensure_pending(self, ticket: Ticket, reason: str | None = None) -> TicketReturnShipmentModel:
        """裁决通过退货退款时建单（幂等：同轮次只有一条）"""
        row = await self.get(ticket.ticket_id, ticket.appeal_count or 0)
        if row is None:
            row = TicketReturnShipmentModel(
                ticket_id=ticket.ticket_id,
                round_no=ticket.appeal_count or 0,
                status=PENDING,
            )
            self.session.add(row)
        row.check_note = reason
        await self.session.flush()
        return row

    # ---------- 寄回 ----------

    async def submit_tracking(
        self, ticket_id: str, actor: Actor, carrier: str, tracking_no: str
    ) -> Ticket:
        ticket = await self._return_pending_ticket(ticket_id)
        row = await self.ensure_pending(ticket)
        if row.status == RECEIVED:
            raise BusinessRuleViolation("退货已签收，不能再修改寄回单号")
        before = ticket.snapshot()
        row.carrier = carrier
        row.tracking_no = tracking_no
        row.submitted_at = datetime.now(UTC).replace(tzinfo=None)
        row.status = SHIPPED
        await record_audit(
            self.session, ticket, "RETURN_SHIPPED", actor,
            before=before, note=f"{carrier} {tracking_no}",
        )
        await self.session.flush()
        return ticket

    # ---------- 签收核验 ----------

    async def confirm_received(
        self, ticket_id: str, actor: Actor, accepted: bool, note: str | None = None
    ) -> Ticket:
        ticket = await self._return_pending_ticket(ticket_id)
        row = await self.get(ticket.ticket_id, ticket.appeal_count or 0)
        if row is None or row.status == PENDING:
            raise BusinessRuleViolation("退货尚未寄回，无法签收核验")
        if row.status in (RECEIVED, REJECTED):
            raise BusinessRuleViolation(f"退货核验已完成：{row.status}")

        before = ticket.snapshot()
        row.received_at = datetime.now(UTC).replace(tzinfo=None)
        row.check_note = note

        if accepted:
            row.status = RECEIVED
            # 货已签收：进入资金执行（打款只认这条路径）
            ticket.transition(TicketStatus.FUNDING, actor.user_id, actor.role)
            await self.repo.persist(self.session, ticket)
            await record_audit(
                self.session, ticket, "RETURN_RECEIVED", actor,
                before=before, note=note or "退货签收通过，进入退款",
            )
            stage_event(
                self.session,
                DomainEvent(
                    EventType.TICKET_RETURN_RECEIVED,
                    ticket.ticket_id,
                    payload={"carrier": row.carrier, "tracking_no": row.tracking_no},
                ),
            )
            stage_event(
                self.session,
                DomainEvent(
                    EventType.TICKET_APPROVED,
                    ticket.ticket_id,
                    payload={"approved_amount": str(ticket.approve_amount)},
                ),
            )
        else:
            row.status = REJECTED
            # 拒收：释放审批额度，回人工重判（不自动打款）
            await self.settlement.release(
                self.session, ticket.ticket_id, ticket.appeal_count or 0,
                reason=f"退货被拒：{note or ''}",
            )
            ticket.enter_review_queue(actor.user_id, OperatorRole.CS)
            await self.repo.persist(self.session, ticket)
            await record_audit(
                self.session, ticket, "RETURN_REJECTED", actor,
                before=before, note=note or "退货拒收，退回人工重判",
            )
        await self.session.flush()
        return ticket

    async def _return_pending_ticket(self, ticket_id: str) -> Ticket:
        ticket = await self.repo.get(self.session, ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {ticket_id}")
        if ticket.status is not TicketStatus.RETURN_PENDING:
            raise BusinessRuleViolation(f"当前状态不处于退货履约中：{ticket.status.value}")
        return ticket
