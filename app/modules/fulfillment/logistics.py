"""物流动作：未发货退款「取消发货」，在途退款「拦截」。

只做三件事：登记任务、回写结果、对外提供「是否还有未完成动作」的判定。
调用上游放在核验用例里（它已持有 OrderClient），这里只管账与不变量。
"""
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.aftersale.fulfillment import LogisticsAction
from app.domain.exceptions import BusinessRuleViolation
from app.infrastructure.models import TicketLogisticsTaskModel

log = logging.getLogger(__name__)

REQUESTED = "REQUESTED"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
WAIVED = "WAIVED"  # 人工确认放行（如包裹确认丢失），允许继续退款


class LogisticsTaskService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, ticket_id: str, action: LogisticsAction, round_no: int = 0):
        return await self.session.scalar(
            select(TicketLogisticsTaskModel).where(
                TicketLogisticsTaskModel.ticket_id == ticket_id,
                TicketLogisticsTaskModel.round_no == round_no,
                TicketLogisticsTaskModel.action == action.value,
            )
        )

    async def request(
        self, ticket_id: str, action: LogisticsAction, note: str | None = None, round_no: int = 0
    ) -> TicketLogisticsTaskModel:
        row = await self.get(ticket_id, action, round_no)
        if row is None:
            row = TicketLogisticsTaskModel(
                ticket_id=ticket_id,
                round_no=round_no,
                action=action.value,
                status=REQUESTED,
                note=note,
            )
            self.session.add(row)
        else:
            row.status = REQUESTED
            row.note = note
        await self.session.flush()
        return row

    async def mark(
        self,
        ticket_id: str,
        action: LogisticsAction,
        succeeded: bool,
        note: str | None = None,
        round_no: int = 0,
    ) -> TicketLogisticsTaskModel:
        row = await self.get(ticket_id, action, round_no)
        if row is None:
            row = await self.request(ticket_id, action, note, round_no)
        row.status = SUCCEEDED if succeeded else FAILED
        row.note = note or row.note
        await self.session.flush()
        return row

    async def waive(
        self, ticket_id: str, note: str, round_no: int = 0
    ) -> list[TicketLogisticsTaskModel]:
        """人工豁免未完成的物流动作（必须带原因）：否则人工决定照退时会被不变量卡死。"""
        rows = await self.unfinished(ticket_id, round_no)
        for row in rows:
            row.status = WAIVED
            row.note = (row.note or "") + f" | 人工放行：{note}"
        await self.session.flush()
        return rows

    async def execute_pending(
        self, ticket_id: str, order_id: str, order_client, round_no: int = 0
    ) -> tuple[bool, str]:
        """在「决定放款」的时刻执行物流动作（核验阶段只登记意图）。

        为什么要挪到放款前：核验只是校验事实，此时还没决定退不退款；
        提前取消发货/拦截会让「被驳回的申请」变成「货不发、钱也不退」。
        """
        rows = [
            r
            for r in await self.session.scalars(
                select(TicketLogisticsTaskModel).where(
                    TicketLogisticsTaskModel.ticket_id == ticket_id,
                    TicketLogisticsTaskModel.round_no == round_no,
                    TicketLogisticsTaskModel.status == REQUESTED,
                )
            )
        ]
        if not rows:
            return True, ""
        for row in rows:
            try:
                if row.action == LogisticsAction.CANCEL_SHIPMENT.value:
                    ok = await order_client.cancel_shipment(order_id, "买家退款已通过")
                    note = "已取消发货"
                else:
                    ok = await order_client.intercept(order_id, "买家退款已通过")
                    note = "已拦截" if ok else "拦截失败（包裹可能在派送）"
            except Exception as exc:  # 上游不可用：不放款
                await self.mark(ticket_id, LogisticsAction(row.action), False,
                                note=f"上游失败：{exc}", round_no=round_no)
                return False, f"物流动作失败（{row.action}）：{exc}"
            await self.mark(ticket_id, LogisticsAction(row.action), ok, note=note, round_no=round_no)
            if not ok:
                return False, f"物流动作未成功（{row.action}）：{note}"
        return True, ""

    async def unfinished(self, ticket_id: str, round_no: int = 0) -> list[TicketLogisticsTaskModel]:
        rows = list(
            await self.session.scalars(
                select(TicketLogisticsTaskModel).where(
                    TicketLogisticsTaskModel.ticket_id == ticket_id,
                    TicketLogisticsTaskModel.round_no == round_no,
                    TicketLogisticsTaskModel.status.in_((REQUESTED, FAILED)),
                )
            )
        )
        return rows

    async def ensure_no_unfinished(self, ticket_id: str, round_no: int = 0) -> None:
        """关闭为「退款成功」前的不变量：不允许存在未完成的物流动作。"""
        rows = await self.unfinished(ticket_id, round_no)
        if rows:
            detail = "、".join(f"{r.action}:{r.status}" for r in rows)
            raise BusinessRuleViolation(f"物流动作未完成，不能关闭为退款成功（{detail}）")
