"""风控硬规则定义（docs/03 模块5）：独立于 LLM 的资损红线。

规则命中全部写入审计（规则 ID + 阈值 + 详情），资损复盘直接可查。
"""
from dataclasses import dataclass, field

from app.domain.enums import RiskLevel


@dataclass(frozen=True)
class RuleHit:
    code: str
    name: str
    level: RiskLevel
    detail: str

    def to_dict(self) -> dict:
        return {"code": self.code, "name": self.name, "level": self.level.value, "detail": self.detail}


@dataclass
class RiskDecision:
    """风控输出（docs/03 模块5）：风险等级 + 处置建议 + 命中清单"""

    risk_level: RiskLevel = RiskLevel.LOW
    action: str = "AUTO"  # AUTO(自动放行/驳回) / REVIEW(人工复核)
    auto_result: str | None = None  # action=AUTO 时的 APPROVE / REJECT
    hits: list[RuleHit] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def hits_payload(self) -> list[dict]:
        return [h.to_dict() for h in self.hits]

    def add(self, hit: RuleHit) -> None:
        self.hits.append(hit)
        self.reasons.append(f"{hit.code}: {hit.detail}")
        # 风险等级取所有命中的最高级
        if _level_rank(hit.level) > _level_rank(self.risk_level):
            self.risk_level = hit.level


def _level_rank(level: RiskLevel) -> int:
    return {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2, RiskLevel.BLOCK: 3}[level]
