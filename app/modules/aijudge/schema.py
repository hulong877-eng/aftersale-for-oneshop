"""LLM 结构化输出 Schema：裁决推荐的唯一契约（docs/03 §7.2）

红线：LLM 输出只是「推荐」，不是裁决；资金放行必须过风控硬规则。
"""
import json
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.domain.enums import ClaimType, RecommendAction


class JudgeResult(BaseModel):
    """LLM 裁决推荐结果（JSON Schema 强校验）"""

    claim_type: ClaimType = Field(description="诉求分类：退款/部分补偿/补发/咨询/投诉")
    evidence_score: float = Field(ge=0, le=1, description="证据可信度评分 0-1")
    recommend_amount: Decimal = Field(ge=0, max_digits=10, decimal_places=2, description="推荐赔付金额")
    recommend_action: RecommendAction = Field(description="推荐动作：同意/驳回/人工复核")
    risk_reason: str = Field(min_length=1, max_length=500, description="风险理由")
    risk_tags: list[str] = Field(default_factory=list, max_length=10, description="风险标签")
    summary: str = Field(min_length=1, max_length=500, description="诉求摘要")

    @field_validator("risk_tags")
    @classmethod
    def tags_normalized(cls, v: list[str]) -> list[str]:
        return [t.strip() for t in v if t.strip()][:10]


def judge_schema_desc() -> str:
    """由 pydantic 模型生成给 LLM 的 JSON Schema 说明（单一来源，避免漂移）。"""
    schema = JudgeResult.model_json_schema()
    return (
        "输出严格遵循如下 JSON Schema（不要输出任何多余字段或解释文字）：\n"
        + json.dumps(schema, ensure_ascii=False, indent=2)
    )


# 兼容旧调用点：调用方仍可 import JUDGE_SCHEMA_DESC 拿到生成结果
JUDGE_SCHEMA_DESC = judge_schema_desc()
