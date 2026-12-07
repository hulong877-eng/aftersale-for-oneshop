"""LLM 客户端：OpenAI 兼容协议 + 结构化输出强校验 + Mock 模式（docs/03 模块4）

- 超时：LLM 是慢 IO，超时直接升级人工，不阻塞链路
- 解析失败/字段缺失：一律抛 JudgeFailed，由裁决服务强制人工
- mock 模式：无 API Key 时确定性裁决（本地开发/演示/CI）
"""
import json
from decimal import Decimal

import httpx
from pydantic import ValidationError

from app.core.config import LLMSettings
from app.domain.enums import ClaimType, RecommendAction
from app.modules.aijudge.prompts import PROMPT_VERSIONS, build_user_message
from app.modules.aijudge.schema import JUDGE_SCHEMA_DESC, JudgeResult


class JudgeFailed(Exception):
    """LLM 调用失败或输出不合法：裁决服务据此强制人工"""


class LLMClient:
    def __init__(self, settings: LLMSettings) -> None:
        self._s = settings
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=httpx.Timeout(settings.timeout_seconds, connect=5.0),
            headers={"Authorization": f"Bearer {settings.api_key}"},
        )
        # 最近一次真实模型调用的 token 用量（prompt/completion/total），评测与成本核算用
        self.usage: dict | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def judge(
        self,
        prompt_version: str,
        claim_type: str,
        claim_amount: Decimal,
        description: str,
        order: dict | None,
        evidence: list[dict],
    ) -> JudgeResult:
        if self._s.mock:
            return self._mock_judge(claim_type, claim_amount, description, evidence)
        import time as _time

        from app.infrastructure.metrics import llm_call_total, llm_duration_seconds

        start = _time.monotonic()
        try:
            result = await self._call(
                prompt_version, claim_type, claim_amount, description, order, evidence
            )
            llm_call_total.labels(outcome="ok").inc()
            llm_duration_seconds.observe(_time.monotonic() - start)
            return result
        except JudgeFailed:
            llm_call_total.labels(outcome="failed").inc()
            llm_duration_seconds.observe(_time.monotonic() - start)
            raise

    async def chat_with_tools(
        self, messages: list[dict], tools: list[dict], temperature: float = 0.1
    ) -> dict:
        """一回合对话（支持 function calling）：返回 assistant message 原始结构。

        模型可以返回 tool_calls（要求取证）或 content（最终裁决 JSON）。
        """
        if self._s.mock:
            return self._mock_chat(messages)
        try:
            resp = await self._client.post(
                "/chat/completions",
                json={
                    "model": self._s.model,
                    "temperature": temperature,
                    "messages": messages,
                    "tools": tools,
                    "tool_choice": "auto",
                },
            )
            resp.raise_for_status()
            body = resp.json()
            self.usage = body.get("usage")
            return body["choices"][0]["message"]
        except (httpx.HTTPError, KeyError, IndexError) as exc:
            raise JudgeFailed(str(exc)) from exc

    @staticmethod
    def _mock_chat(messages: list[dict]) -> dict:
        """Mock 模型：先要求查物流，再给出终局裁决，用于本地/CI 跑通循环"""
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_mock_1",
                        "type": "function",
                        "function": {"name": "get_logistics_track", "arguments": "{}"},
                    },
                    {
                        "id": "call_mock_2",
                        "type": "function",
                        "function": {
                            "name": "search_policy_kb",
                            "arguments": '{"query": "售后政策"}',
                        },
                    },
                ],
            }
        payload = {
            "claim_type": "REFUND",
            "evidence_score": 0.6,
            "recommend_amount": "0",
            "recommend_action": "REVIEW",
            "risk_reason": "mock 循环：已取物流证据，建议人工复核",
            "risk_tags": ["mock_loop"],
            "summary": "mock 多步取证完成",
        }
        return {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}

    async def _call(
        self,
        prompt_version: str,
        claim_type: str,
        claim_amount: Decimal,
        description: str,
        order: dict | None,
        evidence: list[dict],
    ) -> JudgeResult:
        system = PROMPT_VERSIONS[prompt_version]
        user = build_user_message(claim_type, claim_amount, description, order, evidence)
        try:
            resp = await self._client.post(
                "/chat/completions",
                json={
                    "model": self._s.model,
                    "temperature": 0.1,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system + "\n" + JUDGE_SCHEMA_DESC},
                        {"role": "user", "content": user},
                    ],
                },
            )
            resp.raise_for_status()
            body = resp.json()
            self.usage = body.get("usage")
            content = body["choices"][0]["message"]["content"]
            return JudgeResult.model_validate(json.loads(content))
        except (httpx.HTTPError, KeyError, IndexError, json.JSONDecodeError, ValidationError) as exc:
            raise JudgeFailed(str(exc)) from exc

    @staticmethod
    def _mock_judge(
        claim_type: str,
        claim_amount: Decimal,
        description: str,
        evidence: list[dict],
    ) -> JudgeResult:
        """确定性 Mock 裁决：描述含缺陷关键词 → 同意；无证据且描述含糊 → 人工复核；其余驳回"""
        ct = ClaimType(claim_type)
        defect_words = ("划痕", "破损", "坏", "描述不符", "少发", "漏发", "质量问题", "发错")
        has_defect = any(w in description for w in defect_words)
        has_evidence = bool(evidence and any((e.get("content") or e.get("file_urls")) for e in evidence))
        has_image = bool(evidence and any(e.get("file_urls") for e in evidence))
        if has_defect and has_evidence:
            return JudgeResult(
                claim_type=ct,
                evidence_score=0.95 if has_image else 0.85,
                recommend_amount=claim_amount,
                recommend_action=RecommendAction.APPROVE,
                risk_reason="举证完整且与订单关联，历史无异常",
                risk_tags=["evidence_ok"],
                summary=f"买家主张{claim_amount}元，举证充分",
            )
        if has_defect:
            return JudgeResult(
                claim_type=ct,
                evidence_score=0.6,
                recommend_amount=claim_amount,
                recommend_action=RecommendAction.REVIEW,
                risk_reason="有缺陷描述但缺少图片佐证",
                risk_tags=["evidence_weak"],
                summary="举证不足，建议人工复核",
            )
        return JudgeResult(
            claim_type=ct,
            evidence_score=0.2,
            recommend_amount=Decimal("0"),
            recommend_action=RecommendAction.REJECT,
            risk_reason="诉求依据不足",
            risk_tags=["no_evidence"],
            summary="无有效举证，建议驳回",
        )
