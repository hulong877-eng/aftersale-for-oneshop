"""售后原因：唯一声明源（分组 / 文案 / 在「已收到/未收到」下是否可选）。

真实平台的原因列表随「商品是否已收到」动态变化，且天然分成
「商家原因」与「个人原因」两组 —— 这个分组是**责任归属**的结构化信号，
比让分诊去猜自由文本关键词可靠得多。

本模块零业务依赖，供 API 元数据、分诊、风控、资金护栏共用。
"""
from dataclasses import dataclass
from enum import StrEnum


class ReasonGroup(StrEnum):
    """责任归属：商家原因 / 个人原因"""

    MERCHANT = "MERCHANT"
    USER = "USER"


class AfterSaleReason(StrEnum):
    # ---- 商家原因（已收到）----
    QUALITY = "QUALITY"                    # 商品质量不好
    NOT_AS_DESCRIBED = "NOT_AS_DESCRIBED"  # 商品与描述不符
    COUNTERFEIT = "COUNTERFEIT"            # 假冒品牌
    DAMAGED = "DAMAGED"                    # 商品破损 / 包装问题
    MISSING_ITEM = "MISSING_ITEM"          # 少件 / 漏发
    WRONG_ITEM = "WRONG_ITEM"              # 商家发错货
    # ---- 商家原因（未收到）----
    NOT_DELIVERED = "NOT_DELIVERED"        # 快递一直未送达
    LATE_SHIPMENT = "LATE_SHIPMENT"        # 未按约定时间发货
    # ---- 个人原因 ----
    NO_LONGER_WANT = "NO_LONGER_WANT"      # 不想要了 / 多拍错拍
    WRONG_SIZE = "WRONG_SIZE"              # 尺码没选对（已收到）
    ORDER_MISTAKE = "ORDER_MISTAKE"        # 商品信息拍错（规格/尺码/颜色，未收到）
    WRONG_ADDRESS = "WRONG_ADDRESS"        # 填错地址 / 不方便收货（未收到）
    PRICE_DROP = "PRICE_DROP"              # 商品买贵了或降价


@dataclass(frozen=True, slots=True)
class ReasonSpec:
    code: AfterSaleReason
    group: ReasonGroup
    label: str
    when_received: bool
    when_not_received: bool


def _spec(
    code: AfterSaleReason,
    group: ReasonGroup,
    label: str,
    *,
    received: bool,
    not_received: bool = False,
) -> ReasonSpec:
    return ReasonSpec(code, group, label, received, not_received)


REASON_SPECS: dict[AfterSaleReason, ReasonSpec] = {
    spec.code: spec
    for spec in (
        # 商家原因：已收到
        _spec(AfterSaleReason.QUALITY, ReasonGroup.MERCHANT, "商品质量不好", received=True),
        _spec(AfterSaleReason.NOT_AS_DESCRIBED, ReasonGroup.MERCHANT, "商品与描述不符", received=True),
        _spec(AfterSaleReason.COUNTERFEIT, ReasonGroup.MERCHANT, "假冒品牌", received=True),
        _spec(AfterSaleReason.DAMAGED, ReasonGroup.MERCHANT, "商品破损/包装问题", received=True),
        _spec(AfterSaleReason.MISSING_ITEM, ReasonGroup.MERCHANT, "少件/漏发", received=True),
        _spec(AfterSaleReason.WRONG_ITEM, ReasonGroup.MERCHANT, "商家发错货", received=True),
        # 商家原因：未收到
        _spec(AfterSaleReason.NOT_DELIVERED, ReasonGroup.MERCHANT, "快递一直未送达", received=False, not_received=True),
        _spec(AfterSaleReason.LATE_SHIPMENT, ReasonGroup.MERCHANT, "未按约定时间发货", received=False, not_received=True),
        # 个人原因：已收到 / 未收到都可选
        _spec(AfterSaleReason.NO_LONGER_WANT, ReasonGroup.USER, "多拍/错拍/不想要", received=True, not_received=True),
        _spec(AfterSaleReason.PRICE_DROP, ReasonGroup.USER, "商品买贵了或降价", received=True, not_received=True),
        _spec(AfterSaleReason.WRONG_SIZE, ReasonGroup.USER, "尺码没选对", received=True),
        _spec(AfterSaleReason.ORDER_MISTAKE, ReasonGroup.USER, "商品信息拍错（规格/尺码/颜色）", received=False, not_received=True),
        _spec(AfterSaleReason.WRONG_ADDRESS, ReasonGroup.USER, "填错地址/不方便收货", received=False, not_received=True),
    )
}

assert len(REASON_SPECS) == len(AfterSaleReason), "原因枚举与声明表不一一对应"


def reason_spec(code: AfterSaleReason | str) -> ReasonSpec:
    return REASON_SPECS[AfterSaleReason(code)]


def reason_group(code: AfterSaleReason | str) -> ReasonGroup:
    """责任归属：商家原因 / 个人原因"""
    return reason_spec(code).group


def allowed_for(code: AfterSaleReason | str, goods_received: bool) -> bool:
    spec = reason_spec(code)
    return spec.when_received if goods_received else spec.when_not_received


def reasons_for(goods_received: bool) -> list[ReasonSpec]:
    """前端原因列表：随「是否已收到」变化（与平台一致）"""
    return [s for s in REASON_SPECS.values() if allowed_for(s.code, goods_received)]
