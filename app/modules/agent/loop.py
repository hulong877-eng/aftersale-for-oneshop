"""Agent 预算化循环（B 步）：模型自主决定取证路径，但每一步都有硬边界。

循环形态：plan → (tool_call)* → final
终止条件（任一命中即收敛，绝不无限循环）：
  1. 模型给出终局裁决（final）
  2. 步数达到 max_steps
  3. 工具调用次数达到 max_tool_calls
  4. 墙钟超过 deadline（run 预算）
  5. 模型输出既不调工具也不给终局（视为异常）
  6. LLM 调用失败 / 输出不合法

输出仍是受 schema 约束的 JudgeResult —— 循环只影响「怎么取证」，不影响「能做什么」。
"""
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from app.domain.enums import ClaimType, RecommendAction
from app.modules.agent.tools import TOOLS, ToolOutcome
from app.modules.aijudge.client import JudgeFailed, LLMClient
from app.modules.aijudge.prompts import PROMPT_VERSIONS, build_user_message
from app.modules.aijudge.schema import JUDGE_SCHEMA_DESC, JudgeResult

log = logging.getLogger(__name__)


@dataclass
class LoopOutcome:
    """一轮循环的结果：result=None 表示没跑出裁决（调用方降级为人工）"""

    result: JudgeResult | None
    stopped: str  # final / max_steps / max_tool_calls / deadline / no_action / llm_failed
    steps: list[dict] = field(default_factory=list)
    tool_results: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


def _tools_payload() -> list[dict]:
    """把注册表转换成 OpenAI function calling 的 tools 结构（只读工具）"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.params,
            },
        }
        for spec in TOOLS.values()
        if spec.read_only
    ]


def _fallback_result(ticket_claim: ClaimType, note: str, tag: str) -> JudgeResult:
    return JudgeResult(
        claim_type=ticket_claim,
        evidence_score=0.0,
        recommend_amount=Decimal("0"),
        recommend_action=RecommendAction.REVIEW,
        risk_reason=note,
        risk_tags=[tag],
        summary="Agent 未能在预算内完成取证，转人工复核",
    )


def _parse_final(content: str) -> JudgeResult:
    return JudgeResult.model_validate(json.loads(content))


async def run_loop(
    *,
    llm: LLMClient,
    prompt_version: str,
    claim_type: str,
    claim_amount: Decimal,
    description: str,
    order: dict | None,
    evidence: list[dict],
    call_tool: Callable[[str, dict], Awaitable[ToolOutcome]],
    max_steps: int,
    max_tool_calls: int,
    deadline_seconds: int,
) -> LoopOutcome:
    """执行一轮受预算约束的取证循环。任何异常都收敛为 REVIEW，不向上抛。"""
    system = PROMPT_VERSIONS[prompt_version]
    messages: list[dict] = [
        {"role": "system", "content": system + "\n" + JUDGE_SCHEMA_DESC},
        {
            "role": "user",
            "content": build_user_message(claim_type, claim_amount, description, order, evidence),
        },
    ]
    tools = _tools_payload()
    steps: list[dict] = []
    tool_results: dict[str, Any] = {}
    started = time.monotonic()
    tool_calls_used = 0
    claim = ClaimType(claim_type)

    for step_no in range(1, max_steps + 1):
        if time.monotonic() - started > deadline_seconds:
            return LoopOutcome(
                _fallback_result(claim, f"Agent 超时 {deadline_seconds}s", "agent_deadline"),
                "deadline",
                steps,
                tool_results,
            )
        try:
            message = await llm.chat_with_tools(messages, tools)
        except JudgeFailed as exc:
            return LoopOutcome(
                _fallback_result(claim, f"Agent 调用失败: {exc}", "agent_failed"),
                "llm_failed",
                steps,
                tool_results,
                error=str(exc),
            )

        calls = message.get("tool_calls") or []
        content = message.get("content")

        if calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": calls,
                }
            )
            for call in calls:
                fn = (call.get("function") or {})
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except json.JSONDecodeError:
                    args = {}

                if tool_calls_used >= max_tool_calls:
                    return LoopOutcome(
                        _fallback_result(claim, "Agent 工具调用次数超预算", "agent_budget"),
                        "max_tool_calls",
                        steps,
                        tool_results,
                    )
                tool_calls_used += 1

                outcome = await call_tool(name, args)
                steps.append({"step_no": step_no, "tool": name, "ok": outcome.ok})
                if outcome.ok:
                    tool_results[name] = outcome.result
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id") or f"call_{tool_calls_used}",
                        "content": json.dumps(
                            {"ok": outcome.ok, "data": outcome.result}, ensure_ascii=False
                        )[:4000],
                    }
                )
            continue

        if content:
            try:
                result = _parse_final(content)
            except Exception as exc:  # 输出不合法：不猜，转人工
                return LoopOutcome(
                    _fallback_result(claim, f"Agent 输出不合法: {exc}", "agent_bad_output"),
                    "llm_failed",
                    steps,
                    tool_results,
                    error=str(exc),
                )
            return LoopOutcome(result, "final", steps, tool_results)

        # 既没调工具也没给结论：异常，收敛转人工
        return LoopOutcome(
            _fallback_result(claim, "Agent 未产出裁决", "agent_no_action"),
            "no_action",
            steps,
            tool_results,
        )

    return LoopOutcome(
        _fallback_result(claim, f"Agent 达到最大步数 {max_steps}", "agent_budget"),
        "max_steps",
        steps,
        tool_results,
    )


def summarize(outcome: LoopOutcome) -> dict:
    """可观测摘要：步数、终止原因、工具命中（写审计/日志用）"""
    return {
        "stopped": outcome.stopped,
        "steps": len(outcome.steps),
        "tools": [s["tool"] for s in outcome.steps],
        "ok": [s["ok"] for s in outcome.steps],
    }


def clamp_amount(result: JudgeResult, claim_amount: Decimal) -> JudgeResult:
    """不变量：建议金额不得超过诉求金额（模型给的数也要夹）"""
    if result.recommend_amount > claim_amount:
        return replace(result, recommend_amount=claim_amount)
    return result
