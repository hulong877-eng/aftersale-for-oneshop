"""负向边界测试：专门用“能想到的坏输入”攻击接口（以抓错为目标）。

原则：
- 不验证“正常路径能走”（那些交给正例测试），只验证“坏输入被挡住、好输入不被误伤”；
- 每个用例对应一条真实防线（schema / 领域不变量 / 权限 / 幂等 / 防重）。
  防线一旦被删、被放宽，对应用例立即红。

若这些用例变红，先怀疑防线，再怀疑用例本身——这就是本文件存在的意义。
"""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import OperatorRole
from app.infrastructure.models import TicketModel
from tests.conftest import buyer_headers, staff_token


def _payload(**over: object) -> dict:
    base = {
        "apply_no": "AP_NEG_0001",
        "order_id": "ORD-1001",
        "after_sale_type": "REFUND",
        "goods_received": True,
        "reason": "DAMAGED",
        "refund_amount": "30.00",
        "description": "商品有划痕",
        "evidence": [{"type": "TEXT", "content": "划痕"}],
    }
    base.update(over)
    return base


async def _create(client, headers=None, **over):
    return await client.post(
        "/api/v1/buyer/tickets",
        json=_payload(**over),
        headers=headers if headers is not None else buyer_headers(),
    )


# ---------------------------------------------------------------- 金额边界

@pytest.mark.parametrize(
    "amount",
    ["0", "0.00", "-1", "-0.01", "0.001", "999999999.99", "abc", "", "NaN", "Infinity"],
)
async def test_refund_amount_out_of_bounds_rejected(client, amount):
    """金额防线：非正数、超精度、超大、非数字都必须 422"""
    r = await _create(client, refund_amount=amount)
    assert r.status_code == 422, r.text


async def test_refund_amount_max_legal_value_accepted(client):
    """边界正例：max_digits=10 的最大合法值不被误伤（10 位数字）"""
    r = await _create(client, apply_no="AP_NEG_MAXOK", refund_amount="99999999.99")
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------- 枚举与必填

@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"after_sale_type": "GIFT"}, "售后类型不在枚举"),
        ({"reason": "EATEN_BY_DOG"}, "原因不在枚举"),
        ({"evidence": [{"type": "VIDEO", "content": "x"}]}, "证据类型不在枚举"),
        ({"goods_received": False, "after_sale_type": "RETURN_REFUND"}, "未收到不能退货（领域不变量）"),
        ({"apply_no": "SHORT"}, "幂等号短于 8 位"),
        ({"order_id": ""}, "订单号为空"),
        ({"description": "x" * 2001}, "描述超长"),
        ({"evidence": [{"type": "TEXT", "content": "x"} for _ in range(21)]}, "证据超过 20 条上限"),
        ({"user_contact": "1" * 33}, "联系方式超长"),
    ],
)
async def test_invalid_payload_rejected(client, over, why):
    r = await _create(client, **over)
    assert r.status_code == 422, f"{why}: {r.text}"


@pytest.mark.parametrize("drop", ["apply_no", "order_id", "after_sale_type", "reason", "refund_amount", "description"])
async def test_missing_required_field_rejected(client, drop):
    payload = _payload()
    payload.pop(drop)
    r = await client.post("/api/v1/buyer/tickets", json=payload, headers=buyer_headers())
    assert r.status_code == 422, r.text


# ---------------------------------------------------------------- 权限

async def test_buyer_cannot_access_cs_queue(client):
    r = await client.get("/api/v1/cs/todos", headers=buyer_headers())
    assert r.status_code == 403, r.text


async def test_staff_cannot_create_ticket_as_buyer(client):
    r = await _create(client, headers={"Authorization": f"Bearer {staff_token('cs1', OperatorRole.CS)}"})
    assert r.status_code in (401, 403), r.text


async def test_no_token_rejected(client):
    r = await _create(client, headers={})
    assert r.status_code in (401, 403), r.text


async def test_buyer_cannot_read_others_ticket(client):
    r1 = await _create(client, buyer_headers("buyer_1"), apply_no="AP_NEG_OWN1")
    assert r1.status_code == 201, r1.text
    tid = r1.json()["data"]["ticket_id"]
    r2 = await client.get(f"/api/v1/buyer/tickets/{tid}", headers=buyer_headers("buyer_evil"))
    assert r2.status_code == 403, r2.text


