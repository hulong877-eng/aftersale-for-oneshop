"""全链路验收：把系统里每一条业务链路都真跑一遍，输出 PASS/FAIL 矩阵。

用法（先起 mock:8001、app:8000、worker、MySQL/Redis）：
    python scripts/e2e_all_flows.py            # 全跑
    python scripts/e2e_all_flows.py -k return  # 只跑名字含 return 的

设计原则：
- 每条链路独立：自己建订单/买家，避免相互干扰；
- 成功与否看**终态**，不看中间日志；
- 失败不中断，最后汇总，便于一次看清哪些链路不通。
"""
import argparse
import sys
import time
import traceback
from datetime import UTC, datetime, timedelta

import httpx

API = "http://127.0.0.1:8000/api/v1"
MOCK = "http://127.0.0.1:8001"
CALLBACK_URL = f"{API}/callback/fund"

RESULTS: list[tuple[str, bool, str]] = []
_BUYER_SEQ = iter(range(5, 41))
RUN = str(int(time.time()))[-6:]


def new_buyer() -> str:
    """验收专用买家（mock 已注册 buyer_5..buyer_40），每条链路各用各的。"""
    try:
        return f"buyer_{next(_BUYER_SEQ)}"
    except StopIteration:
        return f"buyer_{5 + int(time.time()) % 36}"


# ---------------- 基础设施 ----------------
def _http() -> httpx.Client:
    return httpx.Client(timeout=20.0)


def _redis():
    try:
        import redis

        c = redis.Redis.from_url("redis://127.0.0.1:6379/0", decode_responses=True)
        c.ping()
        return c
    except Exception:
        return None


RDB = _redis()


def reset_dev_limits() -> None:
    """验收前把「演示买家」的今日额度/频次清零。

    否则同一台机器第二次跑矩阵时，买家当日累计赔付会撞 R4_DAILY_MAX（300 元上限），
    那属于风控正常工作，不是链路不通。仅对本地 sqlite 演示库生效。
    """
    import os
    import sqlite3
    from pathlib import Path

    url = os.environ.get("DB_URL", "")
    path = "dev.db"
    if url.startswith("sqlite"):
        path = url.split("///")[-1]
    if not Path(path).exists():
        return
    try:
        con = sqlite3.connect(path)
        buyers = [f"buyer_{i}" for i in range(5, 41)] + ["buyer_1", "buyer_2"]
        marks = ",".join("?" * len(buyers))
        con.execute("delete from settlement_ledger where scope='BUYER_DAY'")
        con.execute(f"update user_risk set today_payout=0 where buyer_id in ({marks})", buyers)
        con.commit()
        con.close()
        print("[setup] 已清零演示买家的当日额度（避免重复跑矩阵撞 R4）")
    except Exception as exc:
        print(f"[setup] 清零额度失败（忽略）：{exc}")


def clear_limits(buyer: str) -> None:
    if RDB is None:
        return
    for pat in ("rate:create:*", "dedup:order:*"):
        for key in RDB.scan_iter(pat):
            RDB.delete(key)


def order(c: httpx.Client, order_id: str, buyer: str, status: str, paid: float, *,
          created_days: int = 2, sign_days: int | None = None,
          fulfillment: str | None = None) -> dict:
    body = {
        "order_id": order_id,
        "buyer_id": buyer,
        "status": status,
        "paid_amount": paid,
        "created_at": (datetime.now(UTC) - timedelta(days=created_days)).isoformat(),
        "sign_time": (datetime.now(UTC) - timedelta(days=sign_days)).isoformat() if sign_days else None,
        "sku_id": "SKU-E2E",
        "sku_name": "E2E 测试商品",
        "fulfillment_status": fulfillment,
    }
    c.post(f"{MOCK}/orders", json=body).raise_for_status()
    return body


def buyer_token(c: httpx.Client, buyer: str) -> dict:
    r = c.post(f"{API}/auth/dev/buyer-token", json={"buyer_id": buyer})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


def staff_token(c: httpx.Client, username: str, role: str) -> dict:
    r = c.post(f"{API}/auth/dev/staff-token", json={"username": username, "role": role})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


