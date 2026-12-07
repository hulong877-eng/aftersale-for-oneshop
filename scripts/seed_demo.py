"""演示数据播种：往 mock 订单系统 + 售后系统里灌一批可演示的数据。

用法（先起好 mock:8001 与 app:8000）：
    python scripts/seed_demo.py            # 播种
    python scripts/seed_demo.py --reset    # 先清空本脚本创建的演示订单再播种

设计：
- orders 覆盖「未发货 / 已发货在途 / 已签收」三种履约状态，金额有大有小；
- 只给部分订单创建售后，留几张「干净订单」给你现场演示申请流程；
- 售后覆盖：小额自动办结、大额转人工、退货退款（含寄件方案）、在途拦截、买家申诉。
"""
import argparse
import contextlib
import os
import sys
from datetime import UTC, datetime, timedelta

import httpx
import redis

API = os.environ.get("API_BASE", "http://127.0.0.1:8000/api/v1")
MOCK = os.environ.get("MOCK_BASE", "http://127.0.0.1:8001")

DEMO_ORDERS = [
    # order_id, buyer, status, paid, sku_id, sku_name, 天数前下单, 天数前签收(None=未签收), fulfillment
    ("ORD-3001", "buyer_1", "PAID", 39.90, "SKU3001", "Type-C 快充数据线 1.5m", 3, None, "UNSHIPPED"),
    ("ORD-3002", "buyer_1", "DELIVERED", 59.90, "SKU3002", "316 不锈钢保温杯 500ml", 6, 4, "DELIVERED"),
    ("ORD-3003", "buyer_1", "DELIVERED", 199.00, "SKU3003", "无线蓝牙耳机 Pro", 10, 7, "DELIVERED"),
    ("ORD-3004", "buyer_1", "PAID", 158.00, "SKU3004", "护眼台灯 国AA级", 2, None, "UNSHIPPED"),
    ("ORD-3005", "buyer_1", "DELIVERED", 29.90, "SKU3005", "磨砂手机壳 透明", 5, 3, "DELIVERED"),
    ("ORD-3006", "buyer_2", "PAID", 45.00, "SKU3006", "纯棉短袖 T 恤 L", 2, None, "SHIPPED"),
    ("ORD-3007", "buyer_1", "DELIVERED", 12.90, "SKU3007", "运动袜 3 双装", 12, 9, "DELIVERED"),
    ("ORD-3008", "buyer_1", "PAID", 66.00, "SKU3008", "陶瓷马克杯 350ml", 1, None, "UNSHIPPED"),
    ("ORD-3009", "buyer_2", "DELIVERED", 88.00, "SKU3009", "亚麻衬衫 米白 M", 8, 5, "DELIVERED"),
    ("ORD-3010", "buyer_2", "PAID", 26.00, "SKU3010", "手机支架 铝合金", 2, None, "UNSHIPPED"),
]

# (标签, order_id, 售后类型, 是否收到, 原因, 金额, 退货方案, 说明)
DEMO_TICKETS = [
    ("小额未发货退款（自动办结）", "ORD-3001", "REFUND", False, "LATE_SHIPMENT", 39.90, None,
     "下单三天仍未发货，客服承诺 48 小时"),
    ("已签收破损（转人工）", "ORD-3002", "REFUND", True, "DAMAGED", 59.90, None,
     "收到时杯身有凹坑，影响使用"),
    ("退货退款（含寄件方案）", "ORD-3003", "RETURN_REFUND", True, "WRONG_SIZE", 89.00,
     {"mode": "DOOR_PICKUP", "address": "杭州 西湖区 某小区 3-201 张三 13800000000",
      "freight_estimate": 5.30, "freight_insurance": True, "pickup_window": "2026-12-05 10:00-12:00"},
     "耳机降噪效果与描述不符，想退货退款"),
    ("大额未发货退款（转人工）", "ORD-3004", "REFUND", False, "LATE_SHIPMENT", 158.00, None,
     "预售承诺 7 天发货，已超期两周"),
    ("在途退款（物流拦截）", "ORD-3006", "REFUND", False, "NOT_DELIVERED", 45.00, None,
     "物流三天没更新，商品还没收到"),
    ("买家退货退款（buyer_2）", "ORD-3009", "RETURN_REFUND", True, "QUALITY", 88.00,
     {"mode": "STATION", "address": "上海 浦东新区 世纪大道 100 号 李四 13900000000",
      "freight_estimate": 0.00, "freight_insurance": False},
     "面料起球，申请退货退款"),
    ("小额未发货退款·自动办结（buyer_2）", "ORD-3010", "REFUND", False, "LATE_SHIPMENT", 26.00, None,
     "下单两天未发货，申请退款"),
]


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def seed_orders(client: httpx.Client, reset: bool) -> None:
    if reset:
        for order_id, *_ in DEMO_ORDERS:
            with contextlib.suppress(httpx.HTTPError):
                client.delete(f"{MOCK}/orders/{order_id}")
    for order_id, buyer, status, paid, sku_id, sku_name, created_days, sign_days, fulfillment in DEMO_ORDERS:
        body = {
            "order_id": order_id,
            "buyer_id": buyer,
            "status": status,
            "paid_amount": paid,
            "created_at": _days_ago(created_days),
            "sign_time": _days_ago(sign_days) if sign_days else None,
            "sku_id": sku_id,
            "sku_name": sku_name,
            "fulfillment_status": fulfillment,
        }
        resp = client.post(f"{MOCK}/orders", json=body)
        resp.raise_for_status()
    print(f"[orders] 已注册 {len(DEMO_ORDERS)} 张订单（buyer_1 / buyer_2）")


