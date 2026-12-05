"""回调洪峰压测（locust）：POST /api/v1/callback/fund 签收吞吐

前提：
- 压测库已迁移并 seed 资金流水（scripts/seed_fund_records.py --count 3000）
- app 以压测库启动：DB_URL=aftersale_loadtest, MQ_ENABLED=false（隔离签收路径）
- 每个虚拟用户独占一段 fund_id 切片，避免重复回调干扰（重复回调会命中幂等拒绝）

运行：
    locust -f scripts/locustfile_callback.py --headless -u 50 -r 10 -t 60s --host http://127.0.0.1:8000
"""
import itertools
import time

from locust import HttpUser, between, task
from locust.exception import StopUser

from app.modules.fund.signing import compute_sign

SECRET = "aftersale-demo-secret"
TOTAL_FUNDS = 3000
SLICE_PER_USER = 60

_counter = itertools.count()


class CallbackUser(HttpUser):
    wait_time = between(0.05, 0.2)

    def on_start(self):
        self.user_no = next(_counter)
        # 切片起点按 TOTAL 取模：50 用户 × 60 切片正好覆盖 3000 条，不回绕重叠
        self.base = (self.user_no * SLICE_PER_USER) % TOTAL_FUNDS
        self.cursor = 0

    @task
    def callback(self):
        if self.cursor >= SLICE_PER_USER:
            raise StopUser()  # 本用户切片耗尽：停止（避免重复回调 422 干扰吞吐统计）
        fund_id = f"FDLOAD{self.base + self.cursor:06d}"
        self.cursor += 1
        callback_id = f"CB{self.user_no:04d}{self.cursor:08d}"
        ts = int(time.time())
        payload = {
            "fund_id": fund_id,
            "callback_id": callback_id,
            "status": "SUCCESS",
            "paid_at": "2026-12-02T10:00:00+00:00",
            "timestamp": ts,
            "sign": compute_sign(fund_id, callback_id, "SUCCESS", ts, SECRET),
        }
        self.client.post("/api/v1/callback/fund", json=payload)
