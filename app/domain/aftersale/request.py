"""售后申请（用户诉求）值对象：入口维度的唯一真相源 + 业务不变式。

真实平台的入口只有「售后类型」两个分支（退款 / 退货退款），并先问
「商品是否已收到」；这两者共同决定：
- 允许选哪些原因（见 reasons.py 的声明表）；
- 是否需要退货履约（寄件方式 / 上门时间 / 寄件地址 / 预估运费）；
- 运费默认由谁承担（商家原因 → 商家；个人原因 → 用户）。

关键不变式（从根上禁止「退货不退款」「未收到却退货」）：
1. 未收到货 → 只能是「退款」，不允许「退货退款」；
2. 退货退款 → 必须给出退货件数 + 寄件方案 + 寄件地址（上门取件还要时间段），并签署协议；
3. 原因必须在当前「收货状态」下可选；
4. 退款金额 > 0（不超过订单实付由资金护栏在授权时二次校验）。
"""
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.domain.aftersale.reasons import AfterSaleReason, ReasonGroup, reason_spec
from app.domain.exceptions import BusinessRuleViolation


class AfterSaleType(StrEnum):
    """售后类型 = 履约流程类型（货要不要寄回），不是金额方案"""

    REFUND = "REFUND"                # 退款（不退货）
    RETURN_REFUND = "RETURN_REFUND"  # 退货退款


class ShippingMode(StrEnum):
    """寄件方式（仅退货退款使用）"""

    DOOR_PICKUP = "DOOR_PICKUP"  # 上门取件（需时间段）
    STATION = "STATION"          # 驿站寄件
    LOCKER = "LOCKER"            # 快递柜寄件
    SELF_SHIP = "SELF_SHIP"      # 自行寄回（寄出后回填单号）


SHIPPING_MODE_LABELS: dict[ShippingMode, str] = {
    ShippingMode.DOOR_PICKUP: "上门取件",
    ShippingMode.STATION: "驿站寄件",
    ShippingMode.LOCKER: "快递柜寄件",
    ShippingMode.SELF_SHIP: "自行寄回",
}

# 运费默认承担方：商家原因由商家出，个人原因由用户出（人工裁决可覆盖，但必须留原因）
FREIGHT_BY_GROUP: dict[ReasonGroup, str] = {
    ReasonGroup.MERCHANT: "MERCHANT",
    ReasonGroup.USER: "USER",
}


@dataclass(frozen=True, slots=True)
class ReturnShipment:
    """退货寄件方案（只有退货退款需要）"""

    mode: ShippingMode
    address: str
    freight_estimate: Decimal = Decimal("0")
    freight_insurance: bool = False
    pickup_window: str | None = None   # 仅上门取件：如 "2026-12-04 10:00-12:00"
    tracking_no: str | None = None     # 自行寄回：寄出后回填

    def validate(self) -> None:
        if not self.address.strip():
            raise BusinessRuleViolation("退货退款必须填写寄件地址")
        if self.mode is ShippingMode.DOOR_PICKUP and not (self.pickup_window or "").strip():
            raise BusinessRuleViolation("上门取件必须选择上门时间段")
        if self.mode is ShippingMode.SELF_SHIP and self.tracking_no is not None and not (
            self.tracking_no.strip()
        ):
            raise BusinessRuleViolation("自行寄回的快递单号不能为空")


@dataclass(frozen=True, slots=True)
class AfterSaleRequest:
    """售后申请：类型 + 收货状态 + 原因 + 退货件数 + 退款金额/渠道 + 寄件方案 + 协议"""

    after_sale_type: AfterSaleType
    goods_received: bool
    reason: AfterSaleReason
    refund_amount: Decimal
    return_quantity: int = 1
    refund_channel: str = "ORIGINAL"   # 退回方式 = 原支付渠道（与支付方式一致）
    shipment: ReturnShipment | None = None
    agreement_accepted: bool = False
    description: str = ""

    # ---------- 派生属性（下游只读这些，不再各自 if/else 拼语义） ----------

    @property
    def needs_return(self) -> bool:
        return self.after_sale_type is AfterSaleType.RETURN_REFUND

    @property
    def fault_party(self) -> ReasonGroup:
        return reason_spec(self.reason).group

    @property
    def merchant_fault(self) -> bool:
        return self.fault_party is ReasonGroup.MERCHANT

    @property
    def default_freight_bear(self) -> str:
        return FREIGHT_BY_GROUP[self.fault_party]

    @property
    def reason_label(self) -> str:
        return reason_spec(self.reason).label

    # ---------- 不变式 ----------

    def validate(self) -> None:
        if self.refund_amount <= 0:
            raise BusinessRuleViolation("退款金额必须大于 0")

        spec = reason_spec(self.reason)
        if self.goods_received and not spec.when_received:
            raise BusinessRuleViolation(f"原因「{spec.label}」仅适用于未收到货的场景")
        if not self.goods_received and not spec.when_not_received:
            raise BusinessRuleViolation(f"原因「{spec.label}」仅适用于已收到货的场景")

        if self.needs_return:
            # 未收到货不可能退货：从根上排除「退货不退款 / 未收到却退货」
            if not self.goods_received:
                raise BusinessRuleViolation("商品未收到，不能申请退货退款，请选择「退款」")
            if self.return_quantity < 1:
                raise BusinessRuleViolation("退货件数必须大于 0")
            if self.shipment is None:
                raise BusinessRuleViolation("退货退款必须选择寄件方式")
            self.shipment.validate()
            if not self.agreement_accepted:
                raise BusinessRuleViolation(
                    "退货退款必须签署《极速退款协议》《寄件用户服务协议》"
                )
        else:
            # 退款不退货：不允许携带退货履约信息，避免「只退货不退款」的歧义
            if self.shipment is not None:
                raise BusinessRuleViolation("退款（不退货）不应包含寄件信息")

    def shipment_payload(self) -> dict | None:
        if self.shipment is None:
            return None
        return {
            "mode": self.shipment.mode.value,
            "label": SHIPPING_MODE_LABELS[self.shipment.mode],
            "address": self.shipment.address,
            "freight_estimate": str(self.shipment.freight_estimate),
            "freight_insurance": self.shipment.freight_insurance,
            "pickup_window": self.shipment.pickup_window,
            "tracking_no": self.shipment.tracking_no,
        }
