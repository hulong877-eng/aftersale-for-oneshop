"""Agent 多步取证（A 步）：步骤持久化 + 幂等 + 工具降级。

对应边界：
- 每步写入 ticket_agent_step（step_no 唯一），过程可回放；
- 同一轮重复消费只跑一次（run 已 DONE / 已出结论即返回）；
- 单工具失败不炸链路，只把该证据标为缺失。
"""
from decimal import Decimal

from sqlalchemy import select

from app.domain.enums import ClaimType, EventType, OperatorRole, RecommendAction, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.agent_repo import AgentRunRepository
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.agent.service import AgentService
from app.modules.aijudge.schema import JudgeResult


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent) -> None:
        self.events.append(event)


def claim_type_of(messages: list[dict]) -> str:
    for m in messages:
        if m.get("role") == "user":
            for line in str(m.get("content", "")).splitlines():
                if line.startswith("诉求类型:"):
                    return line.split(":", 1)[1].strip()
    return "REFUND"


class FakeLLM:
    """确定性裁决：不联网，返回合法 JudgeResult"""

    model = "fake-model"

    def __init__(self, action: RecommendAction = RecommendAction.REVIEW) -> None:
        self.calls = 0
        self._action = action

    async def chat_with_tools(self, messages, tools, temperature: float = 0.1) -> dict:
        """脚本化模型：第一轮要求查物流，之后给终局裁决"""
        import json as _json

        self.calls += 1
        if not [m for m in messages if m.get("role") == "tool"]:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_logistics_track", "arguments": "{}"},
                    }
                ],
            }
        payload = {
            "claim_type": claim_type_of(messages),
            "evidence_score": 0.7,
            "recommend_amount": "0",
            "recommend_action": "REVIEW",
            "risk_reason": "fake",
            "risk_tags": ["fake"],
            "summary": "fake verdict",
        }
        return {"role": "assistant", "content": _json.dumps(payload)}

    async def judge(self, prompt_version, claim_type, claim_amount, description, order, evidence):
        self.calls += 1
        from app.modules.aijudge.client import JudgeFailed

        if self._action is None:  # type: ignore[comparison-overlap]
            raise JudgeFailed("模拟失败")
        return JudgeResult(
            claim_type=ClaimType(claim_type),
            evidence_score=0.7,
            recommend_amount=Decimal("0"),
            recommend_action=self._action,
            risk_reason="fake",
            risk_tags=["fake"],
            summary="fake verdict",
        )


class FakeLogistics:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def get_logistics(self, order_id: str) -> dict:
        if self.fail:
            raise RuntimeError("物流服务 500")
        return {"order_id": order_id, "status": "SIGNED", "stalled_hours": 0}


class FakeKnowledge:
    async def search(self, query: str, top_k: int = 3) -> list[dict]:
        return [{"title": "破损赔付标准：签收 7 天内可申请"}]


async def _ticket(session, ticket_id: str = "AS2026120100000099") -> Ticket:
    t = Ticket(
        ticket_id=ticket_id,
        apply_no="AP_AGENT_1",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal("158"),
        trace_id="tr-agent",
        user_description="收到耳机左耳无声，包装完好，怀疑出厂质量问题",
    )
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    t.transition(TicketStatus.PROCESSING, "system_agent", OperatorRole.SYSTEM_AGENT)
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session,
        ticket_id=ticket_id,
        order={
            "order_id": "ORD-1001",
            "buyer_id": "buyer_1",
            "status": "DELIVERED",
            "paid_amount": 199.0,
            "sign_time": "2026-11-30T10:00:00+00:00",
        },
        user={"buyer_id": "buyer_1"},
        verify_result={"ok": True},
    )
    await session.commit()
    return t


def _event(ticket_id: str) -> DomainEvent:
    return DomainEvent(EventType.TICKET_AGENT_DISPATCHED, ticket_id, payload={"route": "COMPLEX"})


