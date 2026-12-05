"""Mock 上游服务入口：订单中心/用户中心/资金系统/通知服务（可注入故障）

启动：uvicorn mock_upstream.main:app --port 8001
"""
import asyncio
import hashlib
import hmac
import random
import uuid
from datetime import UTC, datetime

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mock_upstream.store import store


class UTF8JSONResponse(JSONResponse):
    """显式 charset=utf-8：Windows PowerShell 默认按 Latin-1 解码 application/json"""

    media_type = "application/json; charset=utf-8"


app = FastAPI(
    title="mock_upstream",
    version="0.1.0",
    docs_url="/docs",
    default_response_class=UTF8JSONResponse,
)
_client: httpx.AsyncClient | None = None


def _client_once() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=5.0)
    return _client


def _sign(fund_id: str, callback_id: str, status: str, timestamp: int, secret: str) -> str:
    raw = f"{fund_id}|{callback_id}|{status}|{timestamp}".encode()
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


# ---------- 订单中心 ----------

@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok", "service": "mock_upstream"}


@app.post("/orders/{order_id}/cancel-shipment")
async def cancel_shipment(order_id: str, payload: dict) -> dict:
    """未发货退款：取消发货（幂等，已发货则返回 ok=false）"""
    order = store.orders.get(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    fulfillment = order.get("fulfillment_status") or (
        "UNSHIPPED" if order.get("status") == "PAID" else "DELIVERED"
    )
    if fulfillment != "UNSHIPPED":
        return {"ok": False, "reason": "订单已发货，无法取消"}
    order["status"] = "CANCELLED"
    order["fulfillment_status"] = "UNSHIPPED"
    return {"ok": True}


@app.post("/orders/{order_id}/intercept")
async def intercept(order_id: str, payload: dict) -> dict:
    """已发货在途退款：发起物流拦截（受控制面 intercept_fail_rate 影响，便于演练失败转人工）"""
    order = store.orders.get(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    if random.random() < store.control.intercept_fail_rate:
        return {"ok": False, "reason": "包裹已派送，拦截失败"}
    order["status"] = "RETURNING"
    return {"ok": True}


@app.get("/orders")
async def list_orders(buyer_id: str | None = None) -> dict:
    """订单列表（买家维度）：真实场景由订单系统提供，这里作为 mock 事实源"""
    items = [
        o for o in store.orders.values()
        if buyer_id is None or o.get("buyer_id") == buyer_id
    ]
    items.sort(key=lambda o: o.get("created_at") or "", reverse=True)
    return {"items": items, "total": len(items)}


@app.get("/orders/{order_id}")
async def get_order(order_id: str) -> dict:
    ctl = store.control
    if ctl.order_timeout_seconds > 0:
        await asyncio.sleep(ctl.order_timeout_seconds)
    if random.random() < ctl.order_fail_rate:
        raise HTTPException(status_code=503, detail="order service busy")
    order = store.orders.get(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    return order


class OrderIn(BaseModel):
    order_id: str = Field(min_length=1, max_length=32)
    buyer_id: str = Field(min_length=1, max_length=32)
    status: str = "DELIVERED"
    paid_amount: float = Field(gt=0)
    created_at: str
    sku_id: str | None = None
    sku_name: str | None = None
    sign_time: str | None = None
    fulfillment_status: str | None = None  # UNSHIPPED / SHIPPED / DELIVERED（缺省按 status 推导）
    ship_time: str | None = None
    logistics_no: str | None = None


@app.post("/orders")
async def register_order(payload: OrderIn) -> dict:
    order = payload.model_dump()
    return store.register_order(order)


# ---------- 用户中心 ----------

@app.get("/users/{buyer_id}")
async def get_user(buyer_id: str) -> dict:
    if random.random() < store.control.user_fail_rate:
        raise HTTPException(status_code=503, detail="user service busy")
    user = store.users.get(buyer_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    return user


# ---------- 资金系统 ----------

class PayoutIn(BaseModel):
    fund_id: str
    order_id: str
    amount: float = Field(gt=0)
    notify_url: str


@app.post("/payouts", status_code=201)
async def create_payout(payload: PayoutIn) -> dict:
    ctl = store.control
    fail = random.random() < ctl.payout_fail_rate
    payout = {
        "fund_id": payload.fund_id,
        "order_id": payload.order_id,
        "amount": payload.amount,
        "status": "PROCESSING",
        "paid_at": None,
    }
    store.register_payout(payout)
    if not ctl.payout_pending_forever:
        asyncio.create_task(_fire_callback(payload, fail))
    return payout


async def _fire_callback(payload: PayoutIn, fail: bool) -> None:
    """模拟资金系统异步回调：延迟后推送结果（携带 HMAC 验签）"""
    await asyncio.sleep(store.control.callback_delay_seconds)
    status = "FAILED" if fail else "SUCCESS"
    paid_at = datetime.now(UTC).isoformat() if not fail else None
    store.update_payout(
        payload.fund_id,
        {"status": status, "paid_at": paid_at},
    )
    if store.control.callback_suppress:
        return  # 模拟「资金侧已成功但回调丢失」——由售后侧对账任务收敛
    callback_id = f"CB{uuid.uuid4().hex[:24].upper()}"
    timestamp = int(datetime.now(UTC).timestamp())
    body = {
        "fund_id": payload.fund_id,
        "callback_id": callback_id,
        "status": status,
        "paid_at": paid_at,
        "timestamp": timestamp,
        # 密钥与售后侧 FUND_CALLBACK_SIGN_SECRET 一致（演示环境）
        "sign": _sign(payload.fund_id, callback_id, status, timestamp, "aftersale-demo-secret"),
    }
    try:
        await _client_once().post(payload.notify_url, json=body)
    except httpx.HTTPError:
        store.push_notification({"type": "callback_failed", "fund_id": payload.fund_id})


@app.get("/payouts/{fund_id}")
async def get_payout(fund_id: str) -> dict:
    payout = store.payouts.get(fund_id)
    if payout is None:
        raise HTTPException(status_code=404, detail="payout not found")
    return payout


# ---------- 物流（Agent 取证工具） ----------

@app.get("/orders/{order_id}/logistics")
async def get_logistics(order_id: str) -> dict:
    if random.random() < store.control.logistics_fail_rate:
        raise HTTPException(status_code=503, detail="logistics service busy")
    order = store.orders.get(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    if order["status"] == "DELIVERED":
        return {
            "order_id": order_id,
            "status": "DELIVERED",
            "stalled_hours": 0,
            "timeline": ["已揽收", "运输中", "已签收"],
        }
    return {
        "order_id": order_id,
        "status": "STALLED",
        "stalled_hours": 80,
        "timeline": ["已揽收", "运输中（停滞 80h）"],
    }


# ---------- 售后知识库（Agent 取证工具，Mock 为关键词匹配） ----------

_KB = [
    {"id": "kb-001", "title": "售后时效说明", "content": "签收后 30 天内可申请售后，超时需人工特批"},
    {"id": "kb-002", "title": "小额赔付自动规则", "content": "100 元以内且证据完整、无历史异常的退款可自动赔付"},
    {"id": "kb-003", "title": "补发规则", "content": "商品未送达或破损可申请补发，需提供物流或实物凭证"},
    {"id": "kb-004", "title": "发票与咨询", "content": "发票问题请走在线咨询，不进入售后赔付链路"},
]


@app.get("/knowledge/search")
async def knowledge_search(q: str = "", top_k: int = 3) -> dict:
    if random.random() < store.control.knowledge_fail_rate:
        raise HTTPException(status_code=503, detail="knowledge service busy")
    hits = [
        k for k in _KB
        if any(ch in k["title"] + k["content"] for ch in q if ch.strip())
    ]
    return {"hits": (hits or _KB)[:top_k]}


# ---------- 通知服务 ----------

class NotifyIn(BaseModel):
    user_id: str
    type: str
    content: str
    ticket_id: str | None = None


@app.post("/notify", status_code=202)
async def notify(payload: NotifyIn) -> dict:
    store.push_notification(payload.model_dump())
    return {"accepted": True}


# ---------- 故障注入控制 / 调试 ----------

@app.get("/_control")
async def get_control() -> dict:
    return store.control.dump()


@app.post("/_control")
async def set_control(request: Request) -> dict:
    patch = await request.json()
    store.control.update(patch)
    return store.control.dump()


@app.get("/notifications")
async def list_notifications() -> list[dict]:
    return list(store.notifications)
