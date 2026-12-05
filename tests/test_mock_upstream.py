"""Mock 上游服务测试：数据接口 + 故障注入控制"""
from httpx import ASGITransport, AsyncClient

from mock_upstream.main import app


async def test_order_and_user_query():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://m") as c:
        r = await c.get("/orders/ORD-1001")
        assert r.status_code == 200
        assert r.json()["buyer_id"] == "buyer_1"

        r404 = await c.get("/orders/ORD-XXXX")
        assert r404.status_code == 404

        u = await c.get("/users/buyer_3")
        assert u.json()["blacklisted"] is True


async def test_register_order():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://m") as c:
        r = await c.post(
            "/orders",
            json={
                "order_id": "ORD-NEW-1",
                "buyer_id": "buyer_9",
                "status": "PAID",
                "paid_amount": 12.5,
                "created_at": "2026-11-29T00:00:00+00:00",
            },
        )
        assert r.status_code == 200
        got = await c.get("/orders/ORD-NEW-1")
        assert got.json()["paid_amount"] == 12.5


async def test_payout_and_callback_signing():
    """出款 → 异步回调 → 回调体携带 HMAC 验签"""
    received = {}

    # 直接调用内部回调函数验证签名结构
    import httpx

    import mock_upstream.main as m

    class FakeClient:
        async def post(self, url, json=None):
            received["body"] = json
            return httpx.Response(200)

        async def aclose(self):
            pass

    m._client = FakeClient()
    m.store.control.callback_delay_seconds = 0.01
    await m._fire_callback(
        m.PayoutIn(fund_id="FD-1", order_id="ORD-1001", amount=10.0, notify_url="http://x/cb"),
        fail=False,
    )
    body = received["body"]
    assert body["fund_id"] == "FD-1"
    assert body["status"] == "SUCCESS"
    assert len(body["sign"]) == 64  # HMAC-SHA256 hex

    # 验签可复现：用同密钥重算
    import hashlib
    import hmac

    raw = f"{body['fund_id']}|{body['callback_id']}|{body['status']}|{body['timestamp']}".encode()
    expect = hmac.new(b"aftersale-demo-secret", raw, hashlib.sha256).hexdigest()
    assert body["sign"] == expect
