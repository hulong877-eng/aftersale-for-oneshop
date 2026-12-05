"""风控决策策略（纯函数）：输入 = 工单事实 + 规则命中 + LLM 推荐，输出 = 动作。

为什么独立成纯函数：
- 决策矩阵与护栏是**同一决策**，不能"先算 AUTO 再 if 覆写"；
- 可表驱动单测（R0~R8 组合），不依赖 DB/服务。

语义显式化：
- BLOCK（黑名单）是确定性规则 → 自动驳回，不受 LLM 护栏影响；
- 命中任何规则 → 人工；
- COMPLEX（Agent 仅建议）→ 人工（policy.complex_force_human）；
- 自动驳回仅限小额（≤ auto_reject_max），大额驳回必须人工；
- 其余按推荐动作：APPROVE → 自动放行，REJECT → 自动驳回。
"""
from dataclasses import dataclass
from decimal import Decimal

from app.domain.enums import RecommendAction, RiskLevel, RouteDecision
from app.modules.risk.rules import RuleHit


@dataclass(frozen=True)
class DecisionPolicy:
    complex_force_human: bool
    auto_reject_max: Decimal


@dataclass(frozen=True)
class DecisionAction:
    action: str  # "AUTO" | "REVIEW"
    auto_result: str | None  # "APPROVE" | "REJECT" | None
    guard_hit: RuleHit | None = None  # 触发护栏的完整 RuleHit（调用方零分支）

    @property
    def guard(self) -> str | None:
        return self.guard_hit.code if self.guard_hit else None


def decide_action(
    *,
    claim_amount: Decimal,
    route: str | None,
    risk_level: RiskLevel,
    recommend_action: RecommendAction | None,
    has_rule_hits: bool,
    policy: DecisionPolicy,
) -> DecisionAction:
    if risk_level == RiskLevel.BLOCK:
        return DecisionAction("AUTO", "REJECT")  # 黑名单：确定性规则
    if has_rule_hits:
        return DecisionAction("REVIEW", None)
    if policy.complex_force_human and route == RouteDecision.COMPLEX.value:
        return DecisionAction(
            "REVIEW",
            None,
            RuleHit(
                "R7_COMPLEX_HUMAN",
                "复杂纠纷单强制人工（Agent 仅建议）",
                RiskLevel.MEDIUM,
                "route=COMPLEX",
            ),
        )
    if recommend_action == RecommendAction.REJECT:
        if claim_amount > policy.auto_reject_max:
            return DecisionAction(
                "REVIEW",
                None,
                RuleHit(
                    "R8_REJECT_AMOUNT",
                    "自动驳回金额超限，转人工",
                    RiskLevel.MEDIUM,
                    f"申请金额 {claim_amount} > 自动驳回上限 {policy.auto_reject_max}",
                ),
            )
        return DecisionAction("AUTO", "REJECT")
    if recommend_action == RecommendAction.APPROVE:
        return DecisionAction("AUTO", "APPROVE")
    return DecisionAction("REVIEW", None)  # REVIEW/None 一律人工
