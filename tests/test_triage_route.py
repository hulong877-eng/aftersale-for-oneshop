"""分诊路由 + 模板决策 + Agent 取证 + shadow 模式测试（LLM 退出高频主链路）"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.domain.enums import (
    ClaimType,
    EventType,
    RecommendAction,
    RouteDecision,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import (
    AuditLogModel,
    EvidenceModel,
    TicketAgentEvidenceModel,
)
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.agent.service import AgentService
from app.modules.aijudge.client import LLMClient
from app.modules.triage.config_repo import RouteConfigRepository
from app.modules.triage.service import TriageService
from app.modules.triage.template_decision import TemplateDecision
from tests.conftest import outbox_events


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        self.events.append(event)


@pytest.fixture(autouse=True)
def _clear_caches():
    RouteConfigRepository.clear_cache()
    yield
    RouteConfigRepository.clear_cache()


async def setup_processing(
    session,
    ticket_id="AS20261201TRI0001",
    claim_type: ClaimType = ClaimType.REFUND,
    amount: float = 50.0,
    evidence_types=("TEXT",),
    description: str = "商品有划痕",
):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=claim_type,
        claim_amount=amount,
        trace_id="tr1",
        status_in=TicketStatus.PROCESSING,
        version=2,
        user_description=description,
    )
    await TicketRepository().add(session, t)
    # 模板判定读取结构化售后申请：商家原因 + 已收到（证据由用例决定）
    from app.domain.aftersale.reasons import AfterSaleReason
    from app.domain.aftersale.request import AfterSaleRequest, AfterSaleType
    from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository

    await AfterSaleRequestRepository().save(
        session,
        AfterSaleRequest(
            after_sale_type=AfterSaleType.REFUND,
            goods_received=True,
            reason=AfterSaleReason.QUALITY if claim_type is ClaimType.REFUND else AfterSaleReason.NO_LONGER_WANT,
            refund_amount=Decimal(str(amount)),
            description=description,
        ),
        ticket_id,
    )
    for i, et in enumerate(evidence_types, start=1):
        session.add(
            EvidenceModel(
                ticket_id=ticket_id, seq_no=i, type=et, content=f"证据{i}",
                file_urls=["http://example.com/evidence.jpg"] if et == "IMAGE" else None,
                created_by="buyer_1",
            )
        )
    session.add(
        AuditLogModel(
            ticket_id=ticket_id, action="CREATED", to_status="INIT",
            operator_id="buyer_1", operator_role="BUYER", note=description,
        )
    )
    await OrderSnapshotRepository().add(
        session, ticket_id,
        {"order_id": f"ORD-{ticket_id[-4:]}", "paid_amount": 100.0, "status": "DELIVERED",
         "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat()},
        {"buyer_id": "buyer_1"}, {"passed": True},
    )
    await session.commit()
    return t


def triage_event(ticket_id="AS20261201TRI0001") -> DomainEvent:
    return DomainEvent(EventType.INFO_VERIFY_SUCCESS, ticket_id, payload={},
                       occurred_at=datetime.now(UTC))


# ---------- 分诊打分矩阵 ----------

async def test_route_simple_consult(session):
    pub = FakePublisher()
    await setup_processing(session, claim_type=ClaimType.CONSULT, description="什么时候发货")
    result = await TriageService(session, pub).route(triage_event())
    assert result.route == RouteDecision.SIMPLE


async def test_route_grey_complaint(session):
    pub = FakePublisher()
    await setup_processing(session, claim_type=ClaimType.COMPLAINT, description="服务态度差")
    result = await TriageService(session, pub).route(triage_event())
    assert result.route == RouteDecision.GREY
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    assert t.route == "GREY"
    assert t.route_reason["score"] == 3


async def test_route_complex_by_score(session):
    pub = FakePublisher()
    await setup_processing(
        session, claim_type=ClaimType.COMPLAINT,
        evidence_types=("TEXT", "IMAGE", "CHAT"),
        description="投诉：商品描述不符",
    )
    # 叠加历史风险标签（+4）：投诉 3 + 多证据 2 + 历史风险 4 = 9 → COMPLEX
    from app.modules.risk.user_risk_repo import UserRiskRepository

    await UserRiskRepository().update_stats(session, "buyer_1", tags=["wool_attack"])
    result = await TriageService(session, pub).route(triage_event())
    assert result.route == RouteDecision.COMPLEX
    assert result.score >= 6


async def test_route_complex_by_hard_gates(session):
    pub = FakePublisher()
    # 大额硬闸
    await setup_processing(session, ticket_id="AS20261201TRI0002", amount=150.0)
    r1 = await TriageService(session, pub).route(triage_event("AS20261201TRI0002"))
    assert r1.route == RouteDecision.COMPLEX

    # 高危词硬闸
    await setup_processing(
        session, ticket_id="AS20261201TRI0003", amount=30.0, description="不给解决我就去12315投诉"
    )
    r2 = await TriageService(session, pub).route(triage_event("AS20261201TRI0003"))
    assert r2.route == RouteDecision.COMPLEX


# ---------- 模板决策（零 LLM） ----------

async def test_template_approve_small_refund(session):
    await setup_processing(session, evidence_types=("IMAGE",))
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    snapshot = await OrderSnapshotRepository().get(session, t.ticket_id)
    action, amount, note = await TemplateDecision().decide(session, t, snapshot.order_json)
    assert action == RecommendAction.APPROVE
    assert amount == Decimal("50.0")


async def test_template_review_without_evidence(session):
    await setup_processing(session, evidence_types=())
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    snapshot = await OrderSnapshotRepository().get(session, t.ticket_id)
    action, amount, _ = await TemplateDecision().decide(session, t, snapshot.order_json)
    assert action == RecommendAction.REVIEW


# ---------- Agent 多步取证 ----------

def logistics_transport(status="STALLED"):
    return httpx.MockTransport(
        lambda req: httpx.Response(200, json={
            "order_id": "ORD-1001", "status": status, "stalled_hours": 80,
            "timeline": ["已揽收", "停滞"],
        })
    )


def kb_transport():
    return httpx.MockTransport(
        lambda req: httpx.Response(200, json={
            "hits": [{"id": "kb-001", "title": "售后时效说明", "content": "30 天内"}]
        })
    )


async def test_agent_gather_persists_evidence_pack(session):
    from app.modules.agent.clients import KnowledgeClient, LogisticsClient

    await setup_processing(session, ticket_id="AS20261201AGT0001", amount=150.0)
    pub = FakePublisher()
    svc = AgentService(
        session, pub, LLMClient(__import__("app.core.config", fromlist=["LLMSettings"]).LLMSettings(mock=True)),
        logistics=LogisticsClient(transport=logistics_transport()),
        knowledge=KnowledgeClient(transport=kb_transport()),
    )
    await svc.gather(triage_event("AS20261201AGT0001"))

    t = await TicketRepository().get(session, "AS20261201AGT0001")
    assert t.recommend_result is not None
    assert t.prompt_version.startswith("agent-")
    pack = await session.get(TicketAgentEvidenceModel, ("AS20261201AGT0001", 0))
    assert pack is not None
    assert pack.pack["logistics"]["status"] == "STALLED"
    assert pack.pack["kb_hits"]
    assert [e.event_type for e in await outbox_events(session)] == [EventType.AI_JUDGE_FINISHED]


# ---------- 分诊分流（消费者处理层） ----------

async def test_dispatch_simple_auto_decided(session):
    from app.consumers.handlers import handle_triage

    await setup_processing(session, evidence_types=("IMAGE",))
    pub = FakePublisher()
    await handle_triage(session, pub, triage_event())
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    assert t.recommend_result == RecommendAction.APPROVE
    assert t.prompt_version == "template-v1"
    assert [e.event_type for e in await outbox_events(session)] == [EventType.AI_JUDGE_FINISHED]
    assert (await outbox_events(session))[0].payload["route"] == "SIMPLE"


async def test_dispatch_grey_pending_review(session):
    from app.consumers.handlers import handle_triage

    await setup_processing(session, claim_type=ClaimType.COMPLAINT, description="服务差")
    pub = FakePublisher()
    await handle_triage(session, pub, triage_event())
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    assert t.status == TicketStatus.PENDING_REVIEW
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_PENDING_REVIEW]


async def test_dispatch_complex_to_agent(session):
    from app.consumers.handlers import handle_triage

    await setup_processing(session, amount=150.0)
    pub = FakePublisher()
    await handle_triage(session, pub, triage_event())
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    assert t.route == "COMPLEX"
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_AGENT_DISPATCHED]


async def test_dispatch_shadow_mode_legacy(session):
    from app.consumers.handlers import handle_triage

    await setup_processing(session, amount=150.0)  # 本应 COMPLEX
    await RouteConfigRepository().upsert(session, {"mode": "shadow"})
    pub = FakePublisher()
    await handle_triage(session, pub, triage_event())
    # shadow：记录路由 + 走旧 LLM 单步，不做 SIMPLE/COMPLEX 分流
    t = await TicketRepository().get(session, "AS20261201TRI0001")
    assert t.route == "COMPLEX"
    assert [e.event_type for e in await outbox_events(session)] == [EventType.TICKET_LEGACY_JUDGE]
