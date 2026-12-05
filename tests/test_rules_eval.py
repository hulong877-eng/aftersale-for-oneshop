"""批次4 测试：风控规则运行时配置 + LLM 评估报告 + 异常分层埋点"""
from datetime import UTC, datetime

from app.domain.enums import ClaimType, EventType, OperatorRole, RecommendAction, TicketStatus
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure import metrics
from app.infrastructure.models import AuditLogModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.ops.eval_report import build_eval_report
from app.modules.risk.rule_config_repo import RiskRuleRepository
from app.modules.risk.service import RiskService


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        self.events.append(event)


async def setup_processing(session, ticket_id="AS20261201RUL0001", amount=150.0):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=amount,
        trace_id="tr1",
        status_in=TicketStatus.PROCESSING,
        recommend_result=RecommendAction.APPROVE,
        version=2,
    )
    await TicketRepository().add(session, t)
    await OrderSnapshotRepository().add(
        session, ticket_id,
        {"order_id": "ORD-1001", "paid_amount": 1000.0},  # 实付足够高，只让 R1 生效
        {"buyer_id": "buyer_1"}, {"passed": True},
    )
    await session.commit()


def risk_event(ticket_id="AS20261201RUL0001", amount="150") -> DomainEvent:
    return DomainEvent(
        EventType.AI_JUDGE_FINISHED, ticket_id,
        payload={"recommend_amount": amount},
        occurred_at=datetime.now(UTC),
    )


async def test_rule_config_disable_and_threshold_override(session):
    RiskRuleRepository.clear_cache()
    pub = FakePublisher()
    # 默认：150 > 100 → 命中 R1 强制人工
    await setup_processing(session)
    await RiskService(session, pub).evaluate(risk_event())
    t = await TicketRepository().get(session, "AS20261201RUL0001")
    assert t.status == TicketStatus.PENDING_REVIEW

    # 配置：关闭 R1 开关也不影响 PayoutGuard 的硬边界（开关只用于软规则展示）
    await RiskRuleRepository().upsert(session, "R1_SINGLE_MAX", enabled=False)
    await setup_processing(session, ticket_id="AS20261201RUL0002")
    await RiskService(session, pub).evaluate(risk_event(ticket_id="AS20261201RUL0002"))
    t2 = await TicketRepository().get(session, "AS20261201RUL0002")
    assert t2.status == TicketStatus.PENDING_REVIEW

    # 配置：阈值收紧到 50 → 60 也拦截
    await RiskRuleRepository().upsert(
        session, "R1_SINGLE_MAX", enabled=True, params={"max_amount": 50}
    )
    await setup_processing(session, ticket_id="AS20261201RUL0003", amount=60.0)
    await RiskService(session, pub).evaluate(risk_event(ticket_id="AS20261201RUL0003", amount="60"))
    t3 = await TicketRepository().get(session, "AS20261201RUL0003")
    assert t3.status == TicketStatus.PENDING_REVIEW
    RiskRuleRepository.clear_cache()


async def test_rule_api_get_and_put(client, session_factory):
    from tests.conftest import seed_staff, staff_token

    await seed_staff(session_factory, "risk_01", OperatorRole.RISK)
    headers = {"Authorization": f"Bearer {staff_token('risk_01', OperatorRole.RISK)}"}
    r = await client.get("/api/v1/risk/rules", headers=headers)
    assert r.status_code == 200
    rules = r.json()["data"]
    assert rules["R1_SINGLE_MAX"]["params"]["max_amount"] == 100

    r = await client.put(
        "/api/v1/risk/rules/R1_SINGLE_MAX",
        json={"params": {"max_amount": 80}},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["data"]["params"]["max_amount"] == 80

    # 恢复默认（避免影响其他测试）
    await client.put(
        "/api/v1/risk/rules/R1_SINGLE_MAX",
        json={"params": {"max_amount": 100}, "enabled": True},
        headers=headers,
    )


async def test_eval_report_metrics(session):
    """滚动窗口评估：一致率/转人工率/错判数计算正确"""
    now = datetime.now(UTC).replace(tzinfo=None)

    def seed(ticket_id, status, recommend, assigned):
        from app.infrastructure.models import TicketModel

        session.add(
            TicketModel(
                ticket_id=ticket_id, apply_no=f"AP_{ticket_id}", order_id="ORD-X",
                buyer_id="buyer_1", claim_type="REFUND", claim_amount=10.0,
                status=status.value, risk_level="LOW", approve_amount=10.0,
                final_result="APPROVE" if status == TicketStatus.SUCCESS_CLOSED else "REJECT",
                trace_id="tr1", version=3, created_at=now, updated_at=now,
            )
        )
        # 审计链序号必须唯一（uq_audit_ticket_seq）：测试直接构造时显式给 seq_no
        session.add(
            AuditLogModel(
                ticket_id=ticket_id, action="AI_JUDGED", to_status="PROCESSING",
                operator_id="system_agent", operator_role="SYSTEM_AGENT",
                llm_raw_json={"recommend_action": recommend}, seq_no=1,
            )
        )
        if assigned:
            session.add(
                AuditLogModel(
                    ticket_id=ticket_id, action="ASSIGNED", to_status="PENDING_REVIEW",
                    operator_id="cs_01", operator_role="CS", seq_no=2,
                )
            )

    seed("AS20261201EVL0001", TicketStatus.SUCCESS_CLOSED, "APPROVE", assigned=False)  # 一致
    seed("AS20261201EVL0002", TicketStatus.REJECTED_CLOSED, "REJECT", assigned=False)  # 一致
    seed("AS20261201EVL0003", TicketStatus.REJECTED_CLOSED, "APPROVE", assigned=True)  # 错判（人工拦截）
    seed("AS20261201EVL0004", TicketStatus.SUCCESS_CLOSED, "REVIEW", assigned=True)  # REVIEW 转人工，不计错判
    await session.commit()

    row = await build_eval_report(session)
    assert row is not None
    assert row.judged_total == 4
    assert row.auto_closed_total == 2
    assert row.transfer_total == 2
    assert row.misjudge_total == 1
    assert float(row.agree_rate) == 0.75  # 4 判 1 错判
    assert metrics.eval_misjudge_total._value.get() == 1


async def test_error_layer_metric(client, session_factory):
    """异常分层埋点：业务错误计数 business 层"""
    from tests.conftest import buyer_headers

    before = metrics.system_errors_total.labels(layer="business")._value.get()
    resp = await client.get(
        "/api/v1/buyer/tickets/AS_NOT_EXIST_1", headers=buyer_headers()
    )
    assert resp.status_code == 404
    assert metrics.system_errors_total.labels(layer="business")._value.get() == before + 1