async def test_buyer_cannot_add_evidence_to_others_ticket(client):
    r1 = await _create(client, buyer_headers("buyer_1"), apply_no="AP_NEG_OWN2")
    tid = r1.json()["data"]["ticket_id"]
    r2 = await client.post(
        f"/api/v1/buyer/tickets/{tid}/evidences",
        json={"evidence": [{"type": "TEXT", "content": "偷改"}]},
        headers=buyer_headers("buyer_evil"),
    )
    assert r2.status_code == 403, r2.text


# ---------------------------------------------------------------- 幂等 / 防重

async def test_same_apply_no_same_buyer_is_idempotent(client):
    r1 = await _create(client, apply_no="AP_NEG_IDEM1")
    r2 = await _create(client, apply_no="AP_NEG_IDEM1")
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["data"]["ticket_id"] == r2.json()["data"]["ticket_id"]
    assert r2.json()["data"]["duplicated"] is True


async def test_same_apply_no_other_buyer_rejected(client):
    """幂等号归属校验：不能用别人的幂等号窥探/冒领工单"""
    await _create(client, buyer_headers("buyer_1"), apply_no="AP_NEG_IDEM2")
    r = await _create(
        client, buyer_headers("buyer_2"), apply_no="AP_NEG_IDEM2", order_id="ORD-1002"
    )
    assert r.status_code == 422, r.text


async def test_same_order_second_open_ticket_rejected(client):
    """防重：同一订单存在未关闭工单时拒绝再建"""
    r1 = await _create(client, apply_no="AP_NEG_DUP1", order_id="ORD-1001")
    assert r1.status_code == 201, r1.text
    r2 = await _create(client, apply_no="AP_NEG_DUP2", order_id="ORD-1001")
    assert r2.status_code == 422, r2.text


# ---------------------------------------------------------------- 申诉边界

async def test_appeal_on_open_ticket_rejected(client):
    r1 = await _create(client, apply_no="AP_NEG_APL1")
    tid = r1.json()["data"]["ticket_id"]
    r2 = await client.post(
        f"/api/v1/buyer/tickets/{tid}/appeals",
        json={"reason": "还没结束就想申诉"},
        headers=buyer_headers(),
    )
    assert r2.status_code == 422, r2.text


async def test_appeal_on_manual_closed_ticket_rejected(client, session_factory):
    """人工关闭的悬单不可申诉重开"""
    now = datetime.now(UTC).replace(tzinfo=None)
    async with session_factory() as s:
        s.add(
            TicketModel(
                ticket_id="AS20261204NEGM01",
                apply_no="AP_NEG_MCL1",
                order_id="ORD-1001",
                buyer_id="buyer_1",
                claim_type="REFUND",
                claim_amount=Decimal("30.00"),
                status="MANUAL_CLOSED",
                risk_level="LOW",
                trace_id="t1",
                version=2,
                created_at=now,
                updated_at=now,
            )
        )
        await s.commit()
    r = await client.post(
        "/api/v1/buyer/tickets/AS20261204NEGM01/appeals",
        json={"reason": "人工关闭也想申诉"},
        headers=buyer_headers(),
    )
    assert r.status_code == 422, r.text


# ---------------------------------------------------------------- 证据边界

async def test_evidence_file_reuse_across_tickets_rejected(client):
    """同一图片 URL 跨工单复用必须被拒（防止一张图到处赔）"""
    r1 = await _create(
        client,
        apply_no="AP_NEG_EVD1",
        order_id="ORD-1001",
        evidence=[{"type": "IMAGE", "content": "破损", "file_urls": ["https://cdn.example.com/a.jpg"]}],
    )
    assert r1.status_code == 201, r1.text
    r2 = await _create(
        client,
        apply_no="AP_NEG_EVD2",
        order_id="ORD-2002",
        evidence=[{"type": "IMAGE", "content": "再赔一次", "file_urls": ["https://cdn.example.com/a.jpg"]}],
    )
    assert r2.status_code == 422, r2.text


# ---------------------------------------------------------------- 回调边界

async def test_callback_missing_fields_rejected(client):
    r = await client.post("/api/v1/callback/fund", json={"fund_id": "FD_X"})
    assert r.status_code == 422, r.text


async def test_callback_invalid_status_value_rejected(client):
    from tests.test_callback_api import payload as cb_payload

    r = await client.post("/api/v1/callback/fund", json=cb_payload(status="SOMETIMES"))
    assert r.status_code == 422, r.text