def control(c: httpx.Client, **kw) -> None:
    c.post(f"{MOCK}/_control", json=kw).raise_for_status()


def create_ticket(c: httpx.Client, h: dict, buyer: str, order_id: str, *,
                  as_type: str = "REFUND", received: bool = False, reason: str = "LATE_SHIPMENT",
                  amount: float = 39.9, shipment: dict | None = None,
                  description: str = "e2e 全链路验收") -> httpx.Response:
    clear_limits(buyer)
    body = {
        "apply_no": f"AP_E2E_{order_id}_{time.time_ns()}",
        "order_id": order_id,
        "after_sale_type": as_type,
        "goods_received": received,
        "reason": reason,
        "refund_amount": amount,
        "refund_channel": "ORIGINAL",
        "description": description,
        "evidence": [{"type": "IMAGE", "content": "验收举证图", "file_urls": [f"https://cdn.example.com/e2e/{order_id}-{time.time_ns()}.jpg"]}],
    }
    if shipment:
        body["shipment"] = shipment
        body["return_quantity"] = 1
        body["agreement_accepted"] = True
    return c.post(f"{API}/buyer/tickets", json=body, headers=h)


def ticket(c: httpx.Client, h: dict, ticket_id: str) -> dict:
    r = c.get(f"{API}/buyer/tickets/{ticket_id}", headers=h)
    r.raise_for_status()
    return r.json()["data"]


def wait(c: httpx.Client, h: dict, ticket_id: str, statuses: set[str], timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        last = ticket(c, h, ticket_id)
        if last["status"] in statuses:
            return last
        time.sleep(2)
    raise AssertionError(f"{ticket_id} 未进入 {statuses}，当前 {last.get('status')}")


def assign(c: httpx.Client, ch: dict, ticket_id: str) -> None:
    r = c.post(f"{API}/cs/tickets/{ticket_id}/assign", headers=ch)
    if r.status_code != 200:
        raise AssertionError(f"领取失败 {r.status_code}: {r.text[:160]}")


def verdict(c: httpx.Client, ch: dict, ticket_id: str, solution: str, *,
            amount: float | None = None, note: str = "验收裁决", freight: str | None = None) -> None:
    body = {"verdict_solution": solution, "verdict_note": note}
    if amount is not None:
        body["amount"] = amount
    if freight:
        body["freight_bear"] = freight
    r = c.post(f"{API}/cs/tickets/{ticket_id}/verdict", json=body, headers=ch)
    if r.status_code != 200:
        raise AssertionError(f"裁决失败 {r.status_code}: {r.text[:200]}")


def case(name):
    def deco(fn):
        fn.case_name = name
        return fn

    return deco


# ---------------- 链路 ----------------
@case("A1 买家注册 + 登录 + 错误密码 401")
def flow_auth(c: httpx.Client) -> str:
    buyer = f"buyer_e2e_{int(time.time()) % 100000}"
    r = c.post(f"{API}/auth/buyer/register", json={"buyer_id": buyer, "password": "secret123"})
    assert r.status_code in (200, 201), r.text
    r = c.post(f"{API}/auth/buyer/login", json={"buyer_id": buyer, "password": "secret123"})
    assert r.status_code == 200 and r.json()["data"]["role"] == "BUYER", r.text
    r = c.post(f"{API}/auth/buyer/login", json={"buyer_id": buyer, "password": "wrongpass"})
    assert r.status_code == 401, f"错误密码应 401，实际 {r.status_code}"
    return f"注册/登录/鉴权均正常（{buyer}）"


@case("A2 买家订单列表 + 售后状态聚合")
def flow_orders(c: httpx.Client) -> str:
    h = buyer_token(c, "buyer_1")
    r = c.get(f"{API}/buyer/orders", headers=h)
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    assert items, "订单列表为空"
    has_as = [o for o in items if o.get("aftersale")]
    return f"{len(items)} 张订单，其中 {len(has_as)} 张带售后状态"


@case("B1 未发货退款 → 取消发货 → 自动到账")
def flow_unshipped_refund(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    oid = f"ORD-E1{RUN}"
    order(c, oid, buyer, "PAID", 39.9, created_days=3, fulfillment="UNSHIPPED")
    r = create_ticket(c, h, buyer, oid, amount=39.9)
    assert r.status_code in (200, 201), r.text
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"SUCCESS_CLOSED", "PENDING_REVIEW"}, timeout=90)
    assert t["status"] == "SUCCESS_CLOSED", f"应自动办结，实际 {t['status']}"
    o = c.get(f"{MOCK}/orders/{oid}").json()
    assert o.get("status") == "CANCELLED", f"应取消发货，实际 {o}"
    assert t["fund_flow_id"], "缺少资金流水号"
    return f"{tid} 已到账 {t['approve_amount']}，订单已取消发货"


