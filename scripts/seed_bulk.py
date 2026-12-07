"""批量造数据：买家账号 / 员工账号 / 订单（只动 mock 上游与账号表，不造工单）。

用法（在 compose 网络内）：
    python scripts/seed_bulk.py --buyers 1000 --staff 20 --orders-per-buyer 2

- 买家：调用 /auth/dev/buyer-token 幂等建 buyer_account（buyer_0001..）
- 员工：调用 /auth/dev/staff-token 建 cs_01..cs_20 / admin_01..02 等
- 订单：写 mock 上游（/orders），订单不在 MySQL，这是设计如此（订单事实由上游提供）
"""
from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import UTC, datetime, timedelta

import httpx

APP = os.environ.get("APP_BASE", "http://127.0.0.1:8000")
API = os.environ.get("API_BASE", APP + "/api/v1")
MOCK = os.environ.get("MOCK_BASE", "http://127.0.0.1:8001")

STATUSES = [("DELIVERED", 7, 3), ("DELIVERED", 10, 5), ("PAID", 2, None), ("PAID", 3, None)]
SKUS = [("SKU1001", "Type-C 数据线"), ("SKU1002", "保温杯 500ml"), ("SKU1003", "蓝牙耳机"),
        ("SKU1004", "护眼台灯"), ("SKU1005", "手机壳")]


def _iso(days_ago: int | None) -> str | None:
    if days_ago is None:
        return None
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buyers", type=int, default=1000)
    ap.add_argument("--staff", type=int, default=20)
    ap.add_argument("--orders-per-buyer", type=int, default=2)
    args = ap.parse_args()

    with httpx.Client(timeout=30.0) as c:
        print(f"[check] app={APP} mock={MOCK}")
        c.get(f"{APP}/healthz").raise_for_status()
        c.get(f"{MOCK}/healthz").raise_for_status()

        # 1) 员工：cs_01..cs_N + admin_01..02 + fin/risk 各 1
        staff = [f"cs_{i:02d}" for i in range(1, args.staff + 1)]
        staff += ["admin_01", "admin_02", "fin_01", "risk_01"]
        for name in staff:
            c.post(f"{API}/auth/dev/staff-token", json={"username": name}).raise_for_status()
        print(f"[staff] 已建/确保 {len(staff)} 个员工账号（CS {args.staff} 个）")

        # 2) 买家：buyer_0001.. 幂等建号
        buyers = [f"buyer_{i:04d}" for i in range(1, args.buyers + 1)]
        for i, bid in enumerate(buyers, 1):
            c.post(f"{API}/auth/dev/buyer-token", json={"buyer_id": bid}).raise_for_status()
            if i % 200 == 0:
                print(f"  ... buyers {i}/{len(buyers)}")
        print(f"[buyers] 已建/确保 {len(buyers)} 个买家账号")

        # 3) 订单：写 mock 上游
        created = 0
        for bid in buyers:
            for k in range(args.orders_per_buyer):
                status, created_days, sign_days = random.choice(STATUSES)
                sku_id, sku_name = random.choice(SKUS)
                order_id = f"ORD-B{bid.split('_')[-1]}-{k + 1}"
                body = {
                    "order_id": order_id,
                    "buyer_id": bid,
                    "status": status,
                    "paid_amount": round(random.uniform(19.9, 299.0), 2),
                    "created_at": _iso(created_days),
                    "sign_time": _iso(sign_days),
                    "sku_id": sku_id,
                    "sku_name": sku_name,
                    "fulfillment_status": "DELIVERED" if sign_days else "UNSHIPPED",
                }
                r = c.post(f"{MOCK}/orders", json=body)
                if r.status_code >= 400:
                    print(f"  ! order {order_id} 失败 {r.status_code} {r.text[:80]}")
                    continue
                created += 1
            if created % 500 == 0 and created:
                print(f"  ... orders {created}")
        print(f"[orders] 已写入 mock 上游 {created} 张订单")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
