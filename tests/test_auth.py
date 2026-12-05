"""鉴权测试：员工登录（bcrypt）+ dev 买家 token + RBAC"""
from app.domain.enums import OperatorRole
from tests.conftest import seed_staff


async def test_staff_login_success(client, session_factory):
    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    resp = await client.post("/api/v1/auth/login", json={"username": "cs_01", "password": "pass123"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["role"] == "CS"
    assert data["access_token"]


async def test_staff_login_wrong_password(client, session_factory):
    await seed_staff(session_factory, "cs_01", OperatorRole.CS)
    resp = await client.post(
        "/api/v1/auth/login", json={"username": "cs_01", "password": "wrong"}
    )
    assert resp.status_code == 401


async def test_dev_buyer_token(client):
    resp = await client.post("/api/v1/auth/dev/buyer-token", json={"buyer_id": "buyer_9"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["role"] == "BUYER"

    # 该 token 可直接访问买家接口
    r = await client.get(
        "/api/v1/buyer/tickets",
        headers={"Authorization": f"Bearer {data['access_token']}"},
    )
    assert r.status_code == 200


async def test_dev_staff_token_ignores_client_role(client):
    """dev 快捷登录也不接受客户端自选角色：角色只来自服务端白名单/账号表"""
    resp = await client.post(
        "/api/v1/auth/dev/staff-token", json={"username": "cs_dev", "role": "ADMIN"}
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["role"] == "CS"

    resp = await client.post(
        "/api/v1/auth/dev/staff-token", json={"username": "stranger", "role": "ADMIN"}
    )
    assert resp.status_code == 403