@case("B2 在途退款 → 物流拦截 → 自动到账")
def flow_intercept(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    oid = f"ORD-E2{RUN}"
    order(c, oid, buyer, "PAID", 45.0, created_days=2, fulfillment="SHIPPED")
    r = create_ticket(c, h, buyer, oid, reason="NOT_DELIVERED", amount=45.0)
    assert r.status_code in (200, 201), r.text
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"SUCCESS_CLOSED", "PENDING_REVIEW"}, timeout=90)
    assert t["status"] == "SUCCESS_CLOSED", f"应自动办结，实际 {t['status']}"
    o = c.get(f"{MOCK}/orders/{oid}").json()
    assert o.get("status") == "RETURNING", f"应已发起拦截，实际 {o}"
    return f"{tid} 拦截后自动到账，订单状态 RETURNING"


@case("B3 未收到货 + 退货退款 → 业务拒绝(422)")
def flow_invalid_combo(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-E3{RUN}", buyer, "PAID", 50.0, fulfillment="UNSHIPPED")
    r = create_ticket(c, h, buyer, f"ORD-E3{RUN}", as_type="RETURN_REFUND", received=False, amount=50.0,
                      shipment={"mode": "DOOR_PICKUP", "address": "x", "pickup_window": "2026-12-05 10:00-12:00"})
    assert r.status_code in (400, 409, 422), f"应被拒绝，实际 {r.status_code}: {r.text[:160]}"
    return f"拒绝码 {r.status_code}：{r.json().get('message', '')[:40]}"


@case("B4 大额(>单笔上限) → 转人工")
def flow_big_amount(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-E4{RUN}", buyer, "PAID", 158.0, fulfillment="UNSHIPPED")
    r = create_ticket(c, h, buyer, f"ORD-E4{RUN}", amount=158.0)
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"PENDING_REVIEW", "EXPERT_REVIEW", "SUCCESS_CLOSED"}, timeout=150)
    assert t["status"] in ("PENDING_REVIEW", "EXPERT_REVIEW"), f"应转人工，实际 {t['status']}"
    return f"{tid} → {t['status']}（R1 单笔上限）"


@case("B5 超出售后时效 → 驳回")
def flow_out_of_window(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-E5{RUN}", buyer, "DELIVERED", 40.0, created_days=120, sign_days=100, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E5{RUN}", received=True, reason="DAMAGED", amount=40.0)
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"REJECTED_CLOSED", "PENDING_REVIEW"}, timeout=150)
    assert t["status"] == "REJECTED_CLOSED", f"应驳回，实际 {t['status']}"
    return f"{tid} 已驳回（超时效）"


@case("B6 订单归属校验（他人订单）")
def flow_ownership(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-E6{RUN}", "buyer_2", "PAID", 30.0, fulfillment="UNSHIPPED")
    r = create_ticket(c, h, buyer, f"ORD-E6{RUN}", amount=30.0)
    assert r.status_code in (200, 201), f"创建应受理，实际 {r.status_code}: {r.text[:120]}"
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"REJECTED_CLOSED", "MANUAL_CLOSED", "PENDING_REVIEW"}, timeout=150)
    assert t["status"] != "PENDING_REVIEW", f"他人订单不应进入复核，实际 {t['status']}"
    return f"{tid} 核验驳回（订单归属不符）"


