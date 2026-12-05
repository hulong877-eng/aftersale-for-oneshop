"""结构性保证测试：决策纯函数 / 事件契约 / 发件箱单一投递 / 补证据不重跑流水线"""
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.consumers.specs import EVENT_ROUTES, build_specs, validate_event_contracts
from app.domain.enums import EventType, RecommendAction, RiskLevel, RouteDecision
from app.infrastructure.models import TicketModel
from app.modules.risk.policy import DecisionAction, DecisionPolicy, decide_action
from app.modules.risk.rules import RuleHit


def _hit(code: str) -> RuleHit:
    return RuleHit(code, "", RiskLevel.MEDIUM, "")

_POLICY = DecisionPolicy(complex_force_human=True, auto_reject_max=50.0)


@pytest.mark.parametrize(
    ("claim", "route", "risk", "recommend", "has_hits", "expected"),
    [
        # 黑名单：确定性规则，即使有大额/复杂也不受护栏影响
        (500.0, RouteDecision.COMPLEX.value, RiskLevel.BLOCK, RecommendAction.APPROVE, True,
         DecisionAction("AUTO", "REJECT")),
        # 命中规则 → 人工
        (10.0, None, RiskLevel.HIGH, RecommendAction.APPROVE, True, DecisionAction("REVIEW", None)),
        # 复杂单：Agent 仅建议 → 人工（护栏 R7 随决策返回 RuleHit）
        (10.0, RouteDecision.COMPLEX.value, RiskLevel.LOW, RecommendAction.APPROVE, False,
         DecisionAction("REVIEW", None, _hit("R7_COMPLEX_HUMAN"))),
        # 小额驳回：允许自动
        (30.0, None, RiskLevel.LOW, RecommendAction.REJECT, False,
         DecisionAction("AUTO", "REJECT")),
        # 大额驳回：转人工（护栏 R8）
        (80.0, None, RiskLevel.LOW, RecommendAction.REJECT, False,
         DecisionAction("REVIEW", None, _hit("R8_REJECT_AMOUNT"))),
        # 简单单同意：自动放行
        (30.0, RouteDecision.SIMPLE.value, RiskLevel.LOW, RecommendAction.APPROVE, False,
         DecisionAction("AUTO", "APPROVE")),
        # LLM 建议人工
        (30.0, None, RiskLevel.MEDIUM, RecommendAction.REVIEW, False,
         DecisionAction("REVIEW", None)),
        # LLM 无输出
        (30.0, None, RiskLevel.LOW, None, False, DecisionAction("REVIEW", None)),
    ],
)
def test_decide_action_table(claim, route, risk, recommend, has_hits, expected):
    got = decide_action(
        claim_amount=claim,
        route=route,
        risk_level=risk,
        recommend_action=recommend,
        has_rule_hits=has_hits,
        policy=_POLICY,
    )
    if expected.guard_hit is not None:
        # 护栏命中：只比较规则编码（detail 含金额等上下文）
        assert got.guard == expected.guard
        assert got.action == expected.action and got.auto_result == expected.auto_result
    else:
        assert got == expected


def test_event_contract_complete():
    """启动自检：每个事件都有消费者、通知事件都有模板、路由队列都存在"""
    validate_event_contracts()
    assert set(EVENT_ROUTES) == set(EventType)
    # enforce 模式不建 shadow 专用队列
    queues = {s.name for s in build_specs()}
    assert "q.ai_judge" not in queues
    assert {"q.info_verify", "q.triage", "q.agent_complex", "q.notify"} <= queues


class _Recorder:
    """记录发布事件的发布器替身"""

    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event, routing_key=None) -> None:
        self.events.append(event)


async def _create_ticket(client, apply_no: str) -> str:
    from tests.conftest import buyer_headers

    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": apply_no,
            "order_id": "ORD-1001",
            "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "30.00",
            "description": "商品有划痕",
            "evidence": [{"type": "TEXT", "content": "划痕"}],
        },
        headers=buyer_headers(),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["ticket_id"]


async def test_create_only_stages_event_not_publish(client):
    """受理路径不得同步调 MQ：只登记发件箱（HTTP 延迟与 MQ 解耦）"""
    rec = _Recorder()
    client._transport.app.state.publisher = rec  # type: ignore[attr-defined]
    await _create_ticket(client, "AP_STRUCT_OUTBOX")
    assert rec.events == []  # 没有任何同步发布


async def test_add_evidence_triggers_rejudge(client, session_factory):
    """补证据是重新判定命令：人工队列工单回到 PROCESSING 并登记重判事件"""
    rec = _Recorder()
    client._transport.app.state.publisher = rec  # type: ignore[attr-defined]
    tid = "AS20261202EV00001"
    now = datetime.now(UTC).replace(tzinfo=None)
    async with session_factory() as s:
        s.add(
            TicketModel(
                ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-3001", buyer_id="buyer_1",
                claim_type="REFUND", claim_amount=Decimal("30.00"), status="PENDING_REVIEW",
                risk_level="MEDIUM", trace_id="t1", version=3, created_at=now, updated_at=now,
            )
        )
        await s.commit()

    from tests.conftest import buyer_headers

    resp = await client.post(
        f"/api/v1/buyer/tickets/{tid}/evidences",
        json={"evidence": [{"type": "IMAGE", "content": "补充破损特写"}]},
        headers=buyer_headers(),
    )
    assert resp.status_code == 200, resp.text
    async with session_factory() as s:
        row = await s.get(TicketModel, tid)
        assert row.status == "PROCESSING"
        from app.domain.enums import EventType
        from tests.conftest import outbox_events

        assert EventType.EVIDENCE_RESUBMITTED in [e.event_type for e in await outbox_events(s)]
    assert rec.events == []  # 仍只登记事务性发件箱，不直接发 MQ


def test_commit_points_are_only_at_boundaries():
    """结构不变量：领域/业务代码只能 flush；显式 commit/rollback 只允许出现在「用例边界」。

    边界白名单：
    - infrastructure/db.py：HTTP / MQ / cron 共用的 unit_of_work；
    - modules/fund/reconcile.py：逐单 SAVEPOINT 的 commit/rollback；
    - api/**：HTTP 用例边界。依赖出口的 commit 发生在**响应发出之后**，
      端点若要「先落库再响应」（客户端拿到 id 后立刻回读必须可见），
      就必须在返回前显式提交，否则会出现读己之写 404 的竞态。
    """
    import ast
    from pathlib import Path

    app_root = Path(__file__).resolve().parents[1] / "app"
    allowed = {
        "infrastructure/db.py",  # HTTP / MQ / cron 共用的 unit_of_work
        "modules/fund/reconcile.py",  # 逐单 SAVEPOINT 的 commit/rollback
    }
    violations = []
    for path in app_root.rglob("*.py"):
        rel = path.relative_to(app_root).as_posix()
        if rel in allowed or rel.startswith("api/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr in ("commit", "rollback"):
                violations.append(f"{rel}:{node.lineno} {node.func.attr}")
    assert violations == [], "事务提交点泄漏到业务层: " + ", ".join(violations)
