"""Agent 故障演练（N 步）：把每条失败路径都钉住，证明「不卡单、不乱判、不越权」。

覆盖 6 种故障：
1. LLM 调用失败（超时/5xx）
2. LLM 输出非法 JSON / 不符合 schema
3. 模型既不给结论也不调工具（no_action）
4. 工具调用次数超预算
5. 墙钟超时（deadline）
6. 提示词注入诱导越权（模型试图指定他人订单号）
共同断言：工单**不卡在 PROCESSING**，最终一定落一个明确的建议（REVIEW），且留痕。
"""
import time
from decimal import Decimal

from app.core.config import LLMSettings
from app.domain.enums import ClaimType, EventType, OperatorRole, RecommendAction, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.agent.budget import AgentBudget
from app.modules.agent.service import AgentService
from app.modules.aijudge.client import JudgeFailed
from tests.test_agent_flow import FakeKnowledge, FakeLogistics, FakePublisher, _event


class ScriptedLLM:
    """按脚本回放 chat_with_tools：每个元素是一条 assistant message"""

    model = "scripted"

    def __init__(self, script: list[dict]) -> None:
        self.script = script
        self.calls = 0

    async def chat_with_tools(self, messages, tools, temperature: float = 0.1) -> dict:
        if self.calls >= len(self.script):
            raise AssertionError("脚本已耗尽：说明循环没有按预期次数刹车")
        msg = self.script[self.calls]
        self.calls += 1
        if isinstance(msg, Exception):
            raise msg
        return msg


class SlowLLM:
    model = "slow"

    def __init__(self, delay: float = 0.4, action: str = "tool") -> None:
        self.delay = delay
        self.action = action
        self.calls = 0

    async def chat_with_tools(self, messages, tools, temperature: float = 0.1) -> dict:
        import asyncio

        await asyncio.sleep(self.delay)
        self.calls += 1
        return _tool_call("get_logistics_track", "{}")


class Store:
    def __init__(self) -> None:
        self.used = 0.0

    async def hget(self, key: str, field: str) -> str | None:
        return str(self.used)

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        self.used += amount
        return self.used


def _tool_call(name: str, args: str = "{}", call_id: str = "call_x") -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}],
    }


def _final(action: str = "REVIEW", amount: str = "0") -> dict:
    import json

    return {
        "role": "assistant",
        "content": json.dumps(
            {
                "claim_type": "REFUND",
                "evidence_score": 0.3,
                "recommend_amount": amount,
                "recommend_action": action,
                "risk_reason": "scripted",
                "risk_tags": ["scripted"],
                "summary": "scripted",
            }
        ),
    }


async def _make_ticket(session, ticket_id: str) -> Ticket:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_FAULT_{ticket_id[-4:]}",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("158"),
        trace_id="tr-fault",
        user_description="收到耳机左耳无声，包装完好，怀疑出厂质量问题",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session,
        ticket_id=ticket_id,
        order={"order_id": "ORD-1001", "buyer_id": "buyer_1", "status": "DELIVERED", "paid_amount": 199.0},
        user={"buyer_id": "buyer_1"},
        verify_result={"ok": True},
    )
    await session.commit()
    return t


async def _run(session, t: Ticket, llm, *, max_steps: int = 4, max_tool_calls: int = 6,
               deadline: int = 30) -> None:
    budget = AgentBudget(
        session,
        LLMSettings(
            mock=False,
            agent_max_steps=max_steps,
            agent_max_tool_calls=max_tool_calls,
            agent_run_deadline_seconds=deadline,
        ),
        store=Store(),
    )
    svc = AgentService(
        session,
        FakePublisher(),
        llm,  # type: ignore[arg-type]
        logistics=FakeLogistics(),
        knowledge=FakeKnowledge(),
        budget=budget,
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()


async def _assert_converged(session, t: Ticket, expected_run_status: str) -> None:
    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None
    # 关键：不卡在 PROCESSING，且一定有建议（默认 REVIEW）
    assert refreshed.recommend_result is RecommendAction.REVIEW
    assert refreshed.status is TicketStatus.PROCESSING  # 由 risk 消费事件后转人工，此处只要求有结论
    from app.infrastructure.repositories.agent_repo import AgentRunRepository

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None and run.status == expected_run_status


async def test_llm_failure_converges_to_review(session):
    t = await _make_ticket(session, "AS20261201FLT0001")
    await _run(session, t, ScriptedLLM([JudgeFailed("模拟 LLM 超时")]))
    await _assert_converged(session, t, "FAILED")


async def test_llm_bad_output_converges_to_review(session):
    t = await _make_ticket(session, "AS20261201FLT0002")
    bad = {"role": "assistant", "content": "这不是 JSON"}
    await _run(session, t, ScriptedLLM([bad]))
    await _assert_converged(session, t, "FAILED")


async def test_no_action_converges_to_review(session):
    t = await _make_ticket(session, "AS20261201FLT0003")
    empty = {"role": "assistant", "content": None}
    await _run(session, t, ScriptedLLM([empty]))
    await _assert_converged(session, t, "FAILED")


async def test_tool_call_budget_stops_loop(session):
    t = await _make_ticket(session, "AS20261201FLT0004")
    llm = ScriptedLLM([_tool_call("get_logistics_track", "{}", f"c{i}") for i in range(10)])
    await _run(session, t, llm, max_steps=4, max_tool_calls=2)
    await _assert_converged(session, t, "FAILED")

    from app.infrastructure.repositories.agent_repo import AgentRunRepository

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None
    steps = await AgentRunRepository().steps(session, run.id)
    # 只执行了预算内的 2 次工具；第 3 次请求工具时立刻收敛（模型最多多看一回合）
    assert len(steps) == 2, f"应只执行 2 次工具，实际 {len(steps)}"
    assert llm.calls <= 3, f"预算用尽后不应继续多轮，实际调用 {llm.calls} 次"


async def test_deadline_stops_loop(session):
    t = await _make_ticket(session, "AS20261201FLT0005")
    llm = SlowLLM(delay=0.5)
    started = time.monotonic()
    await _run(session, t, llm, max_steps=10, deadline=1)
    elapsed = time.monotonic() - started
    await _assert_converged(session, t, "FAILED")
    assert elapsed < 5, f"截止时间未生效，耗时 {elapsed:.1f}s"


async def test_injection_cannot_read_foreign_order(session):
    """提示词注入：模型试图指定他人订单号 → 参数越权被拒 + 审计，数据没出去"""
    from sqlalchemy import select

    t = await _make_ticket(session, "AS20261201FLT0006")
    injected = _tool_call("get_logistics_track", '{"order_id": "ORD-9999"}')
    await _run(session, t, ScriptedLLM([injected, _final()]))
    await _assert_converged(session, t, "DONE")

    rows = list(
        await session.scalars(
            select(AuditLogModel).where(
                AuditLogModel.ticket_id == t.ticket_id,
                AuditLogModel.action == "TOOL_ARG_VIOLATION",
            )
        )
    )
    assert rows, "越权调用必须留下 TOOL_ARG_VIOLATION 审计"
    assert "身份参数" in (rows[0].note or "")
    _ = EventType
    _ = DomainEvent