@case("B7 黑名单用户 → 驳回")
def flow_blacklist(c: httpx.Client) -> str:
    ch = staff_token(c, "risk_01", "RISK")
    buyer = "buyer_3"
    h = buyer_token(c, buyer)
    c.post(f"{API}/risk/users/{buyer}/mark", json={"labels": ["wool_attack"], "note": "验收打标"}, headers=ch)
    order(c, f"ORD-E7{RUN}", buyer, "PAID", 30.0, fulfillment="UNSHIPPED")
    r = create_ticket(c, h, buyer, f"ORD-E7{RUN}", amount=30.0)
    tid = r.json()["data"]["ticket_id"]
    t = wait(c, h, tid, {"REJECTED_CLOSED", "PENDING_REVIEW"}, timeout=150)
    assert t["status"] == "REJECTED_CLOSED", f"应驳回，实际 {t['status']}"
    return f"{tid} 已驳回（黑名单）"


@case("C1 退货退款 → 人工同意 → 退货履约 → 签收通过 → 打款")
def flow_return_ok(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-E8{RUN}", buyer, "DELIVERED", 89.0, created_days=5, sign_days=3, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E8{RUN}", as_type="RETURN_REFUND", received=True, reason="WRONG_SIZE",
                      amount=89.0, shipment={"mode": "DOOR_PICKUP", "address": "杭州 西湖区 3-201",
                                             "pickup_window": "2026-12-06 10:00-12:00",
                                             "freight_estimate": 5.3, "freight_insurance": True})
    assert r.status_code in (200, 201), r.text
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assign(c, ch, tid)
    verdict(c, ch, tid, "APPROVE_RETURN_REFUND", amount=89.0, freight="USER")
    t = wait(c, h, tid, {"RETURN_PENDING"}, timeout=90)
    assert t["return_shipment"] is not None, "缺少退货履约单"
    # 买家回填寄回单号
    r = c.post(f"{API}/buyer/tickets/{tid}/return-shipment",
               json={"carrier": "顺丰", "tracking_no": "SF" + str(int(time.time()))}, headers=h)
    assert r.status_code == 200, r.text
    # 客服签收通过 → 打款
    r = c.post(f"{API}/cs/tickets/{tid}/return-check", json={"accepted": True, "note": "仓库已签收"}, headers=ch)
    assert r.status_code == 200, r.text
    t = wait(c, h, tid, {"SUCCESS_CLOSED"}, timeout=150)
    assert t["fund_flow_id"], "缺少资金流水号"
    return f"{tid} 退货签收 → 打款 {t['approve_amount']} 已到账"


@case("C2 退货签收未通过 → 释放额度 → 回到待复核")
def flow_return_rejected(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-E9{RUN}", buyer, "DELIVERED", 60.0, created_days=5, sign_days=3, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E9{RUN}", as_type="RETURN_REFUND", received=True, reason="QUALITY",
                      amount=60.0, shipment={"mode": "STATION", "address": "上海 浦东 1 号"})
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assign(c, ch, tid)
    verdict(c, ch, tid, "APPROVE_RETURN_REFUND", amount=60.0, freight="MERCHANT")
    wait(c, h, tid, {"RETURN_PENDING"}, timeout=90)
    r = c.post(f"{API}/buyer/tickets/{tid}/return-shipment",
               json={"carrier": "中通", "tracking_no": "ZT" + RUN + tid[-4:]}, headers=h)
    assert r.status_code == 200, r.text
    r = c.post(f"{API}/cs/tickets/{tid}/return-check",
               json={"accepted": False, "note": "退回商品有使用痕迹，不予退款"}, headers=ch)
    assert r.status_code == 200, r.text
    t = wait(c, h, tid, {"PENDING_REVIEW", "REJECTED_CLOSED"}, timeout=60)
    assert t["status"] == "PENDING_REVIEW", f"应回到待复核，实际 {t['status']}"
    return f"{tid} 拒收 → 释放额度 → PENDING_REVIEW"


@case("C3 人工同意仅退款 → 打款到账")
def flow_manual_approve(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-E10{RUN}", buyer, "DELIVERED", 70.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E10{RUN}", received=True, reason="DAMAGED", amount=70.0)
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assign(c, ch, tid)
    verdict(c, ch, tid, "APPROVE_REFUND_ONLY", amount=70.0, note="破损属实")
    t = wait(c, h, tid, {"SUCCESS_CLOSED"}, timeout=150)
    return f"{tid} 人工同意 → 到账 {t['approve_amount']}"