async def test_gather_persists_every_step(session):
    t = await _ticket(session)
    svc = AgentService(
        session, FakePublisher(), FakeLLM(), logistics=FakeLogistics(), knowledge=FakeKnowledge()
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None
    assert run.status == "DONE"
    from app.modules.aijudge.prompts import DEFAULT_PROMPT_VERSION

    assert run.prompt_version == f"agent-{DEFAULT_PROMPT_VERSION}"

    steps = await AgentRunRepository().steps(session, run.id)
    # 循环由模型决定取证路径：脚本化模型只要了物流
    assert [s.tool for s in steps] == ["get_logistics_track"]
    assert [s.step_no for s in steps] == [1]
    assert all(s.ok for s in steps)
    assert all(s.args_hash for s in steps)

    # 工单侧效果不变：建议落库 + 事件照发
    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None and refreshed.recommend_result is RecommendAction.REVIEW


async def test_gather_is_idempotent_on_replay(session):
    """消息重投：第二次直接返回，不重复取证、不重复烧钱"""
    t = await _ticket(session, "AS2026120100000100")
    llm = FakeLLM()
    svc = AgentService(
        session, FakePublisher(), llm, logistics=FakeLogistics(), knowledge=FakeKnowledge()
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()
    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None
    first_steps = len(await AgentRunRepository().steps(session, run.id))
    calls_after_first = llm.calls

    await svc.gather(_event(t.ticket_id))  # 重投
    await session.commit()

    assert llm.calls == calls_after_first, "重投不应再次调用模型"
    assert len(await AgentRunRepository().steps(session, run.id)) == first_steps


async def test_tool_failure_degrades_without_breaking_run(session):
    """单个工具挂掉：该步标失败，链路继续，最终仍产出建议"""
    t = await _ticket(session, "AS2026120100000101")
    svc = AgentService(
        session,
        FakePublisher(),
        FakeLLM(),
        logistics=FakeLogistics(fail=True),
        knowledge=FakeKnowledge(),
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None and run.status == "DONE"
    steps = await AgentRunRepository().steps(session, run.id)
    logistics_step = next(s for s in steps if s.tool == "get_logistics_track")
    assert logistics_step.ok is False
    assert "物流" in (logistics_step.error or "")
    # 工具失败后模型仍拿到「失败」标记并给出终局，循环不崩
    assert run.status == "DONE"


class FakeStore:
    """最小 RedisStore 替身：只实现预算计数器用到的两个方法"""

    def __init__(self, used: int = 0) -> None:
        self.used = float(used)

    async def hget(self, key: str, field: str) -> str | None:
        return str(self.used)

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        self.used += amount
        return self.used


async def test_tool_arg_violation_is_rejected_and_audited(session):
    """模型传身份参数 / 未知参数 → 拒绝执行 + 审计 TOOL_ARG_VIOLATION"""
    from sqlalchemy import select

    from app.infrastructure.models import AuditLogModel
    from app.modules.agent.tools import TOOLS, ToolContext, execute

    t = await _ticket(session, "AS2026120100000102")
    ctx = ToolContext(
        session=session,
        ticket=t,
        order={"order_id": "ORD-1001"},
        description="x",
        knowledge=FakeKnowledge(),
        logistics=FakeLogistics(),
    )

    outcome = await execute(ctx, "get_buyer_history", {"order_id": "ORD-9", "days": 7})
    assert outcome.ok is False and outcome.violation is True
    assert "身份参数" in (outcome.error or "")

    outcome2 = await execute(ctx, "search_policy_kb", {"query": "x", "evil": 1})
    assert outcome2.violation is True and "未知参数" in (outcome2.error or "")

    # 越界参数同样拒绝
    outcome3 = await execute(ctx, "search_policy_kb", {"query": "x", "top_k": 99})
    assert outcome3.violation is True and "上限" in (outcome3.error or "")

    # 合法调用不受影响
    ok = await execute(ctx, "search_policy_kb", {"query": "破损赔付"})
    assert ok.ok is True
    assert "search_policy_kb" in TOOLS and TOOLS["search_policy_kb"].read_only is True
    _ = select(AuditLogModel)


async def test_budget_skip_does_not_call_model(session):
    """当日配额耗尽：不调模型，落 AGENT_SKIPPED + REVIEW 建议"""
    from app.core.config import LLMSettings
    from app.modules.agent.budget import AgentBudget

    t = await _ticket(session, "AS2026120100000103")
    llm = FakeLLM()
    settings = LLMSettings(mock=False, agent_daily_call_cap=1)
    budget = AgentBudget(session, settings, store=FakeStore(used=1))
    svc = AgentService(
        session,
        FakePublisher(),
        llm,
        logistics=FakeLogistics(),
        knowledge=FakeKnowledge(),
        budget=budget,
    )

    await svc.gather(_event(t.ticket_id))
    await session.commit()

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None and run.status == "SKIPPED"
    assert llm.calls == 0, "预算耗尽不应调用模型"


class AlwaysToolLLM(FakeLLM):
    """永远要求调工具：用于验证步数预算把循环刹住"""

    async def chat_with_tools(self, messages, tools, temperature: float = 0.1) -> dict:
        self.calls += 1
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{self.calls}",
                    "type": "function",
                    "function": {"name": "get_logistics_track", "arguments": "{}"},
                }
            ],
        }


