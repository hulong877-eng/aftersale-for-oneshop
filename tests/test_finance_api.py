"""财务只读接口测试（docs/03 §7.1 契约）"""
from decimal import Decimal

from app.domain.enums import ClaimType, OperatorRole, TicketStatus
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import AuditLogModel, FundRecordModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from tests.conftest import seed_staff, staff_token


async def setup_data(session_factory):
    async with session_factory() as s:
        t = Ticket(
            ticket_id="AS20261201FIN0001",
            apply_no="AP_FIN_1",
            order_id="ORD-1001",
            buyer_id="buyer_1",
            claim_type=ClaimType.REFUND,
            claim_amount=59.9,
            trace_id="tr1",
            status_in=TicketStatus.FUND_FAILED,
            approve_amount=59.9,
            version=4,
        )
        await TicketRepository().add(s, t)
        await FundRepository_add(s, "FD_FIN_1", "AS20261201FIN0001", "FAILED")
        s.add(
            AuditLogModel(
                ticket_id="AS20261201FIN0001", action="FUND_FAILED",
                to_status="FUND_FAILED", operator_id="system_agent",
                operator_role="SYSTEM_AGENT",
            )
        )
        await s.commit()


async def FundRepository_add(s, fund_id, ticket_id, status):
    s.add(
        FundRecordModel(
            fund_id=fund_id, ticket_id=ticket_id, order_id="ORD-1001",
            amount=Decimal("59.9"), status=status,
        )
    )


async def test_finance_apis(client, session_factory):
    await seed_staff(session_factory, "fin_01", OperatorRole.FINANCE)
    await setup_data(session_factory)
    headers = {"Authorization": f"Bearer {staff_token('fin_01', OperatorRole.FINANCE)}"}

    r = await client.get("/api/v1/finance/fund-records", headers=headers)
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert len(items) == 1 and items[0]["fund_id"] == "FD_FIN_1"

    r = await client.get("/api/v1/finance/reconcile", headers=headers)
    assert r.status_code == 200
    assert len(r.json()["data"]["suspend_tickets"]) == 1

    r = await client.get(
        "/api/v1/finance/audit-logs", params={"ticket_id": "AS20261201FIN0001"}, headers=headers
    )
    assert r.status_code == 200
    assert r.json()["data"]["trail"][0]["action"] == "FUND_FAILED"


async def test_finance_apis_role_guarded(client, session_factory):
    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    headers = {"Authorization": f"Bearer {staff_token('cs_01', OperatorRole.CS)}"}
    r = await client.get("/api/v1/finance/fund-records", headers=headers)
    assert r.status_code == 403


async def test_admin_circuit_config(client, session_factory):
    await seed_staff(session_factory, "admin_01", OperatorRole.ADMIN)
    headers = {"Authorization": f"Bearer {staff_token('admin_01', OperatorRole.ADMIN)}"}
    r = await client.put("/api/v1/admin/config", json={"circuit_level": 2}, headers=headers)
    assert r.status_code == 200
    assert r.json()["data"]["circuit_level"] == 2
    r = await client.get("/api/v1/admin/config", headers=headers)
    assert r.json()["data"]["circuit_level"] == 2
    # 恢复
    await client.put("/api/v1/admin/config", json={"circuit_level": 0}, headers=headers)