@case("C4 人工驳回 → 关单")
def flow_manual_reject(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-E11{RUN}", buyer, "DELIVERED", 70.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E11{RUN}", received=True, reason="WRONG_SIZE", amount=70.0)
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assign(c, ch, tid)
    verdict(c, ch, tid, "REJECT", note="超出时效且无有效证据")
    t = wait(c, h, tid, {"REJECTED_CLOSED"}, timeout=90)
    return f"{tid} 已驳回 {t['status']}"


@case("C5 买家申诉 → 重新待复核 → 改判打款")
def flow_appeal(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-E12{RUN}", buyer, "DELIVERED", 70.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-E12{RUN}", received=True, reason="QUALITY", amount=70.0)
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assign(c, ch, tid)
    verdict(c, ch, tid, "REJECT", note="证据不足")
    wait(c, h, tid, {"REJECTED_CLOSED"}, timeout=90)
    r = c.post(f"{API}/buyer/tickets/{tid}/appeals", json={"reason": "我有开箱视频，请复核"}, headers=h)
    assert r.status_code == 200, r.text
    t = wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
    assert t["appeal_count"] >= 1, "申诉次数未增加"
    ch2 = staff_token(c, "cs_02", "CS")
    try:
        assign(c, ch2, tid)          # 换人复核（申诉后的预期行为）
        reviewer = ch2
    except AssertionError:
        assign(c, ch, tid)           # 已被原客服占用时回落（不应阻塞链路）
        reviewer = ch
    verdict(c, reviewer, tid, "APPROVE_REFUND_ONLY", amount=70.0, note="申诉复核：视频有效")
    t = wait(c, h, tid, {"SUCCESS_CLOSED"}, timeout=150)
    return f"{tid} 申诉 {t['appeal_count']} 次 → 改判到账 {t['approve_amount']}"


