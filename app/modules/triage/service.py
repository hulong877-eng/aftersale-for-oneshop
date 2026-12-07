"""分诊路由（Triage）：LLM 只服务复杂单，高频主链路零 LLM

原则（docs 分诊层设计）：
- 路由是纯规则函数：只读核验快照与历史表，零外部调用、零 LLM，O(1) 判定；
- L0 硬闸（确定性）：大额 / 高危词 → COMPLEX，直接定路；
- L1 特征打分：诉求类型/证据结构/用户历史/履约异常/跨订单/FAQ 命中 → 得分定路；
- 结果落 ticket.route + route_reason 并写审计（可解释、可回放、可灰度）；
- mode=shadow 时只记录不生效（仍走旧 LLM 单步），用于上线前评估路由准确率。
"""
import logging
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now
from app.domain.actor import SYSTEM
from app.domain.enums import ClaimType, LifecycleStatus, RouteDecision, TicketStatus
from app.domain.events import DomainEvent
from app.domain.exceptions import TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import EvidenceModel, TicketModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.triage.config_repo import RouteConfigRepository

log = logging.getLogger(__name__)

_SYSTEM = "system_agent"


class RouteResult:
    def __init__(self, route: RouteDecision, score: int, reasons: list[str]) -> None:
        self.route = route
        self.score = score
        self.reasons = reasons

    def to_dict(self) -> dict:
        return {"route": self.route.value, "score": self.score, "reasons": self.reasons}


