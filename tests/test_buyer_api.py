"""买家 API 集成测试：创建幂等/防重复/越权防护/补充证据（docs/03 §7 契约验收）"""
from tests.conftest import buyer_headers


def create_payload(apply_no: str = "AP2026120100001", order_id: str = "ORD1"):
    return {
        "apply_no": apply_no,
        "order_id": order_id,
        "after_sale_type": "REFUND", "goods_received": True, "reason": "DAMAGED","refund_amount": "59.90",
        "description": "商品与描述不符",
        "evidence": [
            {"type": "TEXT", "content": "收到的商品有划痕"},
            {"type": "IMAGE", "content": "截图", "file_urls": [f"https://cdn.example.com/{order_id}.jpg"]},
        ],
    }


async def test_create_ticket_success(client):
    resp = await client.post("/api/v1/buyer/tickets", json=create_payload(), headers=buyer_headers())
    assert resp.status_code == 201
    body = resp.json()
    assert body["code"] == 0
    assert body["data"]["ticket_id"].startswith("AS")
    assert body["data"]["status"] == "INIT"
    assert body["data"]["duplicated"] is False


async def test_create_ticket_idempotent_by_apply_no(client):
    payload = create_payload()
    r1 = await client.post("/api/v1/buyer/tickets", json=payload, headers=buyer_headers())
    r2 = await client.post("/api/v1/buyer/tickets", json=payload, headers=buyer_headers())
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["data"]["ticket_id"] == r2.json()["data"]["ticket_id"]
    assert r2.json()["data"]["duplicated"] is True


async def test_create_duplicate_open_ticket_rejected(client):
    h = buyer_headers()
    await client.post(
        "/api/v1/buyer/tickets",
        json=create_payload(apply_no="AP_DUP_001", order_id="ORD_DUP"),
        headers=h,
    )
    resp = await client.post(
        "/api/v1/buyer/tickets",
        json=create_payload(apply_no="AP_DUP_002", order_id="ORD_DUP"),
        headers=h,
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "BUSINESS_RULE_VIOLATION"


async def test_create_frequency_limit(client):
    h = buyer_headers()
    for i in range(5):  # 阈值 = 5（Settings 默认 RISK_TICKET_FREQ_MAX=5）
        r = await client.post(
            "/api/v1/buyer/tickets",
            json=create_payload(apply_no=f"AP_FREQ_{i:04d}", order_id=f"ORD_F{i}"),
            headers=h,
        )
        assert r.status_code == 201, f"第{i}次创建应成功: {r.text}"
    resp = await client.post(
        "/api/v1/buyer/tickets",
        json=create_payload(apply_no="AP_FREQ_9999", order_id="ORD_F99"),
        headers=h,
    )
    assert resp.status_code == 429  # 令牌桶限流（Redis 挂时降级为 DB 422 兜底）
    assert "频繁" in resp.json()["message"]


async def test_list_and_detail(client):
    h = buyer_headers()
    await client.post("/api/v1/buyer/tickets", json=create_payload(), headers=h)
    resp = await client.get("/api/v1/buyer/tickets", headers=h)
    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert len(items) == 1
    tid = items[0]["ticket_id"]

    detail = await client.get(f"/api/v1/buyer/tickets/{tid}", headers=h)
    assert detail.status_code == 200
    assert detail.json()["data"]["order_id"] == "ORD1"
    assert detail.json()["data"]["apply_no"] == "AP2026120100001"


async def test_ownership_forbidden(client):
    h = buyer_headers("buyer_1")
    resp = await client.post("/api/v1/buyer/tickets", json=create_payload(), headers=h)
    tid = resp.json()["data"]["ticket_id"]

    # 其他买家访问 → 403 FORBIDDEN（越权防护，docs/03 §8.1）
    other = buyer_headers("buyer_evil")
    r = await client.get(f"/api/v1/buyer/tickets/{tid}", headers=other)
    assert r.status_code == 403
    assert r.json()["code"] == "FORBIDDEN"


async def test_evidence_add_append_only(client):
    h = buyer_headers()
    resp = await client.post("/api/v1/buyer/tickets", json=create_payload(), headers=h)
    tid = resp.json()["data"]["ticket_id"]

    add = await client.post(
        f"/api/v1/buyer/tickets/{tid}/evidences",
        json={"evidence": [{"type": "TEXT", "content": "补充材料1"}]},
        headers=h,
    )
    assert add.status_code == 200
    assert add.json()["data"]["added"] == 1

    rows = await client.get(f"/api/v1/buyer/tickets/{tid}/evidences", headers=h)
    assert rows.status_code == 200
    seqs = [r["seq_no"] for r in rows.json()["data"]]
    assert seqs == [1, 2, 3]  # 创建时 2 条 + 补充 1 条，seq 递增不覆盖


async def test_unauthorized_without_token(client):
    resp = await client.get("/api/v1/buyer/tickets")
    assert resp.status_code == 401


async def test_role_check_cs_cannot_call_buyer_api(client, session_factory):
    from app.domain.enums import OperatorRole
    from tests.conftest import seed_staff

    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    resp = await client.post("/api/v1/auth/login", json={"username": "cs_01", "password": "pass123"})
    token = resp.json()["data"]["access_token"]
    r = await client.get(
        "/api/v1/buyer/tickets", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 403  # CS 角色调用买家接口被 RBAC 拒绝
