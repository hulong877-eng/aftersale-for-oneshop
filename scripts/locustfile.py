"""Locust 压测脚本：工单创建（写链路）/ 我的工单列表（读链路）/ 工单详情

运行（先起 API，且压测库为独立 SQLite、频率阈值调高、MQ 关闭避免队列堆积）：
    $env:DB_URL='sqlite+aiosqlite:///./loadtest.db'
    $env:MQ_ENABLED='false'; $env:LLM_MOCK='true'
    $env:RISK_TICKET_FREQ_MAX='100000'
    uvicorn app.main:app --port 8000
    locust -f scripts/locustfile.py --headless -u 50 -r 10 -t 60s --host http://127.0.0.1:8000
"""
import random
import uuid

from locust import HttpUser, between, task


class BuyerUser(HttpUser):
    wait_time = between(0.1, 0.5)

    def on_start(self):
        # 每个虚拟用户一个独立买家身份（规避单买家频率管控）
        self.buyer_id = f"lt_{self.weight}_{uuid.uuid4().hex[:8]}"
        resp = self.client.post(
            "/api/v1/auth/dev/buyer-token", json={"buyer_id": self.buyer_id}
        )
        self.token = resp.json()["data"]["access_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}
        self.ticket_ids: list[str] = []

    @task(6)
    def create_ticket(self):
        """写链路：创建工单（幂等号/防重/频率校验 + 落库 + 事件发布）

        注意：order_id 每请求唯一 —— 同订单防重是业务规则，固定订单会被正确拒绝。
        """
        resp = self.client.post(
            "/api/v1/buyer/tickets",
            json={
                "apply_no": f"AP_LT_{uuid.uuid4().hex[:20]}",
                "order_id": f"ORD-LT-{uuid.uuid4().hex[:10]}",
                "claim_type": "REFUND",
                "claim_amount": round(random.uniform(1, 80), 2),
                "description": "压测：商品有划痕",
                "evidence": [{"type": "TEXT", "content": "压测证据"}],
            },
            headers=self.headers,
        )
        if resp.status_code == 201 and len(self.ticket_ids) < 20:
            self.ticket_ids.append(resp.json()["data"]["ticket_id"])

    @task(3)
    def list_tickets(self):
        """读链路：游标分页列表"""
        self.client.get("/api/v1/buyer/tickets?limit=20", headers=self.headers)

    @task(1)
    def ticket_detail(self):
        """读链路：单工单详情（归属校验）—— 只查自己真实创建过的工单"""
        if self.ticket_ids:
            tid = random.choice(self.ticket_ids)
            self.client.get(f"/api/v1/buyer/tickets/{tid}", headers=self.headers)