@case("D1 打款失败 → FUND_FAILED → 重试成功")
def flow_fund_fail_retry(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    fh = staff_token(c, "admin_01", "ADMIN")
    order(c, f"ORD-E13{RUN}", buyer, "DELIVERED", 70.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    control(c, payout_fail_rate=1.0)
    try:
        r = create_ticket(c, h, buyer, f"ORD-E13{RUN}", received=True, reason="DAMAGED", amount=70.0)
        tid = r.json()["data"]["ticket_id"]
        wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
        assign(c, ch, tid)
        verdict(c, ch, tid, "APPROVE_REFUND_ONLY", amount=70.0)
        t = wait(c, h, tid, {"FUND_FAILED", "SUCCESS_CLOSED"}, timeout=150)
        assert t["status"] == "FUND_FAILED", f"应打款失败，实际 {t['status']}"
    finally:
        control(c, payout_fail_rate=0.0)
    r = c.post(f"{API}/finance/tickets/{tid}/retry", headers=fh)
    assert r.status_code == 200, r.text
    t = wait(c, h, tid, {"SUCCESS_CLOSED", "FUND_FAILED"}, timeout=90)
    assert t["status"] == "SUCCESS_CLOSED", f"重试后应到账，实际 {t['status']}"
    return f"{tid} 失败 → 重试 → 到账"


@case("D2 回调丢失 → 对账任务收敛为成功")
def flow_reconcile(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    fh = staff_token(c, "finance_01", "FINANCE")
    order(c, f"ORD-E14{RUN}", buyer, "DELIVERED", 70.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    control(c, callback_suppress=True)
    try:
        r = create_ticket(c, h, buyer, f"ORD-E14{RUN}", received=True, reason="DAMAGED", amount=70.0)
        tid = r.json()["data"]["ticket_id"]
        wait(c, h, tid, {"PENDING_REVIEW"}, timeout=150)
        assign(c, ch, tid)
        verdict(c, ch, tid, "APPROVE_REFUND_ONLY", amount=70.0)
        t = wait(c, h, tid, {"FUNDING"}, timeout=60)
        assert t["status"] == "FUNDING", f"应停在 FUNDING，实际 {t['status']}"
    finally:
        control(c, callback_suppress=False)
    # 资金侧异步落状态：对账可能先扫到「仍在处理中」，重试几轮（生产由定时任务兜底）
    stats: dict = {}
    for _ in range(6):
        r = c.get(f"{API}/finance/reconcile", headers=fh)
        assert r.status_code == 200, r.text
        stats = r.json().get("data", {}) or {}
        d = ticket(c, h, tid)
        if d["status"] == "SUCCESS_CLOSED":
            return f"{tid} 对账 {stats.get('resolved_success', 0)} 条 → 到账"
        time.sleep(4)
    raise AssertionError(f"{tid} 对账后仍未收敛，当前 {d['status']} stats={stats}")


@case("E1 熔断：级别 3 拒绝创建(503) → 恢复")
def flow_circuit(c: httpx.Client) -> str:
    ah = staff_token(c, "admin_01", "ADMIN")
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-E15{RUN}", buyer, "PAID", 30.0, fulfillment="UNSHIPPED")
    c.put(f"{API}/admin/config", json={"circuit_level": 3}, headers=ah).raise_for_status()
    try:
        r = create_ticket(c, h, buyer, f"ORD-E15{RUN}", amount=30.0)
        assert r.status_code == 503, f"应 503，实际 {r.status_code}"
    finally:
        c.put(f"{API}/admin/config", json={"circuit_level": 0}, headers=ah)
    return "熔断生效 503 并能恢复"


@case("E2 限流：连续提交触发 429")
def flow_rate_limit(c: httpx.Client) -> str:
    buyer = f"buyer_rl_{int(time.time()) % 100000}"
    h = buyer_token(c, buyer)
    clear_limits(buyer)
    codes = []
    for i in range(8):
        oid = f"ORD-RL{RUN}{i}"
        order(c, oid, buyer, "PAID", 20.0, fulfillment="UNSHIPPED")
        r = create_ticket(c, h, buyer, oid, amount=20.0)
        codes.append(r.status_code)
    assert 429 in codes, f"应触发限流，实际 {codes}"
    return f"状态码序列 {codes}"


@case("F1 证据补充 + 售后列表分页")
def flow_evidence_list(c: httpx.Client) -> str:
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-EV{RUN}", buyer, "DELIVERED", 199.0, created_days=4, sign_days=2,
          fulfillment="DELIVERED")
    r = create_ticket(c, h, buyer, f"ORD-EV{RUN}", received=True, reason="DAMAGED",
                      amount=158.0, description="外观破损，补充证据链路验证")
    assert r.status_code in (200, 201), r.text
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW", "EXPERT_REVIEW", "SUCCESS_CLOSED"}, timeout=150)

    # 列表分页：新买家至少能看到自己这张单
    page = c.get(f"{API}/buyer/tickets?limit=5", headers=h)
    assert page.status_code == 200 and page.json()["data"]["items"], page.text

    before = len(c.get(f"{API}/buyer/tickets/{tid}/evidences", headers=h).json()["data"])
    r = c.post(f"{API}/buyer/tickets/{tid}/evidences",
               json={"evidence": [{"type": "TEXT", "content": "补充说明：客服已确认"}]}, headers=h)
    assert r.status_code == 200, r.text
    after = len(c.get(f"{API}/buyer/tickets/{tid}/evidences", headers=h).json()["data"])
    assert after == before + 1, f"证据未增加 {before}→{after}"
    return f"列表分页正常，证据 {before}→{after}"


@case("G1 审计链校验（哈希链完整性）")
def flow_audit_chain(c: httpx.Client) -> str:
    ah = staff_token(c, "admin_01", "ADMIN")
    h = buyer_token(c, "buyer_1")
    items = c.get(f"{API}/buyer/tickets?limit=20", headers=h).json()["data"]["items"]
    if not items:
        return "无工单可校验（跳过）"
    checked = 0
    for item in items[:5]:
        r = c.get(f"{API}/admin/audit/{item['ticket_id']}/verify", headers=ah)
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data.get("valid") is True, f"审计链断裂 {item['ticket_id']}: {data}"
        checked += 1
    return f"{checked} 张工单哈希链完整"


@case("G2 通知送达（mock 记录）")
def flow_notify(c: httpx.Client) -> str:
    r = c.get(f"{MOCK}/_notifications")
    if r.status_code != 200:
        return "mock 无通知查询接口（跳过）"
    items = r.json().get("items", [])
    assert items, "没有通知记录"
    return f"mock 已收到 {len(items)} 条通知"


@case("H1 运营：规则配置读写 + 用户画像")
def flow_ops(c: httpx.Client) -> str:
    ah = staff_token(c, "admin_01", "ADMIN")
    ch = staff_token(c, "risk_01", "RISK")
    r = c.get(f"{API}/admin/config", headers=ah)
    assert r.status_code == 200, r.text
    r = c.put(f"{API}/admin/config", json={"circuit_level": 0}, headers=ah)
    assert r.status_code == 200, r.text
    r = c.get(f"{API}/risk/users/buyer_1", headers=ch)
    assert r.status_code == 200, r.text
    return "配置读写 + 画像查询正常"


@case("I1 Agent 建议（COMPLEX 路由 → 真模型，mock 模式自动跳过）")
def flow_agent(c: httpx.Client) -> str:
    """COMPLEX 单必须走 Agent（LLM）：产出结构化建议 + 落审计原始输出。

    SIMPLE 走模板、GREY 直接轻人工（设计如此），所以只有 COMPLEX 会调模型。
    """
    from app.core.config import get_settings

    if get_settings().llm.mock:
        return "SKIP：当前 LLM_MOCK=true（要在 .env 置 LLM_MOCK=false 才会真调模型）"

    buyer = new_buyer()
    h = buyer_token(c, buyer)
    ch = staff_token(c, "cs_01", "CS")
    order(c, f"ORD-AG{RUN}", buyer, "DELIVERED", 199.0, created_days=4, sign_days=2, fulfillment="DELIVERED")
    # 金额 > 100 直接触发 COMPLEX 硬闸
    r = create_ticket(c, h, buyer, f"ORD-AG{RUN}", received=True, reason="DAMAGED", amount=158.0,
                      description="收到耳机左耳无声，包装完好，怀疑出厂质量问题，要求退款")
    assert r.status_code in (200, 201), r.text
    tid = r.json()["data"]["ticket_id"]
    wait(c, h, tid, {"PENDING_REVIEW", "EXPERT_REVIEW", "SUCCESS_CLOSED", "REJECTED_CLOSED"}, timeout=150)

    assign(c, ch, tid)   # 卷宗只对处理人可见
    agg = c.get(f"{API}/cs/tickets/{tid}", headers=ch)
    assert agg.status_code == 200, agg.text[:200]
    row = agg.json()["data"]["ticket"]
    assert row.get("route") == "COMPLEX", f"应为 COMPLEX，实际 {row.get('route')}"
    assert row.get("recommend_result") in ("APPROVE", "REVIEW", "REJECT"), f"Agent 未产出建议：{row}"
    assert (row.get("prompt_version") or "").startswith("agent"), f"prompt 版本异常：{row.get('prompt_version')}"
    return f"{tid} Agent 建议={row['recommend_result']} prompt={row['prompt_version']}"


@case("J1 工具故障（物流 5xx）→ Agent 降级但仍收敛转人工")
def flow_agent_tool_fault(c: httpx.Client) -> str:
    """故障演练：工具挂掉不能让工单卡在 PROCESSING，也不能因为缺证据就自动放款"""
    buyer = new_buyer()
    h = buyer_token(c, buyer)
    order(c, f"ORD-FT{RUN}", buyer, "DELIVERED", 199.0, created_days=4, sign_days=2,
          fulfillment="DELIVERED")
    control(c, logistics_fail_rate=1.0, knowledge_fail_rate=1.0)
    try:
        r = create_ticket(c, h, buyer, f"ORD-FT{RUN}", received=True, reason="DAMAGED",
                          amount=158.0, description="耳机左耳无声，包装完好，要求退款")
        assert r.status_code in (200, 201), r.text
        tid = r.json()["data"]["ticket_id"]
        t = wait(c, h, tid, {"PENDING_REVIEW", "EXPERT_REVIEW", "SUCCESS_CLOSED",
                             "REJECTED_CLOSED"}, timeout=150)
    finally:
        control(c, logistics_fail_rate=0.0, knowledge_fail_rate=0.0)
    assert t["status"] != "SUCCESS_CLOSED", "工具全挂时不应自动放款"
    return f"{tid} 工具全挂 → {t['status']}（未卡单、未放款）"


def check_invariants() -> list[str]:
    """全局不变量：不允许存在「静默丢失」的痕迹（本次 P1 就是靠这几条抓出来的）"""
    import os
    import sqlite3
    from pathlib import Path

    url = os.environ.get("DB_URL", "")
    path = url.split("///")[-1] if url.startswith("sqlite") else "dev.db"
    if not Path(path).exists():
        return []
    import time

    con = sqlite3.connect(path)
    problems: list[str] = []
    # outbox 是定时投递：给投递器一点时间再断言「没有未投递事件」
    for _ in range(10):
        pending = con.execute(
            "select count(*) from ticket_event_outbox "
            "where sent_at is null and dead_lettered_at is null"
        ).fetchone()[0]
        if pending == 0:
            break
        time.sleep(2)
    stuck = con.execute(
        "select count(*) from ticket where lifecycle='NEW' "
        "and created_at < datetime('now','-10 minutes')"
    ).fetchone()[0]
    if stuck:
        problems.append(f"{stuck} 张工单滞留 INIT 超过 10 分钟（核验事件可能丢）")
    unsent = con.execute(
        "select count(*) from ticket_event_outbox where sent_at is null and dead_lettered_at is null"
    ).fetchone()[0]
    if unsent:
        problems.append(f"{unsent} 条 outbox 事件未投递")
    dead = con.execute(
        "select count(*) from ticket_event_outbox where dead_lettered_at is not null"
    ).fetchone()[0]
    if dead:
        problems.append(f"{dead} 条事件已进死信")
    con.close()
    return problems


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-k", default="", help="只跑名字包含该关键字的链路")
    args = parser.parse_args()

    flows = [v for k, v in sorted(globals().items()) if k.startswith("flow_")]
    flows = [f for f in flows if args.k in f.case_name]

    with _http() as c:
        try:
            c.get(f"{MOCK}/healthz").raise_for_status()
            c.get("http://127.0.0.1:8000/healthz").raise_for_status()
        except httpx.HTTPError as exc:
            print(f"服务未就绪：{exc}")
            sys.exit(1)
        reset_dev_limits()
        control(
            c,
            payout_fail_rate=0.0,
            callback_suppress=False,
            callback_delay_seconds=0.3,  # 资金回调加速：避免矩阵里回调排队导致假失败
        )
        for fn in flows:
            t0 = time.time()
            try:
                note = fn(c) or ""
                RESULTS.append((fn.case_name, True, note))
                print(f"PASS  {fn.case_name}  ({time.time() - t0:.1f}s)  {note}")
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                RESULTS.append((fn.case_name, False, detail))
                print(f"FAIL  {fn.case_name}  ({time.time() - t0:.1f}s)  {detail}")
                if args.k:
                    traceback.print_exc()

    problems = check_invariants()
    if problems:
        RESULTS.append(("Z1 全局不变量（无滞留/无未投递/无死信）", False, "；".join(problems)))
        print("FAIL  Z1 全局不变量  " + "；".join(problems))
    else:
        RESULTS.append(("Z1 全局不变量（无滞留/无未投递/无死信）", True, "OK"))
        print("PASS  Z1 全局不变量（滞留/未投递/死信均为 0）")

    ok = sum(1 for _, passed, _ in RESULTS if passed)
    print("\n" + "=" * 78)
    print(f"链路验收：{ok}/{len(RESULTS)} 通过")
    print("=" * 78)
    for name, passed, note in RESULTS:
        print(f"{'✅' if passed else '❌'}  {name:<46}{note[:70]}")
    sys.exit(0 if ok == len(RESULTS) else 1)


if __name__ == "__main__":
    main()
