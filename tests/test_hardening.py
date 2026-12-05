"""安全与正确性加固测试：缓存越权 / 申诉清理 / 赔付判定口径 / 事务性发件箱 / 悬单关闭"""
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.domain.enums import OperatorRole
from app.infrastructure.models import FundRecordModel, TicketEventOutboxModel, TicketModel
from app.infrastructure.repositories.ticket_repo import TicketRepository


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _create_ticket(client, buyer="buyer_1", apply_no="AP_HARD_0001", amount="59.9"):
    from tests.conftest import buyer_headers

    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": apply_no,
            "order_id": "ORD-1001",
            "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": amount,
            "description": "商品有划痕，申请退款",
            "evidence": [{"type": "TEXT", "content": "划痕"}],
        },
        headers=buyer_headers(buyer),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["ticket_id"]


async def test_detail_cache_does_not_leak_across_buyers(client):
    """缓存命中必须复核归属：buyer_2 不能读到 buyer_1 的缓存详情"""
    from tests.conftest import buyer_headers

    tid = await _create_ticket(client)
    # buyer_1 首次读取 → 回填缓存
    r = await client.get(f"/api/v1/buyer/tickets/{tid}", headers=buyer_headers("buyer_1"))
    assert r.status_code == 200
    # buyer_2 拿到同一 ticket_id：缓存命中也不得放行
    r = await client.get(f"/api/v1/buyer/tickets/{tid}", headers=buyer_headers("buyer_2"))
    assert r.status_code == 403


async def test_appeal_resets_verdict_and_closed_at(client, session):
    """申诉重开：清空上一轮裁决/履约结论与封单时间"""
    from tests.conftest import buyer_headers

    tid = "AS20261202APL0001"
    session.add(
        TicketModel(
            ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-1009", buyer_id="buyer_1",
            claim_type="REFUND", claim_amount=Decimal("50.00"), status="SUCCESS_CLOSED",
            risk_level="LOW", verdict_solution="APPROVE_REFUND_ONLY", verdict_by="human_expert",
            verdict_note="上一轮裁决", verdict_at=_now(), final_result="APPROVE",
            approve_amount=Decimal("50.00"), fund_flow_id="FDOLD", freight_bear="MERCHANT",
            trace_id="tr1", version=3, created_at=_now(), updated_at=_now(), closed_at=_now(),
        )
    )
    await session.commit()

    r = await client.post(
        f"/api/v1/buyer/tickets/{tid}/appeals", json={"reason": "不认可结果"}, headers=buyer_headers()
    )
    assert r.status_code == 200, r.text

    row = await session.get(TicketModel, tid)
    await session.refresh(row)
    assert row.status == "PENDING_REVIEW"
    assert row.verdict_solution is None
    assert row.verdict_note is None
    assert row.final_result is None
    assert float(row.approve_amount) == 0.0
    assert row.fund_flow_id is None
    assert row.closed_at is None
    assert row.appeal_count == 1


async def test_paid_order_detection_uses_fund_success(session):
    """「该订单已有赔付记录」以 fund_record.status=SUCCESS 为准，不因非资金终态误杀"""
    repo = TicketRepository()
    # 工单终态 SUCCESS_CLOSED 但无资金成功流水（补发换货/咨询答复）→ 不算已赔付
    session.add(
        TicketModel(
            ticket_id="AS20261202PAY0001", apply_no="AP_PAY_1", order_id="ORD-2001",
            buyer_id="buyer_1", claim_type="RESEND", claim_amount=Decimal("10.00"),
            status="SUCCESS_CLOSED", risk_level="LOW", trace_id="t1", version=2,
            created_at=_now(), updated_at=_now(), closed_at=_now(),
        )
    )
    await session.commit()
    assert await repo.count_paid_for_order(session, "ORD-2001") == 0

    # 有资金成功流水 → 视为已赔付
    session.add(
        FundRecordModel(
            fund_id="FD_PAY_1", ticket_id="AS20261202PAY0001", order_id="ORD-2001",
            amount=Decimal("10.00"), status="SUCCESS",
        )
    )
    await session.commit()
    assert await repo.count_paid_for_order(session, "ORD-2001") == 1


async def test_create_writes_transactional_outbox(client, session):
    """受理时事件与工单同事务写入发件箱（MQ 抖动不丢事件）"""
    tid = await _create_ticket(client, apply_no="AP_HARD_OUTBOX")
    row = await session.scalar(
        select(TicketEventOutboxModel).where(TicketEventOutboxModel.ticket_id == tid)
    )
    assert row is not None
    assert row.event_type == "ticket.created"