def _token(client: httpx.Client, buyer_id: str) -> str:
    resp = client.post(f"{API}/auth/dev/buyer-token", json={"buyer_id": buyer_id})
    resp.raise_for_status()
    return resp.json()["data"]["access_token"]


def _clear_rate_limit(r: "redis.Redis", buyer_id: str) -> None:
    """演示播种：清掉创建接口的令牌桶，避免脚本连发被限流（生产当然不清）。"""
    try:
        for key in r.scan_iter(f"rate:create:*{buyer_id}*"):
            r.delete(key)
    except Exception:
        pass


def seed_tickets(client: httpx.Client) -> None:
    tokens = {"buyer_1": _token(client, "buyer_1"), "buyer_2": _token(client, "buyer_2")}
    try:
        rdb = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"), decode_responses=True)
        rdb.ping()
    except Exception:
        rdb = None
    created = []
    for label, order_id, as_type, received, reason, amount, shipment, desc in DEMO_TICKETS:
        buyer = "buyer_2" if order_id in ("ORD-3006", "ORD-3009", "ORD-3010") else "buyer_1"
        body = {
            "apply_no": f"AP_DEMO_{order_id}_{as_type[:3]}",
            "order_id": order_id,
            "after_sale_type": as_type,
            "goods_received": received,
            "reason": reason,
            "refund_amount": amount,
            "refund_channel": "WECHAT" if as_type == "RETURN_REFUND" else "ORIGINAL",
            "description": desc,
            "evidence": [
                {
                    "type": "IMAGE",
                    "content": f"{label} 举证照片",
                    "file_urls": [f"https://cdn.example.com/demo/{order_id}.jpg"],
                }
            ],
        }
        if shipment:
            body["shipment"] = shipment
            body["return_quantity"] = 1
            body["agreement_accepted"] = True
        _clear_rate_limit(rdb, buyer)
        resp = client.post(
            f"{API}/buyer/tickets",
            json=body,
            headers={"Authorization": f"Bearer {tokens[buyer]}"},
        )
        if resp.status_code not in (200, 201):
            print(f"  ! {label} 创建失败 {resp.status_code}: {resp.text[:120]}")
            continue
        data = resp.json()["data"]
        created.append((label, data.get("ticket_id"), buyer, data.get("duplicated")))
    print(f"[tickets] 已创建 {len(created)} 张售后单")
    return created


def report(client: httpx.Client, created: list) -> None:
    import time

    print("\n等待链路推进（约 30s）…")
    time.sleep(30)
    tokens = {"buyer_1": _token(client, "buyer_1"), "buyer_2": _token(client, "buyer_2")}
    print(f"\n{'售后单号':<22}{'场景':<26}{'买家':<9}{'状态'}")
    print("-" * 78)
    for label, ticket_id, buyer, _dup in created:
        if not ticket_id:
            continue
        resp = client.get(
            f"{API}/buyer/tickets/{ticket_id}",
            headers={"Authorization": f"Bearer {tokens[buyer]}"},
        )
        status = resp.json()["data"]["status"] if resp.status_code == 200 else f"HTTP {resp.status_code}"
        print(f"{ticket_id:<22}{label:<26}{buyer:<9}{status}")


def clean_queue(client: httpx.Client) -> None:
    """把非演示订单的历史待复核工单裁决掉（走正常 CS 裁决接口，不直接改库）"""
    cs = client.post(
        f"{API}/auth/dev/staff-token", json={"username": "cs_01", "role": "CS"}
    ).json()["data"]["access_token"]
    ch = {"Authorization": f"Bearer {cs}"}
    resp = client.get(f"{API}/cs/todos", params={"limit": 200}, headers=ch)
    if resp.status_code != 200:
        print(f"[clean] 队列查询失败 {resp.status_code}：{resp.text[:120]}")
        return
    todos = resp.json()["data"]["items"]
    victims = [t for t in todos if not str(t["order_id"]).startswith("ORD-30")]
    closed = 0
    for t in victims:
        tid = t["ticket_id"]
        try:
            client.post(f"{API}/cs/tickets/{tid}/assign", headers=ch)
            r = client.post(
                f"{API}/cs/tickets/{tid}/verdict",
                json={"verdict_solution": "REJECT", "verdict_note": "演示数据清理：历史压测工单"},
                headers=ch,
            )
            if r.status_code == 200:
                closed += 1
        except httpx.HTTPError:
            continue
    print(f"[clean] 已裁决关闭 {closed}/{len(victims)} 张历史工单（保留 ORD-30xx 演示单）")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="先删除同名演示订单")
    parser.add_argument(
        "--clean",
        action="store_true",
        help="关闭非演示（非 ORD-30xx）的待复核工单，让演示队列干净",
    )
    args = parser.parse_args()

    with httpx.Client(timeout=15.0) as client:
        try:
            client.get(f"{MOCK}/healthz").raise_for_status()
            client.get(os.environ.get("APP_BASE", "http://127.0.0.1:8000") + "/healthz").raise_for_status()
        except httpx.HTTPError as exc:
            print(f"请先启动 mock(8001) 与 app(8000)：{exc}")
            sys.exit(1)
        seed_orders(client, args.reset)
        if args.clean:
            clean_queue(client)
        created = seed_tickets(client)
        report(client, created)
        print("\n提示：留给你现场演示申请流程的干净订单：ORD-3005 / ORD-3007 / ORD-3008")
        print("提示：同一买家 5 分钟内提交 ≥5 单会触发 R5 高频规则并转人工（这是防刷单的正常行为）")


if __name__ == "__main__":
    main()
