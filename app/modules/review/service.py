"""人工复核服务（docs/03 模块6）：
- 待办队列：风险优先排序，只处理分配给自己（或未分配）的工单
- 聚合详情：一次返回订单/证据/LLM 推荐/风控命中/审计
- 复核操作：同意（金额有上限管控）/ 驳回 / 升级专家 / 样本打标
"""
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain.actor import Actor
from app.domain.enums import (
    EventType,
    FinalResult,
    FreightBear,
    LifecycleStatus,
    OperatorRole,
    RiskLevel,
    TicketStatus,
    VerdictBy,
    VerdictSolution,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import BusinessRuleViolation, ForbiddenException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import AuditLogModel, EvidenceModel, TicketAgentEvidenceModel
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.review.repos import CsAssignRepository, SampleLabelRepository
from app.modules.review.verdict_bundle import persist_verdict_bundle, record_round
from app.modules.settlement.guard import PayoutGuard

# 可复核状态
_REVIEWABLE = {TicketStatus.PENDING_REVIEW, TicketStatus.EXPERT_REVIEW}
# 可越过「领取」限制的角色（不等于可越过资金硬规则）
_PRIVILEGED_REVIEW_ROLES = {OperatorRole.RISK, OperatorRole.ADMIN}


class ReviewService:
    def __init__(self, session: AsyncSession, publisher: EventPublisher) -> None:
        self.session = session
        self.publisher = publisher
        self.repo = TicketRepository()
        self.assign_repo = CsAssignRepository()
        self.label_repo = SampleLabelRepository()
        self.snapshot_repo = OrderSnapshotRepository()

    # ---------- 待办队列 ----------

    async def todos(
        self,
        cs_id: str,
        role: OperatorRole,
        status: TicketStatus | None,
        risk_level: RiskLevel | None,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[Ticket], bool]:
        """客服看「未分配 ∪ 分配给自己的」待复核工单；风控/管理员可看全部"""
        exempt = role in _PRIVILEGED_REVIEW_ROLES
        return await self.repo.list_reviewable(
            self.session,
            status=status,
            risk_level=risk_level,
            assigned_cs_id=None if exempt else cs_id,
            cursor=cursor,
            limit=limit,
            include_unassigned=not exempt,
        )

    # ---------- 领取 ----------

    async def claim(self, ticket_id: str, cs: Actor) -> Ticket:
        ticket = await self._require_reviewable(ticket_id)
        active = await self.assign_repo.get_active(self.session, ticket_id)
        if active is not None and active.cs_id != cs.user_id:
            raise BusinessRuleViolation("该工单已被其他客服领取")
        if active is None:
            await self.assign_repo.assign(self.session, ticket_id, cs.user_id)
        before = ticket.snapshot()
        ticket.assigned_cs_id = cs.user_id
        ticket.touch()  # 无状态变更的内容更新（乐观锁保护）
        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "ASSIGNED", before, cs, note=f"assigned_to={cs.user_id}")
        await self.session.flush()
        return ticket

    # ---------- 聚合详情 ----------

    async def aggregate(self, ticket_id: str, cs: Actor) -> dict:
        ticket = await self.repo.get_or_raise(self.session, ticket_id)
        self._check_access(ticket, cs)
        evidences = list(
            await self.session.scalars(
                select(EvidenceModel)
                .where(EvidenceModel.ticket_id == ticket_id)
                .order_by(EvidenceModel.seq_no)
            )
        )
        snapshot = await self.snapshot_repo.get(self.session, ticket_id)
        llm_audit = await self.session.scalar(
            select(AuditLogModel)
            .where(AuditLogModel.ticket_id == ticket_id, AuditLogModel.action == "AI_JUDGED")
            .order_by(AuditLogModel.id.desc())
        )
        risk_audit = await self.session.scalar(
            select(AuditLogModel)
            .where(
                AuditLogModel.ticket_id == ticket_id,
                AuditLogModel.action == "RISK_EVALUATED",
            )
            .order_by(AuditLogModel.id.desc())
        )
        audits = list(
            await self.session.scalars(
                select(AuditLogModel)
                .where(AuditLogModel.ticket_id == ticket_id)
                .order_by(AuditLogModel.id)
            )
        )
        # 取本轮（当前申诉轮次）的证据包；不同轮次各自留档，卷宗只展示当前轮
        agent = await self.session.get(
            TicketAgentEvidenceModel, (ticket_id, ticket.appeal_count or 0)
        )
        return {
            "ticket": ticket,
            "evidences": [
                {
                    "seq_no": e.seq_no,
                    "type": e.type,
                    "content": e.content,
                    "file_urls": e.file_urls or [],
                    "created_by": e.created_by,
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                }
                for e in evidences
            ],
            "order_snapshot": snapshot.order_json if snapshot else None,
            "user_snapshot": snapshot.user_json if snapshot else None,
            "agent_pack": agent.pack if agent else None,
            "llm": llm_audit.llm_raw_json if llm_audit else None,
            "rule_hits": risk_audit.rule_hits_json if risk_audit else None,
            "audit_trail": [
                {
                    "action": a.action,
                    "from_status": a.from_status,
                    "to_status": a.to_status,
                    "operator_id": a.operator_id,
                    "operator_role": a.operator_role,
                    "note": a.note,
                    "created_at": a.created_at.isoformat() if a.created_at else None,
                }
                for a in audits
            ],
        }

    # ---------- 复核操作（兼容旧动作 → 结构化裁决） ----------

    async def review(
        self,
        ticket_id: str,
        cs: Actor,
        action: str,
        amount: Decimal | None,
        note: str | None,
        labels: Sequence[str] | None,
    ) -> Ticket:
        """旧动作接口 → submit_verdict 的薄封装（approve/reject/upgrade）"""
        if action == "approve":
            return await self.submit_verdict(
                ticket_id, cs,
                VerdictSolution.APPROVE_REFUND_ONLY,
                note or "复核同意仅退款",
                amount=amount,
                labels=labels,
            )
        if action == "reject":
            return await self.submit_verdict(
                ticket_id, cs, VerdictSolution.REJECT, note or "复核驳回", labels=labels
            )
        if action == "expert":
            ticket = await self._require_reviewable(ticket_id)
            self._check_access(ticket, cs)
            self._assert_operable(ticket)
            before = ticket.snapshot()
            from sqlalchemy import update as _update

            from app.infrastructure.models import TicketModel as _TM

            await self.session.execute(
                _update(_TM).where(_TM.ticket_id == ticket_id).values(expert_flag=1)
            )
            await record_audit(
                self.session, ticket, "EXPERT_FLAGGED", cs,
                before=before, note=note or "标记待专家复核（仅高亮，不新增队列）",
            )
            await self.session.flush()
            return ticket
        if action == "upgrade":
            return await self.submit_verdict(
                ticket_id, cs, VerdictSolution.ESCALATE_LAW, note or "升级专家", labels=labels
            )
        raise BusinessRuleViolation(f"非法复核动作: {action}")



    async def _escalate_to_supervisor(
        self,
        ticket: Ticket,
        cs: Actor,
        before: dict,
        approved: Decimal,
        note: str | None,
    ) -> Ticket:
        """金额超出客服权限：升级主管审批（保留原裁决意图，不降额、不拒绝）。"""
        ticket.transition(TicketStatus.EXPERT_REVIEW, cs.user_id, cs.role)
        await self.repo.persist(self.session, ticket)
        await record_audit(
            self.session,
            ticket,
            "APPROVAL_ESCALATED",
            cs,
            before=before,
            note=f"申请退款 {approved} 超出客服单笔权限，已转主管审批；客服备注：{note or '-'}",
        )
        await self.session.flush()
        return ticket

    # ---------- 客服权限（诉求维度） ----------

    def _check_cs_authority(
        self,
        ticket: Ticket,
        cs: Actor,
        approved: Decimal,
        note: str,
    ) -> None:
        """客服权限按「诉求金额」判定，而不是按「实际打款额」。

        缺陷背景：单笔上限原先只比较打款金额，客服把 199 改成 19 就能自行放款，
        等于「少赔钱换免审批」。真实业务里：诉求金额决定要不要上级，打款金额只受资损红线约束。

        规则：
        1. 已升级（EXPERT_REVIEW）的单，客服只读，必须主管裁决；
        2. 诉求金额 > 客服额度 → 必须升级主管，不能靠降额绕过；
        3. 降额超过 30% 必须在理由里写清楚（≥10 字），否则拒绝。
        """
        if cs.role is not OperatorRole.CS:
            return
        if ticket.status is TicketStatus.EXPERT_REVIEW:
            raise ForbiddenException("该工单已升级至主管复核，客服只读；请由主管裁决")

        limit = Decimal(str(get_settings().risk.cs_claim_limit))
        claim = Decimal(str(ticket.claim_amount or 0))
        if claim > limit:
            raise BusinessRuleViolation(
                f"诉求金额 {claim} 超出客服权限 {limit}，请升级主管复核（降额不能绕过）"
            )
        # 仅对「真的要打款」的裁决生效：驳回是 0 元，不属于降额
        if approved > 0 and claim > 0 and approved / claim < Decimal("0.5"):
            # 降到诉求的一半以下，不是"让步"而是"改判"，必须主管拍板
            raise BusinessRuleViolation(
                f"本次打款 {approved} 不足诉求 {claim} 的 50%，降幅过大，需升级主管复核"
            )
        discounted = approved > 0 and claim > 0 and approved < claim and approved / claim < Decimal("0.7")
        if discounted and len((note or "").strip()) < 10:
            raise BusinessRuleViolation(
                f"本次打款 {approved} 低于诉求 {claim} 的 70%，必须在裁决理由中说明原因（≥10 字）"
            )

    # ---------- 裁决提交 ----------


    def _assert_operable(self, ticket: Ticket) -> None:
        """终态兜底：已关单的工单任何审批/修改一律拒绝（不依赖前端按钮隐藏）。"""
        if ticket.lifecycle is LifecycleStatus.CLOSED:
            raise BusinessRuleViolation(
                f"工单已关闭（{ticket.close_result}），不允许再审批或修改"
            )

    async def submit_verdict(
        self,
        ticket_id: str,
        cs: Actor,
        verdict_solution: VerdictSolution,
        verdict_note: str,
        freight_bear: FreightBear | None = None,
        amount: Decimal | None = None,
        labels: Sequence[str] | None = None,
    ) -> Ticket:
        """裁决提交（客服工作台唯一交互）：写 verdict_* + 裁决快照包 + 审计 + 状态流转

        关键约束（docs 工单四层设计）：
        - 用户诉求区 / 证据快照区不可修改，只新增本次裁决结论；
        - 裁决方案是下游履约的唯一结构化契约；
        - 生成独立 ticket_verdict_bundle 快照包，复审/申诉不覆盖。
        """
        ticket = await self._require_reviewable(ticket_id)
        self._check_access(ticket, cs)
        self._assert_operable(ticket)
        before = ticket.snapshot()
        sol = verdict_solution

        # ---- 金额/权限管控（高危/大额由 _validate_approve_amount 强制风控角色）----
        approved = Decimal("0")
        if sol in (
            VerdictSolution.APPROVE_REFUND_ONLY,
            VerdictSolution.APPROVE_PARTIAL_REFUND,
            VerdictSolution.APPROVE_RETURN_REFUND,
        ):
            approved = self._validate_approve_amount(ticket, amount)
            # 金额超出客服单笔权限时：不是拒绝退款，而是把单子交给主管批（业务上允许全退）
            single_max = Decimal(str(get_settings().risk.single_payout_max))
            if cs.role is OperatorRole.CS and approved > single_max:
                return await self._escalate_to_supervisor(ticket, cs, before, approved, verdict_note)

            # 人工通道与自动通道共用同一资金守门：硬红线不因角色/通道而失效
            await PayoutGuard(self.session).authorize(
                ticket,
                approved,
                channel="MANUAL",
                actor_role=cs.role,
                reason=verdict_note,
            )

        # ---- 权限闸门：看「诉求」而不是「打款额」，堵住「降额即绕审」 ----
        self._check_cs_authority(ticket, cs, approved, verdict_note)

        # ---- 高危标记（托管列，不参与 persist；事后可抽查）----
        threshold = Decimal(str(get_settings().risk.high_risk_amount))
        if approved >= threshold and approved > 0:
            source = "OVERRIDE_RISK_BLOCK" if (ticket.appeal_count or 0) > 0 else "LARGE_AMOUNT"
            from sqlalchemy import update as _update

            from app.infrastructure.models import TicketModel as _TM

            await self.session.execute(
                _update(_TM)
                .where(_TM.ticket_id == ticket.ticket_id)
                .values(is_high_risk=1, risk_source=source)
            )
            await record_audit(
                self.session, ticket, "HIGH_RISK_MARKED", cs,
                before=before, note=f"高危标记 {source}：金额 {approved}",
            )

        # ---- 放款前先完成物流动作（未发货→取消发货 / 在途→拦截）----
        if sol.is_approve and sol != VerdictSolution.APPROVE_RETURN_REFUND:
            from app.modules.fulfillment.logistics import LogisticsTaskService
            from app.modules.verify.clients import get_order_client

            logistics_ok, logistics_note = await LogisticsTaskService(
                self.session
            ).execute_pending(
                ticket_id, ticket.order_id, get_order_client(), ticket.appeal_count or 0
            )
            if not logistics_ok:
                raise BusinessRuleViolation(
                    f"物流动作未完成，不能放款：{logistics_note}"
                    "（如确认包裹丢失，可先人工放行物流动作）"
                )

        # ---- 状态流转 + 履约动作 ----
        event_type: EventType | None = None
        return_pending = False  # 退货退款：裁决后进入退货履约，不在本轮打款
        if sol.is_approve:
            ticket.final_result = FinalResult.APPROVE
            ticket.approve_amount = approved
            if sol == VerdictSolution.APPROVE_RESEND:
                # 补发换货：无资金履约，直接关闭（物流/库存履约预留）
                ticket.transition(
                    TicketStatus.SUCCESS_CLOSED, cs.user_id, cs.role,
                    final_result="APPROVE", approve_amount=Decimal("0"),
                    final_close_reason="补发换货",
                )
            elif sol == VerdictSolution.APPROVE_RETURN_REFUND:
                # 退货退款：先进入退货履约（等寄回/签收），签收通过才打款
                ticket.transition(
                    TicketStatus.RETURN_PENDING, cs.user_id, cs.role,
                    final_result="APPROVE", approve_amount=approved,
                )
                return_pending = True
            else:
                ticket.transition(
                    TicketStatus.FUNDING, cs.user_id, cs.role,
                    final_result="APPROVE", approve_amount=approved,
                )
                event_type = EventType.TICKET_APPROVED
        elif sol == VerdictSolution.REJECT:
            ticket.transition(
                TicketStatus.REJECTED_CLOSED, cs.user_id, cs.role,
                final_result="REJECT", final_close_reason="驳回诉求",
            )
            event_type = EventType.TICKET_REJECTED
        elif sol == VerdictSolution.GUIDE_RETURN:
            ticket.transition(
                TicketStatus.REJECTED_CLOSED, cs.user_id, cs.role,
                final_result="REJECT", final_close_reason="引导退货退款协商",
            )
            event_type = EventType.TICKET_REJECTED
        elif sol == VerdictSolution.CONSULT_ANSWER:
            ticket.transition(
                TicketStatus.SUCCESS_CLOSED, cs.user_id, cs.role,
                final_result="APPROVE", approve_amount=Decimal("0"),
                final_close_reason="咨询答复",
            )
        elif sol == VerdictSolution.ESCALATE_LAW:
            ticket.enter_expert_review(cs.user_id, cs.role)
            event_type = EventType.TICKET_PENDING_REVIEW
        else:
            raise BusinessRuleViolation(f"非法裁决方案: {sol}")

        # ---- verdict 区块统一落库（对下游履约的结构化契约）----
        ticket.verdict_solution = sol
        ticket.verdict_by = VerdictBy.HUMAN_EXPERT.value
        ticket.verdict_note = verdict_note
        ticket.verdict_at = datetime.now(UTC)
        ticket.freight_bear = freight_bear.value if freight_bear else None

        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "VERDICT_SUBMITTED", before, cs, note=f"{sol.value}: {verdict_note}")
        if sol != VerdictSolution.ESCALATE_LAW:
            # 升级不是一轮裁决：只有产生最终履约结论才落裁决轮次与快照包，
            # 避免同轮内「先升级、再专家裁决」重复落轮撞唯一约束
            await persist_verdict_bundle(self.session, ticket)
            await record_round(self.session, ticket)
        for label in labels or []:
            await self.label_repo.add(self.session, ticket_id, label, cs.user_id, verdict_note)
        if return_pending:
            # 退货退款：建退货履约单（待寄回），签收通过后才进入资金执行
            from app.modules.fulfillment.returns import ReturnService

            await ReturnService(self.session).ensure_pending(
                ticket, reason=f"退货退款裁决：{verdict_note}"
            )
        # 事件与状态/审计/快照包同事务提交（stage 必须在 commit 之前，否则请求结束即丢失）
        if event_type is not None:
            stage_event(
                self.session,
                DomainEvent(
                    event_type,
                    ticket_id,
                    payload={
                        "operator": cs.user_id,
                        "role": cs.role.value,
                        "verdict_solution": sol.value,
                        "verdict_note": verdict_note,
                        "freight_bear": ticket.freight_bear,
                    },
                ),
            )
        await self.session.flush()

        # 指标埋点
        from app.infrastructure.metrics import manual_payout_amount_total, ticket_closed_total

        if event_type == EventType.TICKET_APPROVED:
            manual_payout_amount_total.inc(float(ticket.approve_amount))
        elif event_type == EventType.TICKET_REJECTED:
            ticket_closed_total.labels(result="rejected", channel="manual").inc()
        return ticket

    def _validate_approve_amount(self, ticket: Ticket, amount: Decimal | None) -> Decimal:
        """基础诉求边界；资损硬边界统一由 PayoutGuard 执行。"""
        target = amount if amount is not None else ticket.claim_amount
        if target <= 0:
            raise BusinessRuleViolation("赔付金额必须大于 0")
        if target > ticket.claim_amount:
            raise BusinessRuleViolation("赔付金额不能超过申请金额")
        return target

    # ---------- 打标 ----------

    async def label(
        self, ticket_id: str, cs: Actor, label_type: str, note: str | None
    ) -> None:
        ticket = await self.repo.get_or_raise(self.session, ticket_id)
        self._check_access(ticket, cs)
        await self.label_repo.add(self.session, ticket_id, label_type, cs.user_id, note)
        await self.session.flush()

    # ---------- 权限 ----------

    async def _require_reviewable(self, ticket_id: str) -> Ticket:
        ticket = await self.repo.get_or_raise(self.session, ticket_id)
        if ticket.status not in _REVIEWABLE:
            raise BusinessRuleViolation(f"工单状态不可复核: {ticket.status.value}")
        return ticket

    def _check_access(self, ticket: Ticket, cs: Actor) -> None:
        """接口层统一权限校验（docs/03 §8.1）：分配客服本人或风控/管理员"""
        if cs.role in _PRIVILEGED_REVIEW_ROLES:
            return
        if ticket.assigned_cs_id is None or ticket.assigned_cs_id != cs.user_id:
            raise ForbiddenException("该工单未分配给你，无权操作")

    async def _audit(
        self,
        ticket: Ticket,
        action: str,
        before: dict,
        cs: Actor,
        note: str | None = None,
    ) -> None:
        await record_audit(
            self.session, ticket, action, Actor(cs.user_id, cs.role),
            before=before, note=note,
        )
