"""统一资金守门：自动裁决、人工裁决、资金执行共用同一套硬边界。

根因修复点：
- 不再把「金额上限/实付/黑名单/日累计」散落在规则引擎、客服接口、资金接口各自实现；
- 订单额度按订单累计（含所有申诉轮次），日额度按审批预占（含在途资金）；
- 任何打款都必须先取得 RESERVED 授权，成功确认、失败保留、终态关闭释放。
"""
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain.enums import OperatorRole, RiskLevel
from app.domain.exceptions import PayoutGuardRejected
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import SettlementLedgerModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.modules.risk.rule_config_repo import RiskRuleRepository
from app.modules.risk.rules import RuleHit
from app.modules.risk.user_risk_repo import UserRiskRepository
from app.modules.settlement.repository import (
    BUYER_DAY_SCOPE,
    ORDER_SCOPE,
    SettlementRepository,
    buyer_day_key,
)

_IMMUNE_ROLES = {OperatorRole.RISK, OperatorRole.ADMIN}


def _decimal(value: object) -> Decimal:
    return Decimal(str(value or 0))


class PayoutGuard:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = SettlementRepository()

    async def _limits(self) -> tuple[Decimal, Decimal]:
        rules = await RiskRuleRepository().get_effective(self.session)
        single = _decimal(rules["R1_SINGLE_MAX"]["params"].get("max_amount"))
        daily = _decimal(rules["R4_DAILY_MAX"]["params"].get("daily_max"))
        return single, daily

    async def _facts(self, ticket: Ticket) -> tuple[Decimal, bool]:
        snapshot = await OrderSnapshotRepository().get(self.session, ticket.ticket_id)
        order_json = (snapshot.order_json or {}) if snapshot else {}
        user_json = (snapshot.user_json or {}) if snapshot else {}
        paid = _decimal(order_json.get("paid_amount"))
        risk = await UserRiskRepository().get(self.session, ticket.buyer_id)
        tags = set((risk.tags if risk else []) or [])
        blacklisted = bool(user_json.get("blacklisted")) or bool(
            tags & {"blacklist", "wool_attack"}
        )
        return paid, blacklisted

    async def evaluate(
        self,
        ticket: Ticket,
        amount: Decimal,
        *,
        channel: str,
        actor_role: OperatorRole | None = None,
        for_payout: bool = False,
    ) -> list[RuleHit]:
        """只评估硬边界，返回规则命中；规则开关不能关闭这里的红线。"""
        from app.modules.ops.breaker import current_level

        amount = _decimal(amount)
        hits: list[RuleHit] = []
        single_max, daily_max = await self._limits()
        paid, blacklisted = await self._facts(ticket)

        # 金额下界：只在「真的要打款」时校验。评分阶段推荐金额为 0 是合法的（驳回场景），
        # 若在这里拦会把正常驳回误变成 BLOCK，进而自动关闭工单。
        if for_payout and amount <= 0:
            hits.append(
                RuleHit(
                    "R_NON_POSITIVE", "赔付金额必须大于 0", RiskLevel.BLOCK, f"授权金额 {amount}"
                )
            )

        circuit = await current_level(self.session)
        if circuit >= 2 and channel == "AUTO":
            hits.append(
                RuleHit("R0_CIRCUIT", "熔断中关闭自动赔付", RiskLevel.HIGH, f"circuit_level={circuit}")
            )
        elif circuit >= 2 and channel == "MANUAL" and actor_role not in _IMMUNE_ROLES:
            hits.append(
                RuleHit(
                    "R0_CIRCUIT_MANUAL",
                    "熔断期间仅风控/管理员可人工放行",
                    RiskLevel.HIGH,
                    f"circuit_level={circuit}, role={actor_role}",
                )
            )

        # R1 不再是「禁止退款」，而是「谁有权批」：
        # 客服超过单笔阈值 → 由主管审批；主管超过更高阈值 → 由风控/财务双签。
        supervisor_max = _decimal(get_settings().risk.supervisor_payout_max)
        if amount > supervisor_max:
            hits.append(
                RuleHit(
                    "R1_SINGLE_MAX", "超出主管审批上限，需风控/财务双签", RiskLevel.HIGH,
                    f"授权金额 {amount} > 主管上限 {supervisor_max}",
                )
            )
        elif amount > single_max and (actor_role is None or actor_role is OperatorRole.CS):
            hits.append(
                RuleHit(
                    "R1_NEEDS_SUPERVISOR", "超出客服单笔权限，需主管审批", RiskLevel.HIGH,
                    f"授权金额 {amount} > 客服上限 {single_max}",
                )
            )
        if amount > paid:
            hits.append(
                RuleHit(
                    "R2_OVER_PAID", "赔付不得超过订单实付", RiskLevel.HIGH,
                    f"授权金额 {amount} > 订单实付 {paid}",
                )
            )
        else:
            remaining = await self.repo.remaining_order_amount(self.session, ticket.order_id, paid)
            if amount > remaining:
                hits.append(
                    RuleHit(
                        "R2_OVER_PAID", "赔付不得超过订单剩余可赔额度", RiskLevel.HIGH,
                        f"授权金额 {amount} > 订单剩余 {remaining}（含历史/在途）",
                    )
                )

        if blacklisted:
            hits.append(
                RuleHit("R3_BLACKLIST", "黑名单用户", RiskLevel.BLOCK, "用户命中黑名单/薅羊毛标记")
            )

        day_ledger = await self.session.get(
            SettlementLedgerModel, (BUYER_DAY_SCOPE, buyer_day_key(ticket.buyer_id))
        )
        day_used = (
            _decimal(day_ledger.reserved_amount) + _decimal(day_ledger.settled_amount)
            if day_ledger
            else Decimal("0")
        )
        if day_used + amount > daily_max:
            hits.append(
                RuleHit(
                    "R4_DAILY_MAX", "用户当日累计赔付超限", RiskLevel.HIGH,
                    f"已用/在途 {day_used} + 本次 {amount} > 上限 {daily_max}",
                )
            )
        return hits

    async def authorize(
        self,
        ticket: Ticket,
        amount: Decimal,
        *,
        channel: str,
        actor_role: OperatorRole | None = None,
        reason: str | None = None,
    ) -> None:
        """评估 + 预占；任何命中都拒绝授权，调用方不得自行放行。"""
        hits = await self.evaluate(
            ticket, amount, channel=channel, actor_role=actor_role, for_payout=True
        )
        if hits:
            raise PayoutGuardRejected(
                "资金授权被拒绝：" + "；".join(h.detail for h in hits),
                detail=[h.to_dict() for h in hits],
            )
        _, daily_max = await self._limits()
        paid, _ = await self._facts(ticket)
        await self.repo.reserve(
            self.session,
            ticket_id=ticket.ticket_id,
            round_no=ticket.appeal_count or 0,
            order_id=ticket.order_id,
            buyer_id=ticket.buyer_id,
            amount=_decimal(amount),
            paid_amount=paid,
            daily_max=daily_max,
            reason=reason,
        )


def settlement_scope_keys(order_id: str, buyer_id: str) -> tuple[str, str]:
    return (f"{ORDER_SCOPE}:{order_id}", f"{BUYER_DAY_SCOPE}:{buyer_day_key(buyer_id)}")