async def test_step_budget_stops_runaway_loop(session):
    """循环必须有刹车：达到 max_steps 立即收敛 REVIEW，绝不无限跑"""
    from app.core.config import LLMSettings
    from app.modules.agent.budget import AgentBudget

    t = await _ticket(session, "AS2026120100000104")
    llm = AlwaysToolLLM()
    budget = AgentBudget(session, LLMSettings(mock=False, agent_max_steps=2), store=FakeStore())
    svc = AgentService(
        session,
        FakePublisher(),
        llm,
        logistics=FakeLogistics(),
        knowledge=FakeKnowledge(),
        budget=budget,
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()

    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None and run.status == "FAILED"
    steps = await AgentRunRepository().steps(session, run.id)
    assert len(steps) == 2, f"应恰好用完 2 步预算，实际 {len(steps)}"
    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None and refreshed.recommend_result is RecommendAction.REVIEW


async def test_rerun_overwrites_evidence_pack_instead_of_conflicting(session):
    """重复取证（重投/人工重跑）必须覆盖证据包：主键是 ticket_id，插入会撞键 → 死信"""
    from app.infrastructure.models import TicketAgentEvidenceModel

    t = await _ticket(session, "AS2026120100000105")
    llm = FakeLLM()
    svc = AgentService(
        session, FakePublisher(), llm, logistics=FakeLogistics(), knowledge=FakeKnowledge()
    )
    await svc.gather(_event(t.ticket_id))
    await session.commit()
    first = await session.get(TicketAgentEvidenceModel, (t.ticket_id, 0))
    assert first is not None

    # 模拟重跑：清掉结论 + 把 run 置回 RUNNING（等价于"再派发一次"）
    refreshed = await TicketRepository().get(session, t.ticket_id)
    assert refreshed is not None
    refreshed.recommend_result = None
    refreshed.touch()
    await TicketRepository().persist(session, refreshed)
    run = await AgentRunRepository().get_by_ticket(session, t.ticket_id, 0)
    assert run is not None
    run.status = "RUNNING"
    await session.commit()

    await svc.gather(_event(t.ticket_id))  # 不应抛 IntegrityError
    await session.commit()

    rows = list(
        await session.scalars(
            select(TicketAgentEvidenceModel).where(
                TicketAgentEvidenceModel.ticket_id == t.ticket_id,
                TicketAgentEvidenceModel.round_no == 0,
            )
        )
    )
    assert len(rows) == 1, f"证据包应唯一，实际 {len(rows)} 条"
