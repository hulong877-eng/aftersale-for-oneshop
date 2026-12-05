"""售后申请子实体仓储：与 ticket 1:1 的结构化入口数据。

领域值对象 `AfterSaleRequest` ↔ 表 `ticket_after_sale_request` 的唯一映射点，
避免「同一份语义在 API/领域/表 三处各拼一次」。
"""
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.aftersale.reasons import AfterSaleReason, ReasonGroup
from app.domain.aftersale.request import (
    AfterSaleRequest,
    AfterSaleType,
    ReturnShipment,
    ShippingMode,
)
from app.infrastructure.models import TicketAfterSaleRequestModel


class AfterSaleRequestRepository:
    async def save(self, session: AsyncSession, request: AfterSaleRequest, ticket_id: str) -> None:
        session.add(
            TicketAfterSaleRequestModel(
                ticket_id=ticket_id,
                after_sale_type=request.after_sale_type.value,
                goods_received=request.goods_received,
                reason_code=request.reason.value,
                reason_group=request.fault_party.value,
                return_quantity=request.return_quantity,
                refund_amount=Decimal(str(request.refund_amount)),
                refund_channel=request.refund_channel,
                shipping=request.shipment_payload(),
                agreement_accepted=request.agreement_accepted,
                agreement_version="v1" if request.agreement_accepted else None,
            )
        )
        await session.flush()

    async def get(self, session: AsyncSession, ticket_id: str) -> AfterSaleRequest | None:
        row = await session.get(TicketAfterSaleRequestModel, ticket_id)
        if row is None:
            return None
        shipping = row.shipping or None
        shipment = None
        if shipping:
            shipment = ReturnShipment(
                mode=ShippingMode(shipping["mode"]),
                address=shipping.get("address", ""),
                freight_estimate=Decimal(str(shipping.get("freight_estimate") or 0)),
                freight_insurance=bool(shipping.get("freight_insurance")),
                pickup_window=shipping.get("pickup_window"),
                tracking_no=shipping.get("tracking_no"),
            )
        return AfterSaleRequest(
            after_sale_type=AfterSaleType(row.after_sale_type),
            goods_received=bool(row.goods_received),
            reason=AfterSaleReason(row.reason_code),
            refund_amount=Decimal(str(row.refund_amount)),
            return_quantity=int(row.return_quantity or 1),
            refund_channel=row.refund_channel or "ORIGINAL",
            shipment=shipment,
            agreement_accepted=bool(row.agreement_accepted),
            description="",
        )

    async def reason_group(self, session: AsyncSession, ticket_id: str) -> ReasonGroup | None:
        """下游（分诊/风控）只需要责任归属时，避免整对象搬运。"""
        row = await session.get(TicketAfterSaleRequestModel, ticket_id)
        return ReasonGroup(row.reason_group) if row is not None else None
