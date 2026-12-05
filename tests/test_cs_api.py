"""客服 API 集成测试：待办/领取/聚合/复核（docs/03 §7.1 契约）"""
from datetime import UTC, datetime

from app.domain.enums import ClaimType, OperatorRole, RiskLevel, TicketStatus
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository
from app.infrastructure.repositories.ticket_repo import TicketRepository
from tests.conftest import seed_staff, staff_token


async def setup_pending(session_factory, ticket_id: str) -> None:
    async with session_factory() as s:
        t = Ticket(
            ticket_id=ticket_id,
            apply_no=f"AP_{ticket_id}",
            order_id="ORD-1001",
            buyer_id="buyer_1",
            claim_type=ClaimType.REFUND,
            claim_amount=59.9,
            trace_id="tr1",
            status_in=TicketStatus.PENDING_REVIEW,
            risk_level=RiskLevel.HIGH,
            expire_time=datetime.now(UTC),
            version=3,
        )
        await TicketRepository().add(s, t)
        await OrderSnapshotRepository().add(
            s,
            ticket_id,
            {"order_id": t.order_id, "paid_amount": 59.9},
            {"buyer_id": t.buyer_id, "blacklisted": False},
            {"passed": True},
        )
        s.add(
            AuditLogModel(
                ticket_id=ticket_id,
                action="RISK_EVALUATED",
                to_status="PENDING_REVIEW",
                operator_id="system_agent",
                operator_role="SYSTEM_AGENT",
                rule_hits_json=[{"code": "R1_SINGLE_MAX", "name": "单笔赔付超阈值", "level": "HIGH", "detail": "x"}],
            )
        )
        await s.commit()


async def test_cs_workbench_flow(client, session_factory):
    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    await setup_pending(session_factory, "AS20261201WBS0001")
    token = staff_token("cs_01", OperatorRole.CS)
    headers = {"Authorization": f"Bearer {token}"}

    # 待办可见「未分配 ∪ 分配给自己的」：未分配工单可直接领取
    r = await client.get("/api/v1/cs/todos", headers=headers)
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert len(items) == 1 and items[0]["ticket_id"] == "AS20261201WBS0001"
    assert items[0]["assigned_cs_id"] is None

    # 领取
    r = await client.post("/api/v1/cs/tickets/AS20261201WBS0001/assign", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"]["assigned_cs_id"] == "cs_01"

    # 待办可见
    r = await client.get("/api/v1/cs/todos", headers=headers)
    assert len(r.json()["data"]["items"]) == 1

    # 聚合详情
    r = await client.get("/api/v1/cs/tickets/AS20261201WBS0001", headers=headers)
    assert r.status_code == 200
    detail = r.json()["data"]
    assert detail["rule_hits"][0]["code"] == "R1_SINGLE_MAX"

    # 复核同意（50 元，未超上限）
    r = await client.post(
        "/api/v1/cs/tickets/AS20261201WBS0001/review",
        json={"action": "approve", "amount": "50.00", "note": "部分补偿"},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["data"]["status"] == "FUNDING"

    # 复核后待办清空
    r = await client.get("/api/v1/cs/todos", headers=headers)
    assert r.json()["data"]["items"] == []


async def test_cs_cannot_review_unassigned(client, session_factory):
    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    await setup_pending(session_factory, "AS20261201WBS0002")
    token = staff_token("cs_01", OperatorRole.CS)
    headers = {"Authorization": f"Bearer {token}"}
    r = await client.post(
        "/api/v1/cs/tickets/AS20261201WBS0002/review",
        json={"action": "reject"},
        headers=headers,
    )
    assert r.status_code == 403
    assert r.json()["code"] == "FORBIDDEN"


async def test_risk_role_can_see_all_todos(client, session_factory):
    await seed_staff(session_factory, "risk_01", OperatorRole.RISK)
    await setup_pending(session_factory, "AS20261201WBS0003")
    token = staff_token("risk_01", OperatorRole.RISK)
    headers = {"Authorization": f"Bearer {token}"}
    r = await client.get("/api/v1/cs/todos", headers=headers)
    assert r.status_code == 200
    assert len(r.json()["data"]["items"]) == 1  # 风控可见未分配工单
