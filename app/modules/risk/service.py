"""风控资损服务：资损守门员（docs/03 模块5），独立于 LLM 的硬规则校验。

输入：LLM 推荐结果（AI_JUDGE_FINISHED 事件）+ 订单快照 + 用户风险画像
输出：
  - 全部硬规则通过 + LLM 推荐同意 → 自动审批（FUNDING，资金执行由 M4 消费）
  - 全部硬规则通过 + LLM 推荐驳回 → 自动驳回（REJECTED_CLOSED）
  - 命中任何硬规则 / LLM 建议人工 → 强制人工（PENDING_REVIEW，风险等级取最高）
  - 黑名单（BLOCK）→ 直接驳回
"""
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain.actor import SYSTEM
from app.domain.enums import (
    ClaimType,
    EventType,
    OperatorRole,
    RecommendAction,
    RiskLevel,
    TicketStatus,
    VerdictBy,
    VerdictSolution,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import PayoutGuardRejected, TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.risk.policy import DecisionPolicy, decide_action
from app.modules.risk.rules import RiskDecision, RuleHit
from app.modules.risk.user_risk_repo import UserRiskRepository
from app.modules.settlement.guard import PayoutGuard

_SYSTEM = "system_agent"
_BLACKLIST_TAGS = {"blacklist", "wool_attack"}


def _auto_solution(ticket: Ticket, auto_result: str | None) -> VerdictSolution:
    """自动裁决：工单类型 + 同意/驳回 → 结构化裁决方案"""
    if auto_result != "APPROVE":
        return VerdictSolution.REJECT
    # 投诉类不自动退款：投诉往往伴随舆情/责任判定，统一转人工（语义上也更正确）
    mapping = {
        ClaimType.REFUND: VerdictSolution.APPROVE_REFUND_ONLY,
        ClaimType.PARTIAL_REFUND: VerdictSolution.APPROVE_PARTIAL_REFUND,
        ClaimType.RESEND: VerdictSolution.APPROVE_RESEND,
        ClaimType.CONSULT: VerdictSolution.CONSULT_ANSWER,
    }
    return mapping.get(ticket.claim_type, VerdictSolution.APPROVE_REFUND_ONLY)


def _auto_verdict_note(decision: RiskDecision, recommend_amount: Decimal) -> str:
    hits = "；".join(h.code for h in decision.hits) or "无命中规则"
    return f"规则引擎自动裁决：{hits}；推荐金额 {recommend_amount}"


log = logging.getLogger(__name__)


class RiskService:
    def __init__(self, session: AsyncSession, publisher: EventPublisher) -> None:
        self.session = session
        self.publisher = publisher
        self.repo = TicketRepository()
        self.snapshot_repo = OrderSnapshotRepository()
        self.user_risk_repo = UserRiskRepository()
        self.settings = get_settings().risk

    async def evaluate(self, event: DomainEvent) -> None:
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        if ticket.is_stale_event(event.occurred_at):
            return
        if ticket.status != TicketStatus.PROCESSING:
            return  # 已被处理（晚到/重复事件）

        # 推荐金额来自 AI_JUDGE_FINISHED 事件载荷（LLM 输出，非工单字段）
        recommend_amount = Decimal(str(event.payload.get("recommend_amount", 0)))
        # 推荐动作以「本次事件载荷」为准：工单字段可能尚未提交/被并发覆盖，
        # 读字段会让 APPROVE 的推荐被当成 REVIEW（真实事故：本该自动放行的单全转人工）。
        raw_action = (event.payload or {}).get("recommend_action")
        if raw_action:
            try:
                recommend_action = RecommendAction(raw_action)
            except ValueError:
                recommend_action = RecommendAction.REVIEW
        else:
            recommend_action = ticket.recommend_result or RecommendAction.REVIEW
            log.warning(
                "recommend_action missing in payload, fallback to ticket field=%s ticket=%s",
                recommend_action, ticket.ticket_id,
            )
        decision = await self._run_rules(ticket, recommend_amount, recommend_action)
        # 不变量收回风控层：真正打给买家的钱不得超过用户诉求金额
        payable = min(Decimal(str(recommend_amount)), ticket.claim_amount)
        if decision.auto_result == "APPROVE":
            try:
                # 自动通道也只有拿到结算授权才允许进入资金执行（并发下再校验一次）
                await PayoutGuard(self.session).authorize(
                    ticket, payable, channel="AUTO", reason="auto_approval"
                )
            except PayoutGuardRejected as exc:
                decision.action = "REVIEW"
                decision.auto_result = None
                decision.add(
                    RuleHit(
                        "R9_SETTLEMENT_GUARD",
                        "结算授权未通过，自动放行转人工",
                        RiskLevel.HIGH,
                        exc.message,
                    )
                )
        await self._apply(ticket, decision, payable)

    # ---------- 规则执行 ----------

    async def _run_rules(
        self,
        ticket: Ticket,
        recommend_amount: Decimal,
        recommend_action: RecommendAction | None = None,
    ) -> RiskDecision:
        decision = RiskDecision()
        if recommend_action is None:
            recommend_action = ticket.recommend_result or RecommendAction.REVIEW

        # 运行时规则配置（高频/LLM 建议等软规则；R0-R4 由 PayoutGuard 统一执行）
        from app.modules.risk.rule_config_repo import RiskRuleRepository

        rules = await RiskRuleRepository().get_effective(self.session)

        for hit in await PayoutGuard(self.session).evaluate(
            ticket, recommend_amount, channel="AUTO"
        ):
            decision.add(hit)
        # R5 短时间高频发起售后
        r5 = rules["R5_HIGH_FREQ"]
        since = datetime.now(UTC) - timedelta(seconds=int(r5["params"].get("window_seconds", 300)))
        recent = await self.repo.count_recent_by_buyer(self.session, ticket.buyer_id, since)
        if r5.get("enabled", True) and recent >= int(r5["params"].get("max_count", 5)):
            decision.add(
                RuleHit(
                    "R5_HIGH_FREQ",
                    r5["name"],
                    RiskLevel.MEDIUM,
                    f"窗口内发起 {recent} 次（阈值 {r5['params'].get('max_count')}）",
                )
            )
        # R10 投诉类：涉及责任判定与舆情，一律人工（不允许自动退款）
        if ticket.claim_type == ClaimType.COMPLAINT:
            decision.add(
                RuleHit(
                    "R10_COMPLAINT",
                    "投诉类诉求需人工处理",
                    RiskLevel.MEDIUM,
                    "claim_type=COMPLAINT",
                )
            )
        # R6 LLM 失败 / 建议人工
        if rules["R6_LLM_REVIEW"].get("enabled", True) and recommend_action in (
            RecommendAction.REVIEW,
            None,
        ):
            decision.add(
                RuleHit(
                    "R6_LLM_REVIEW",
                    rules["R6_LLM_REVIEW"]["name"],
                    RiskLevel.MEDIUM,
                    f"recommend_action={recommend_action.value if recommend_action else None}",
                )
            )

        # 决策：纯函数（矩阵 + 护栏是同一个决策，不做事后覆写）
        action = decide_action(
            claim_amount=ticket.claim_amount,
            route=ticket.route,
            risk_level=decision.risk_level,
            recommend_action=recommend_action,
            has_rule_hits=bool(decision.hits),
            policy=DecisionPolicy(
                complex_force_human=self.settings.complex_force_human,
                auto_reject_max=Decimal(str(self.settings.auto_reject_max)),
            ),
        )
        decision.action = action.action
        decision.auto_result = action.auto_result
        if action.guard_hit is not None:
            decision.add(action.guard_hit)  # 护栏命中随决策返回，调用方零分支
        return decision

    # ---------- 决策落地 ----------

    async def _apply(self, ticket: Ticket, decision: RiskDecision, recommend_amount: Decimal) -> None:
        before = ticket.snapshot()
        if decision.action == "REVIEW":
            ticket.transition(
                TicketStatus.PENDING_REVIEW,
                _SYSTEM,
                OperatorRole.SYSTEM_AGENT,
                risk_level=decision.risk_level,
                expire_time=datetime.now(UTC) + timedelta(hours=4),
            )
            event_type = EventType.TICKET_PENDING_REVIEW
        elif decision.auto_result == "APPROVE":
            from app.modules.fulfillment.logistics import LogisticsTaskService
            from app.modules.verify.clients import get_order_client

            # 放款前必须完成物流动作（未发货→取消发货 / 在途→拦截）
            ok, note = await LogisticsTaskService(self.session).execute_pending(
                ticket.ticket_id, ticket.order_id, get_order_client(), ticket.appeal_count or 0
            )

            if not ok:
                # 物流动作没成功（如包裹已派送）：不放款，转人工处理
                decision.action = "REVIEW"
                decision.auto_result = None
                decision.add(
                    RuleHit("R9_LOGISTICS", "物流动作未完成，转人工", RiskLevel.HIGH, note)
                )
                ticket.transition(
                    TicketStatus.PENDING_REVIEW,
                    _SYSTEM,
                    OperatorRole.SYSTEM_AGENT,
                    risk_level=decision.risk_level,
                )
                event_type = EventType.TICKET_PENDING_REVIEW
            else:
                ticket.transition(
                    TicketStatus.FUNDING,
                    _SYSTEM,
                    OperatorRole.SYSTEM_AGENT,
                    risk_level=decision.risk_level,
                    final_result="APPROVE",
                    approve_amount=recommend_amount,
                )
                event_type = EventType.TICKET_APPROVED
        else:
            ticket.transition(
                TicketStatus.REJECTED_CLOSED,
                _SYSTEM,
                OperatorRole.SYSTEM_AGENT,
                risk_level=decision.risk_level,
                final_result="REJECT",
            )
            event_type = EventType.TICKET_REJECTED

        # ---- 自动裁决落 verdict 区块（对下游履约的结构化契约）----
        if decision.action != "REVIEW":
            ticket.verdict_solution = _auto_solution(ticket, decision.auto_result)
            ticket.verdict_by = VerdictBy.RULE_ENGINE.value
            ticket.verdict_note = _auto_verdict_note(decision, recommend_amount)
            ticket.verdict_at = datetime.now(UTC)

        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "RISK_EVALUATED", before, decision)
        # 画像统计更新（今日赔付由资金成功回调累加，此处仅更新频次/等级/标签）
        await self.user_risk_repo.update_stats(
            self.session,
            ticket.buyer_id,
            risk_level=decision.risk_level,
            total_appeal_count=await self.repo.count_all_for_buyer(self.session, ticket.buyer_id),
        )
        if decision.action != "REVIEW":
            from app.modules.review.verdict_bundle import persist_verdict_bundle, record_round

            await persist_verdict_bundle(self.session, ticket)
            await record_round(self.session, ticket)
        # 事件与状态/审计/快照包同事务提交（stage 在 commit 之前）
        stage_event(
            self.session,
            DomainEvent(
                event_type,
                ticket.ticket_id,
                payload={
                    "risk_level": decision.risk_level.value,
                    "rule_hits": decision.hits_payload,
                },
            ),
        )
        await self.session.flush()
        # 指标埋点
        from app.infrastructure.metrics import auto_payout_amount_total, ticket_closed_total

        if decision.auto_result == "APPROVE":
            auto_payout_amount_total.inc(float(recommend_amount))
            ticket_closed_total.labels(result="approved", channel="auto").inc()
        else:
            ticket_closed_total.labels(result="rejected", channel="auto").inc()

    async def _audit(
        self, ticket: Ticket, action: str, before: dict, decision: RiskDecision
    ) -> None:
        await record_audit(
            self.session, ticket, action, SYSTEM,
            before=before, rule_hits_json=decision.hits_payload,
        )
