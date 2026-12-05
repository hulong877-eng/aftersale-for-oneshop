"""订单履约状态与「钱货关系」策略（纯函数，零框架依赖）。

核心认知：**「未收到」不是一个状态，而是三种履约事实**：
- UNSHIPPED  未发货   → 退款只需取消发货，无货可退；
- SHIPPED    已发货在途 → 退款必须先做物流拦截，否则钱货两空；
- DELIVERED  已签收   → 才能走「退货退款」（先签收退货再打款）。

这里的函数是唯一判定源：核验、分诊、履约都读它们，不再各自 if/else 拼语义。
"""
from enum import StrEnum

from app.domain.aftersale.request import AfterSaleType


class OrderFulfillment(StrEnum):
    UNSHIPPED = "UNSHIPPED"  # 未发货
    SHIPPED = "SHIPPED"      # 已发货在途（未签收）
    DELIVERED = "DELIVERED"  # 已签收


class LogisticsAction(StrEnum):
    CANCEL_SHIPMENT = "CANCEL_SHIPMENT"  # 取消发货（未发货退款）
    INTERCEPT = "INTERCEPT"              # 物流拦截（在途退款）


def resolve_fulfillment(order_status: str | None, fulfillment_status: str | None, sign_time: str | None) -> OrderFulfillment:
    """订单履约状态：显式字段优先，缺失时按订单状态/签收时间推导。"""
    if fulfillment_status:
        return OrderFulfillment(fulfillment_status)
    if order_status == "PAID":
        return OrderFulfillment.UNSHIPPED
    if sign_time:
        return OrderFulfillment.DELIVERED
    return OrderFulfillment.SHIPPED


def combination_error(fulfillment: OrderFulfillment, after_sale_type: AfterSaleType) -> str | None:
    """类型 × 履约状态的合法组合；返回错误文案（None 表示允许）。"""
    if after_sale_type is AfterSaleType.RETURN_REFUND and fulfillment is not OrderFulfillment.DELIVERED:
        return (
            "商品尚未签收，不能申请退货退款（未发货请选「退款」；在途请先申请退款并等待拦截）"
        )
    return None


def claims_conflict(fulfillment: OrderFulfillment, goods_received: bool) -> str | None:
    """用户自述的「是否收到」与订单事实冲突 → 必须人工核实（防骗仅退款/防误判）。"""
    if fulfillment is OrderFulfillment.DELIVERED and not goods_received:
        return "物流显示已签收，但买家选择了「未收到」，需人工核实"
    if fulfillment is OrderFulfillment.UNSHIPPED and goods_received:
        return "订单尚未发货，但买家选择了「已收到」，需人工核实"
    return None


def logistics_action_for(
    fulfillment: OrderFulfillment, after_sale_type: AfterSaleType, goods_received: bool
) -> LogisticsAction | None:
    """退款前必须做的物流动作。

    只有「买家称未收到 + 仅退款」才涉及货的去向：未发货→取消发货，在途→拦截。
    已收到货的仅退款属于协商补偿，不需要动物流。
    """
    if after_sale_type is AfterSaleType.RETURN_REFUND or goods_received:
        return None
    if fulfillment is OrderFulfillment.UNSHIPPED:
        return LogisticsAction.CANCEL_SHIPMENT
    if fulfillment is OrderFulfillment.SHIPPED:
        return LogisticsAction.INTERCEPT
    return None


def window_start(fulfillment: OrderFulfillment, created_at: str, sign_time: str | None, ship_time: str | None) -> str | None:
    """售后时效起算点：未发货豁免（返回 None）；在途从发货时间；已签收从签收时间。"""
    if fulfillment is OrderFulfillment.UNSHIPPED:
        return None
    if fulfillment is OrderFulfillment.SHIPPED:
        return ship_time or None  # 缺发货时间 → 豁免
    return sign_time or created_at
