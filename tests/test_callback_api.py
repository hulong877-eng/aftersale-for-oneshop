"""资金回调 API 集成测试：验签拒绝 / 幂等签收（docs/03 §7.2 契约）"""
import time
from datetime import UTC, datetime
from decimal import Decimal

from app.domain.enums import ClaimType, TicketStatus
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import FundRecordModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fund.fund_repo import FundRepository
from app.modules.fund.signing import compute_sign


async def setup_funding(session_factory, ticket_id="AS20261201CBK0001", fund_id="FD1"):
    async with session_factory() as s:
        t = Ticket(
            ticket_id=ticket_id,
            apply_no=f"AP_{ticket_id}",
            order_id="ORD-1001",
            buyer_id="buyer_1",
            claim_type=ClaimType.REFUND,
            claim_amount=59.9,
            trace_id="tr1",
            status_in=TicketStatus.FUNDING,
            approve_amount=59.9,
            final_result="APPROVE",
            version=4,
        )
        await TicketRepository().add(s, t)
        await FundRepository().add(
            s,
            FundRecordModel(
                fund_id=fund_id,
                ticket_id=ticket_id,
                order_id="ORD-1001",
                amount=Decimal("59.9"),
                status="PROCESSING",
            ),
        )
        await s.commit()


def payload(fund_id="FD1", status="SUCCESS", valid=True) -> dict:
    ts = int(time.time())
    sign = (
        compute_sign(fund_id, "CB0001", status, ts, "aftersale-demo-secret")
        if valid
        else "0" * 64
    )
    return {
        "fund_id": fund_id,
        "callback_id": "CB0001",
        "status": status,
        "paid_at": datetime.now(UTC).isoformat(),
        "timestamp": ts,
        "sign": sign,
    }


async def test_callback_valid_received(client, session_factory):
    await setup_funding(session_factory)
    resp = await client.post("/api/v1/callback/fund", json=payload())
    assert resp.status_code == 200
    assert resp.json()["data"]["received"] is True


async def test_callback_invalid_sign_rejected(client, session_factory):
    await setup_funding(session_factory)
    resp = await client.post("/api/v1/callback/fund", json=payload(valid=False))
    assert resp.status_code == 422
    assert resp.json()["code"] == "BUSINESS_RULE_VIOLATION"


async def test_callback_duplicate_idempotent(client, session_factory):
    await setup_funding(session_factory)
    r1 = await client.post("/api/v1/callback/fund", json=payload())
    r2 = await client.post("/api/v1/callback/fund", json=payload())
    assert r1.json()["data"]["received"] is True
    assert r2.status_code == 200
    assert r2.json()["data"]["received"] is False  # 已处理，不重复变更


async def test_callback_unknown_fund_rejected(client, session_factory):
    await setup_funding(session_factory)
    resp = await client.post("/api/v1/callback/fund", json=payload(fund_id="FD_UNKNOWN"))
    assert resp.status_code == 404