class TriageService:
    def __init__(self, session: AsyncSession, publisher: EventPublisher) -> None:
        self.session = session
        self.publisher = publisher
        self.repo = TicketRepository()
        self.snapshot_repo = OrderSnapshotRepository()
        self.config_repo = RouteConfigRepository()

    async def route(self, event: DomainEvent) -> RouteResult:
        """INFO_VERIFY_SUCCESS → 路由判定（写 route/审计），返回结果由调用方执行分流"""
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        if ticket.status != TicketStatus.PROCESSING:
            return RouteResult(RouteDecision.GREY, 0, ["invalid_state"])

        params = await self.config_repo.get(self.session)
        snapshot = await self.snapshot_repo.get(self.session, ticket.ticket_id)
        result = await self._decide(ticket, params, snapshot)

        before = ticket.snapshot()
        ticket.route = result.route.value
        ticket.route_reason = result.to_dict()
        ticket.touch()
        await self.repo.persist(self.session, ticket)
        await record_audit(
            self.session, ticket, "ROUTE_DECIDED", SYSTEM,
            before=before, note=f"route={result.route.value} score={result.score}",
        )
        return result

    async def _decide(self, ticket: Ticket, params: dict, snapshot) -> RouteResult:
        reasons: list[str] = []
        hard = params.get("hard_complex", {})
        order_json = (snapshot.order_json or {}) if snapshot else {}

        # L0 硬闸①：大额（直接进 Agent，人工独立复核）
        if ticket.claim_amount > Decimal(str(hard.get("amount_over", 100))):
            reasons.append(f"大额硬闸 {ticket.claim_amount} > {hard.get('amount_over')}")
            return RouteResult(RouteDecision.COMPLEX, 99, reasons)

        # L0 硬闸②：高危词（舆情/法律风险）
        description = await self._case_text(ticket.ticket_id)
        for kw in hard.get("risk_keywords", []):
            if kw in description:
                reasons.append(f"高危词[{kw}]")
                return RouteResult(RouteDecision.COMPLEX, 99, reasons)

        # L0 极速通道：未发货 + 仅退款 → 直接 SIMPLE（钱先退，货根本没发，买家不该等人工）
        from app.domain.aftersale.fulfillment import OrderFulfillment, resolve_fulfillment
        from app.domain.aftersale.request import AfterSaleType
        from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository

        req = await AfterSaleRequestRepository().get(self.session, ticket.ticket_id)
        fulfillment = resolve_fulfillment(
            order_json.get("status"), order_json.get("fulfillment_status"), order_json.get("sign_time")
        )
        if (
            req is not None
            and req.after_sale_type is AfterSaleType.REFUND
            and not req.goods_received
            and fulfillment is OrderFulfillment.UNSHIPPED
        ):
            reasons.append("未发货仅退款：极速通道")
            return RouteResult(RouteDecision.SIMPLE, 0, reasons)

        weights = params.get("weights", {})
        score = 0

        # 特征①：投诉类诉求
        if ticket.claim_type == ClaimType.COMPLAINT:
            score += int(weights.get("claim_complaint", 3))
            reasons.append("投诉类诉求 +claim_complaint")

        # 特征②：多类证据（图片/聊天记录/视频，需语义理解）
        ev_types = set(
            await self.session.scalars(
                select(EvidenceModel.type).where(EvidenceModel.ticket_id == ticket.ticket_id)
            )
        )
        if len(ev_types) >= 2 or ev_types & {"CHAT", "IMAGE"}:
            score += int(weights.get("evidence_multi", 2))
            reasons.append(f"多类证据{len(ev_types)} +evidence_multi")

        # 特征③：用户历史风险（申诉/薅羊毛/历史错判标签）
        from app.modules.risk.user_risk_repo import UserRiskRepository

        risk_row = await UserRiskRepository().get(self.session, ticket.buyer_id)
        tags = set((risk_row.tags if risk_row else []) or [])
        if ticket.appeal_count > 0 or tags & {"wool_attack", "llm_misjudge", "appeal_abuse"}:
            score += int(weights.get("history_risk", 4))
            reasons.append(f"历史风险标签{tags or ticket.appeal_count} +history_risk")

        # 特征④：履约异常（已支付超 72h 未履约）
        if order_json.get("status") in ("PAID", "PENDING") and self._order_age_hours(order_json) > 72:
            score += int(weights.get("order_anomaly", 3))
            reasons.append("履约异常(72h未发货) +order_anomaly")

        # 特征⑤：跨订单高频索赔（同买家近期多订单）
        days = int(params.get("cross_order_days", 7))
        since = utc_now() - timedelta(days=days)
        recent_orders = int(
            (
                await self.session.scalar(
                    select(func.count(func.distinct(TicketModel.order_id))).where(
                        TicketModel.buyer_id == ticket.buyer_id,
                        TicketModel.ticket_id != ticket.ticket_id,
                        TicketModel.created_at >= since.replace(tzinfo=None),
                        TicketModel.lifecycle != LifecycleStatus.CLOSED.value,
                    )
                )
            )
            or 0
        )
        if recent_orders >= int(params.get("cross_order_min", 3)):
            score += int(weights.get("cross_order", 3))
            reasons.append(f"跨订单{recent_orders}单 +cross_order")

        # 特征⑥：FAQ/知识库命中（拉向简单）
        faq_keywords = params.get("faq_keywords", [])
        if ticket.claim_type == ClaimType.CONSULT and any(k in description for k in faq_keywords):
            score += int(weights.get("faq_hit", -6))
            reasons.append("FAQ命中 +faq_hit")

        thresholds = params.get("thresholds", {})
        if score >= int(thresholds.get("complex_score", 6)):
            return RouteResult(RouteDecision.COMPLEX, score, reasons)
        if score <= int(thresholds.get("simple_score", 2)):
            return RouteResult(RouteDecision.SIMPLE, score, reasons)
        return RouteResult(RouteDecision.GREY, score, reasons)

    async def _case_text(self, ticket_id: str) -> str:
        """分诊文本 = 主诉 + 全部证据内容；补证据后重新分诊才能看到新增风险词。"""
        ticket = await self.repo.get(self.session, ticket_id)
        parts = [(ticket.user_description if ticket else "") or ""]
        rows = await self.session.scalars(
            select(EvidenceModel.content).where(EvidenceModel.ticket_id == ticket_id)
        )
        parts.extend(row or "" for row in rows)
        return "\n".join(parts)

    def _order_age_hours(self, order_json: dict) -> float:
        try:
            created = datetime.fromisoformat(order_json.get("created_at", ""))
            return (utc_now() - created).total_seconds() / 3600
        except (ValueError, TypeError):
            return 0.0