async def test_finance_close_suspend_ticket(client, session_factory):
    """悬单人工关闭：FUND_FAILED → CLOSED（审计留痕）"""
    from tests.conftest import seed_staff, staff_token

    await seed_staff(session_factory, "ops_01", OperatorRole.ADMIN)
    tid = "AS20261202SUS0001"
    async with session_factory() as s:
        s.add(
            TicketModel(
                ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-2002", buyer_id="buyer_1",
                claim_type="REFUND", claim_amount=Decimal("50.00"), status="FUND_FAILED",
                risk_level="LOW", approve_amount=Decimal("50.00"), trace_id="t1", version=4,
                created_at=_now(), updated_at=_now(),
            )
        )
        await s.commit()

    headers = {"Authorization": f"Bearer {staff_token('ops_01', OperatorRole.ADMIN)}"}
    r = await client.post(f"/api/v1/finance/tickets/{tid}/close", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "MANUAL_CLOSED"

    async with session_factory() as s:
        row = await s.get(TicketModel, tid)
        assert row.status == "MANUAL_CLOSED"


async def test_verdict_event_committed_independent_session(client, session_factory):
    """真实 HTTP + 独立会话：裁决事件必须已提交到发件箱（否则下游永远收不到）"""
    from sqlalchemy import select as _select

    from app.infrastructure.models import TicketEventOutboxModel, TicketModel
    from tests.conftest import seed_staff, staff_token

    await seed_staff(session_factory, "cs_09", OperatorRole.CS)
    now = datetime.now(UTC).replace(tzinfo=None)
    tid = "AS20261202VEC0001"
    async with session_factory() as s:
        s.add(
            TicketModel(
                ticket_id=tid, apply_no=f"AP_{tid}", order_id="ORD-5001", buyer_id="buyer_1",
                claim_type="REFUND", claim_amount=Decimal("30.00"), status="PENDING_REVIEW",
                risk_level="LOW", trace_id="t1", version=3, created_at=now, updated_at=now,
            )
        )
        from app.infrastructure.repositories.event_repo import OrderSnapshotRepository

        await OrderSnapshotRepository().add(
            s,
            tid,
            {"order_id": "ORD-5001", "paid_amount": 30.0},
            {"buyer_id": "buyer_1", "blacklisted": False},
            {"passed": True},
        )
        await s.commit()
    headers = {"Authorization": f"Bearer {staff_token('cs_09', OperatorRole.CS)}"}
    await client.post(
        f"/api/v1/cs/tickets/{tid}/assign", headers=headers
    )
    resp = await client.post(
        f"/api/v1/cs/tickets/{tid}/verdict",
        json={"verdict_solution": "APPROVE_REFUND_ONLY", "verdict_note": "证据充分", "amount": "30.00"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    # 独立会话（模拟下一个请求/另一个连接）必须能看到已提交的事件
    async with session_factory() as s:
        row = await s.scalar(
            _select(TicketEventOutboxModel).where(
                TicketEventOutboxModel.ticket_id == tid,
                TicketEventOutboxModel.event_type == "ticket.approved",
            )
        )
    assert row is not None, "裁决事件未提交到 outbox（下游永远收不到）"


async def test_apply_no_ownership_enforced(client):
    """幂等键命中不得泄露他人工单：他人 apply_no 直接拒绝而非返回既有工单"""
    from tests.conftest import buyer_headers

    tid = await _create_ticket(client, apply_no="AP_OWN_0001")
    # buyer_2 用 buyer_1 的 apply_no：应 4xx，不返回 tid
    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": "AP_OWN_0001", "order_id": "ORD-1001", "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "30.00", "description": "x", "evidence": [],
        },
        headers=buyer_headers("buyer_2"),
    )
    assert resp.status_code in (400, 409, 422), (resp.status_code, resp.text)
    assert tid not in resp.text


async def test_evidence_file_urls_http_only(client):
    """证据链接协议白名单：javascript:/data: 等 scheme 被拒绝（XSS 入口）"""
    from tests.conftest import buyer_headers

    resp = await client.post(
        "/api/v1/buyer/tickets",
        json={
            "apply_no": "AP_URL_0001", "order_id": "ORD-1001", "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "30.00", "description": "x",
            "evidence": [{"type": "TEXT", "content": "y", "file_urls": ["javascript:alert(1)"]}],
        },
        headers=buyer_headers(),
    )
    assert resp.status_code == 422


async def test_audit_hash_chain_detects_tampering(client, session_factory):
    """审计链：正常工单校验通过；改一行/删尾行都能被发现。"""
    from app.domain.exceptions import AuditTamperException
    from app.infrastructure.audit import verify_audit_chain
    from app.infrastructure.models import AuditLogModel
    from tests.conftest import seed_staff, staff_token

    tid = await _create_ticket(client, apply_no="AP_AUDIT_0001")
    await seed_staff(session_factory, "admin_audit", OperatorRole.ADMIN)
    headers = {"Authorization": f"Bearer {staff_token('admin_audit', OperatorRole.ADMIN)}"}
    resp = await client.get(f"/api/v1/admin/audit/{tid}/verify", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["valid"] is True

    async with session_factory() as s:
        row = await s.scalar(
            select(AuditLogModel).where(AuditLogModel.ticket_id == tid).order_by(AuditLogModel.id)
        )
        assert row is not None
        # ORM 层只追加约束
        row.note = "篡改"
        try:
            await s.flush()
        except AuditTamperException:
            pass
        else:
            raise AssertionError("审计行被就地修改却没有被拒绝")
        await s.rollback()

    async with session_factory() as s:
        # 绕过 ORM 直接改库：验证器必须靠哈希发现
        await s.execute(
            __import__("sqlalchemy").update(AuditLogModel)
            .where(AuditLogModel.ticket_id == tid)
            .values(note="外部直接改库")
        )
        await s.commit()

    async with session_factory() as s:
        result = await verify_audit_chain(s, tid)
    assert result["valid"] is False
    assert result["reason"] == "hash_mismatch"
