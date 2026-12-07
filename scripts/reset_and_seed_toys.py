"""玩具品牌演示数据：清空旧工单/旧订单，重建 20 个玩具 SKU + 1000 买家 × 3 单。

用法（compose 网络内）：
    python scripts/reset_and_seed_toys.py

做三件事：
1. 清空售后业务表（工单/审计/快照/账本/退货/通知等），保留员工、买家账号、风控配置；
2. 清空 mock 上游里的旧订单；
3. 写入 20 个玩具 SKU × 3000 张订单（每个买家 3 单）。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

APP = os.environ.get("APP_BASE", "http://127.0.0.1:8000")
API = os.environ.get("API_BASE", APP + "/api/v1")
MOCK = os.environ.get("MOCK_BASE", "http://127.0.0.1:8001")

# 清空时保留的表：身份与配置
KEEP_TABLES = {
    "sys_user",
    "buyer_account",
    "user_risk",
    "risk_rule_config",
    "risk_rule_change",
    "alembic_version",
}

# 20 款玩具（品牌感命名 + 价格区间）
TOYS = [
    ("TOY-1001", "星轨遥控赛车", 199.0),
    ("TOY-1002", "极光磁力积木 120 片", 269.0),
    ("TOY-1003", "恐龙考古挖掘套装", 89.0),
    ("TOY-1004", "毛绒泰迪熊 60cm", 129.0),
    ("TOY-1005", "编程机器人小车", 399.0),
    ("TOY-1006", "木质轨道火车套装", 349.0),
    ("TOY-1007", "儿童显微镜套装", 159.0),
    ("TOY-1008", "遥控无人机 Mini", 459.0),
    ("TOY-1009", "厨房过家家玩具套装", 219.0),
    ("TOY-1010", "水枪大作战套装", 59.0),
    ("TOY-1011", "拼装机械手臂", 189.0),
    ("TOY-1012", "儿童电子琴 37 键", 239.0),
    ("TOY-1013", "太空沙手工套装", 79.0),
    ("TOY-1014", "轨道赛车套装", 299.0),
    ("TOY-1015", "动物认知拼图", 49.0),
    ("TOY-1016", "遥控越野车", 329.0),
    ("TOY-1017", "儿童望远镜", 139.0),
    ("TOY-1018", "磁力片建构套装", 259.0),
    ("TOY-1019", "过家家医生玩具箱", 99.0),
    ("TOY-1020", "益智逻辑桌游", 119.0),
]

SCENARIOS = [
    ("DELIVERED", 5, 2, "DELIVERED"),   # 已签收（可售后）
    ("DELIVERED", 9, 6, "DELIVERED"),   # 已签收较早
    ("PAID", 1, None, "UNSHIPPED"),     # 未发货（仅退款场景）
    ("SHIPPED", 3, None, "IN_TRANSIT"), # 在途（拦截场景）
]


def _iso(days_ago: int | None) -> str | None:
    if days_ago is None:
        return None
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


async def wipe_business_tables() -> None:
    url = os.environ.get("DB_URL")
    if not url:
        raise SystemExit("缺少 DB_URL")
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        rows = (await conn.execute(text("SHOW TABLES"))).scalars().all()
        wiped = []
        for name in rows:
            if name in KEEP_TABLES:
                continue
            await conn.execute(text(f"DELETE FROM `{name}`"))
            wiped.append(name)
        await conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    await engine.dispose()
    print(f"[db] 已清空 {len(wiped)} 张业务表（保留员工/买家/风控配置）")


def wipe_mock_orders(client: httpx.Client) -> None:
    resp = client.get(f"{MOCK}/orders")
    resp.raise_for_status()
    orders = resp.json().get("items", [])
    for o in orders:
        client.delete(f"{MOCK}/orders/{o['order_id']}")
    print(f"[mock] 已删除旧订单 {len(orders)} 张")


def seed(client: httpx.Client, buyers: int, per_buyer: int) -> None:
    created = 0
    for i in range(1, buyers + 1):
        bid = f"buyer_{i:04d}"
        client.post(f"{API}/auth/dev/buyer-token", json={"buyer_id": bid})
        for k in range(per_buyer):
            to, created_days, sign_days, fulfillment = SCENARIOS[k % len(SCENARIOS)]
            sku_id, sku_name, price = TOYS[(i + k) % len(TOYS)]
            body = {
                "order_id": f"ORD-{i:04d}-{k + 1}",
                "buyer_id": bid,
                "status": to,
                "paid_amount": round(price * random.choice([1.0, 1.0, 0.9]), 2),
                "created_at": _iso(created_days),
                "sign_time": _iso(sign_days),
                "sku_id": sku_id,
                "sku_name": sku_name,
                "fulfillment_status": fulfillment,
            }
            r = client.post(f"{MOCK}/orders", json=body)
            if r.status_code >= 400:
                print(f"  ! {body['order_id']} 失败 {r.status_code}")
                continue
            created += 1
        if i % 200 == 0:
            print(f"  ... 买家 {i}/{buyers}，订单 {created}")
    print(f"[orders] 已写入 {created} 张玩具订单（{len(TOYS)} 个 SKU）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buyers", type=int, default=1000)
    ap.add_argument("--orders-per-buyer", type=int, default=3)
    args = ap.parse_args()

    with httpx.Client(timeout=30.0) as c:
        c.get(f"{APP}/healthz").raise_for_status()
        c.get(f"{MOCK}/healthz").raise_for_status()

        asyncio.run(wipe_business_tables())
        wipe_mock_orders(c)
        seed(c, args.buyers, args.orders_per_buyer)


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
