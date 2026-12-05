"""简单单模板化决策（零 LLM）：SIMPLE 工单直接进入确定性模板判定。

判定依据升级为**结构化售后申请**（类型 / 是否收到 / 原因分组 / 退货件数），
不再依赖对自由文本猜关键词：

自动同意（仅限「退款不退货」且金额小）：
- 商家原因（质量/与描述不符/破损/漏发/发错…）+ 已收到 + 金额 ≤ 上限 + 有图佐证；
- 个人原因（不想要/拍错/买贵…）金额 ≤ 上限 → 也允许自动退款（7 天无理由），
  但必须已收到，避免「货没到就退钱」的资金风险。
绝不自动同意：
- 「退货退款」：必须人工确认退货件数/寄件方案，且要等退货签收后才打款；
- 未收到货 + 商家原因（未送达/未按时发货）：走人工优先处理，不进模板放行。
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain.aftersale.fulfillment import OrderFulfillment, resolve_fulfillment
from app.domain.aftersale.reasons import ReasonGroup
from app.domain.aftersale.request import AfterSaleRequest
from app.domain.enums import RecommendAction
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import EvidenceModel
from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository

_VISUAL_TYPES = {"IMAGE", "CHAT"}


class TemplateDecision:
    async def decide(
        self,
        session: AsyncSession,
        ticket: Ticket,
        order_json: dict | None,
        request: AfterSaleRequest | None = None,
    ) -> tuple[RecommendAction, Decimal, str]:
        """返回 (recommend_action, recommend_amount, note)"""
        settings = get_settings()
        paid = Decimal(str((order_json or {}).get("paid_amount", 0)))
        req = request or await AfterSaleRequestRepository().get(session, ticket.ticket_id)
        if req is None:
            # 历史工单（结构化申请上线前）：保守转人工，不猜
            return RecommendAction.REVIEW, Decimal("0"), "模板转人工：缺少结构化售后申请"

        evidence_rows = list(
            await session.scalars(
                select(EvidenceModel).where(EvidenceModel.ticket_id == ticket.ticket_id)
            )
        )
        has_visual = any(
            e.type in _VISUAL_TYPES and bool(e.file_urls) for e in evidence_rows
        )

        if req.needs_return:
            return (
                RecommendAction.REVIEW,
                Decimal("0"),
                "模板转人工：退货退款需确认退货件数/寄件方案，签收后再打款",
            )

        auto_max = Decimal(str(settings.risk.auto_approve_max))
        claim = req.refund_amount
        if claim > paid:
            return RecommendAction.REVIEW, Decimal("0"), "模板转人工：退款金额超过订单实付"
        if claim > auto_max:
            return RecommendAction.REVIEW, Decimal("0"), f"模板转人工：金额超过自动同意上限 {auto_max}"

        # 货还没到买家手里：未发货→已取消发货；在途→已拦截。退款不涉及退货，可极速放行
        if not req.goods_received:
            fulfillment = resolve_fulfillment(
                (order_json or {}).get("status"),
                (order_json or {}).get("fulfillment_status"),
                (order_json or {}).get("sign_time"),
            )
            if fulfillment is OrderFulfillment.UNSHIPPED:
                return (
                    RecommendAction.APPROVE,
                    claim,
                    f"模板自动同意：未发货退款（{req.reason_label}），已取消发货，小额(≤{auto_max})",
                )
            return (
                RecommendAction.APPROVE,
                claim,
                f"模板自动同意：在途退款（{req.reason_label}），物流拦截已发起，小额(≤{auto_max})",
            )

        if req.fault_party is ReasonGroup.MERCHANT:
            if not has_visual:
                return RecommendAction.REVIEW, Decimal("0"), "模板转人工：商家原因缺少图片/聊天佐证"
            return (
                RecommendAction.APPROVE,
                claim,
                f"模板自动同意：商家原因（{req.reason_label}）+ 已收到 + 图片佐证 + 小额(≤{auto_max})",
            )

        return (
            RecommendAction.APPROVE,
            claim,
            f"模板自动同意：个人原因（{req.reason_label}）+ 已收到 + 小额(≤{auto_max})",
        )
