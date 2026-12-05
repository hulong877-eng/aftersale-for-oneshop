"""上游客户端封装：超时、重试、降级分类（docs/03 模块3）

- 订单 = 核心依赖：失败 → 驳回工单
- 用户画像 = 非核心依赖：失败 → 风险升高 + 强制人工
"""
import httpx
from pydantic import BaseModel

from app.core.config import get_settings
from app.domain.exceptions import ExternalDependencyException

_TIMEOUT = httpx.Timeout(5.0, connect=2.0)
_RETRIES = 2  # 幂等 GET 允许有限重试


class OrderInfo(BaseModel):
    order_id: str
    buyer_id: str
    status: str
    paid_amount: float
    created_at: str
    sku_id: str | None = None
    sku_name: str | None = None
    sign_time: str | None = None  # 签收时间（质保判断）
    logistics_no: str | None = None
    phone: str | None = None  # 收货手机（售后身份校验用：比对后四位）
    # 订单履约状态：未发货 / 已发货在途 / 已签收（系统采信事实，非用户自述）
    fulfillment_status: str | None = None
    ship_time: str | None = None


class UserInfo(BaseModel):
    buyer_id: str
    registered_at: str
    blacklisted: bool = False


class OrderNotFound(Exception):
    """订单不存在：核心事实缺失，直接驳回"""


class UserNotFound(Exception):
    """用户不存在（外部用户中心查无此人）：非核心依赖，降级转人工而非驳回"""


class UpstreamClient:
    """httpx 基类：超时 + 瞬态重试，可注入 MockTransport（测试）"""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        base = get_settings().upstream_base_url
        self._client = httpx.AsyncClient(
            base_url=base, timeout=_TIMEOUT, transport=transport
        )

    async def _get_json(self, path: str) -> dict:
        last_exc: Exception | None = None
        for attempt in range(_RETRIES + 1):
            try:
                resp = await self._client.get(path)
                if resp.status_code == 404:
                    raise OrderNotFound(path)
                if resp.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"upstream 5xx: {path}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                return resp.json()
            except OrderNotFound:
                raise
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < _RETRIES:
                    continue
        raise ExternalDependencyException("upstream", str(last_exc), retryable=True)

    async def close(self) -> None:
        await self._client.aclose()


class OrderClient(UpstreamClient):
    async def get_order(self, order_id: str) -> OrderInfo:
        data = await self._get_json(f"/orders/{order_id}")
        return OrderInfo(**data)


    async def list_orders(self, buyer_id: str) -> list[OrderInfo]:
        data = await self._get_json(f"/orders?buyer_id={buyer_id}")
        return [OrderInfo(**item) for item in data.get("items", [])]

    # ---------- 物流动作（取消发货 / 拦截） ----------
    async def cancel_shipment(self, order_id: str, reason: str) -> bool:
        """未发货退款：通知订单系统取消发货，避免钱退完货还发出。"""
        return await self._post_action(f"/orders/{order_id}/cancel-shipment", reason)

    async def intercept(self, order_id: str, reason: str) -> bool:
        """已发货在途退款：发起物流拦截，成功后再退款，避免钱货两空。"""
        return await self._post_action(f"/orders/{order_id}/intercept", reason)

    async def _post_action(self, path: str, reason: str) -> bool:
        try:
            resp = await self._client.post(path, json={"reason": reason})
            if resp.status_code == 404:
                raise OrderNotFound(path)
            resp.raise_for_status()
            return bool(resp.json().get("ok", True))
        except OrderNotFound:
            raise
        except httpx.HTTPError as exc:
            raise ExternalDependencyException(
                "order", f"物流动作失败: {path} {exc}", retryable=True
            ) from exc


class UserClient(UpstreamClient):
    async def get_user(self, buyer_id: str) -> UserInfo:
        data = await self._get_json(f"/users/{buyer_id}")
        return UserInfo(**data)



_shared_order: OrderClient | None = None
_shared_user: UserClient | None = None
_loop = None


def _ensure_loop() -> None:
    """共享客户端绑定当前事件循环；跨循环（测试/重载）时重建。"""
    global _loop, _shared_order, _shared_user
    import asyncio

    loop = asyncio.get_running_loop()
    if _loop is not loop:
        _loop = loop
        _shared_order = None
        _shared_user = None


def get_order_client() -> OrderClient:
    """共享订单客户端（连接池复用）：调用方不要 close 共享实例。"""
    global _shared_order
    _ensure_loop()
    if _shared_order is None:
        _shared_order = OrderClient()
    return _shared_order


def get_user_client() -> UserClient:
    global _shared_user
    _ensure_loop()
    if _shared_user is None:
        _shared_user = UserClient()
    return _shared_user


async def close_upstream_clients() -> None:
    global _shared_order, _shared_user
    for client in (_shared_order, _shared_user):
        if client is not None:
            await client.close()
    _shared_order = None
    _shared_user = None