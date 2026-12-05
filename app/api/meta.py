"""元数据接口：枚举 → 中文展示名（前端单一来源，避免前后端双份维护）

前端 api.js 启动时拉取 /meta/enums 填充展示映射；新增枚举只改这里。
"""
from fastapi import APIRouter

from app.api.schemas import Ok

router = APIRouter(prefix="/meta", tags=["meta"])

_ENUM_LABELS: dict[str, object] = {
    "CLAIM_TYPES": {
        "REFUND": "退款", "PARTIAL_REFUND": "部分补偿", "RESEND": "补发",
        "CONSULT": "咨询", "COMPLAINT": "投诉",
    },
    "STATUS_NAMES": {
        "INIT": "待核验", "INFO_VERIFY": "核验中", "PROCESSING": "AI 裁决中",
        "PENDING_REVIEW": "待人工复核", "EXPERT_REVIEW": "专家复核中", "FUNDING": "打款中",
        "SUCCESS_CLOSED": "赔付成功", "REJECTED_CLOSED": "已驳回",
        "RETURN_PENDING": "退货履约中",
        "FUND_FAILED": "资金失败(悬单)", "MANUAL_CLOSED": "人工关闭",
    },
    "RISK_NAMES": {"LOW": "低风险", "MEDIUM": "中风险", "HIGH": "高风险", "BLOCK": "黑名单"},
    "EXPECT_NAMES": {
        "REFUND_ONLY": "仅退款（不退货）", "PARTIAL_REFUND": "部分退款",
        "RETURN_REFUND": "退货退款", "RESEND": "补发换货", "CONSULT": "咨询解答",
        "COMPLAINT": "投诉", "CLAIM": "索赔",
    },
    "VERDICT_NAMES": {
        "APPROVE_REFUND_ONLY": "同意仅退款", "APPROVE_PARTIAL_REFUND": "同意部分退款",
        "APPROVE_RETURN_REFUND": "同意退货退款", "APPROVE_RESEND": "同意补发换货",
        "REJECT": "驳回诉求", "GUIDE_RETURN": "引导退货退款协商",
        "CONSULT_ANSWER": "咨询答复", "ESCALATE_LAW": "升级法务/专家",
    },
    "ROUTE_NAMES": {"SIMPLE": "简单单（模板）", "GREY": "灰区（轻人工）", "COMPLEX": "复杂纠纷（Agent 取证）"},
    "FREIGHT_NAMES": {"MERCHANT": "商家承担", "USER": "用户承担", "NONE": "不涉及"},
}


@router.get("/enums", response_model=Ok)
async def get_enums() -> Ok:
    """枚举元数据（前端单一来源）：含售后申请维度的结构化选项"""
    from app.domain.aftersale.reasons import REASON_SPECS, ReasonGroup
    from app.domain.aftersale.request import SHIPPING_MODE_LABELS, AfterSaleType

    data: dict[str, object] = dict(_ENUM_LABELS)
    data["AFTER_SALE_TYPES"] = {
        AfterSaleType.REFUND.value: "退款（不退货）",
        AfterSaleType.RETURN_REFUND.value: "退货退款",
    }
    data["REASON_GROUPS"] = {
        ReasonGroup.MERCHANT.value: "商家原因",
        ReasonGroup.USER.value: "个人原因",
    }
    data["SHIPPING_MODES"] = {m.value: label for m, label in SHIPPING_MODE_LABELS.items()}
    # 原因列表随「是否已收到」变化：前端直接按 when_received 过滤，不再各自硬编码
    data["AFTER_SALE_REASONS"] = [
        {
            "code": s.code.value,
            "label": s.label,
            "group": s.group.value,
            "when_received": s.when_received,
            "when_not_received": s.when_not_received,
        }
        for s in REASON_SPECS.values()
    ]
    return Ok(data=data)
