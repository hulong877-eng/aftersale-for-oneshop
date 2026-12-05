"""资金系统客户端：发起赔付 + 主动查询真实状态（对账用）（docs/03 模块7）"""
from decimal import Decimal

import httpx
from pydantic import BaseModel

from app.core.config import get_settings
from app.domain.exceptions import ExternalDependencyException

_TIMEOUT = httpx.Timeout(8.0, connect=2.0)


class PayoutStatus(BaseModel):
    fund_id: str
    status: str
    paid_at: str | None = None


class FundClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = get_settings()
        base = self._settings.upstream_base_url
        self._client = httpx.AsyncClient(base_url=base, timeout=_TIMEOUT, transport=transport)

    async def close(self) -> None:
        await self._client.aclose()

    async def payout(
        self, fund_id: str, order_id: str, amount: Decimal | float, notify_url: str
    ) -> None:
        """发起赔付：fund_id 为幂等号，资金系统按它防重复扣款。

        wire 层用 float 传输（金额为两位小数，传输精度安全），领域/存储层保持 Decimal。
        """
        try:
            resp = await self._client.post(
                "/payouts",
                json={
                    "fund_id": fund_id,
                    "order_id": order_id,
                    "amount": float(amount),
                    "notify_url": notify_url,
                },
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalDependencyException("fund", f"发起赔付失败: {exc}", retryable=True) from exc

    async def query(self, fund_id: str) -> PayoutStatus:
        """对账用：查询资金侧真实状态（以资金系统返回为准）"""
        try:
            resp = await self._client.get(f"/payouts/{fund_id}")
            resp.raise_for_status()
            return PayoutStatus(**resp.json())
        except httpx.HTTPError as exc:
            raise ExternalDependencyException("fund", f"查询资金状态失败: {exc}", retryable=True) from exc


_shared_fund: FundClient | None = None
_loop = None


def get_fund_client() -> FundClient:
    """共享资金客户端（连接池复用）：调用方不要 close 共享实例。"""
    global _shared_fund, _loop
    import asyncio

    loop = asyncio.get_running_loop()
    if _loop is not loop:
        _loop = loop
        _shared_fund = None
    if _shared_fund is None:
        _shared_fund = FundClient()
    return _shared_fund


async def close_fund_client() -> None:
    global _shared_fund
    if _shared_fund is not None:
        await _shared_fund.close()
    _shared_fund = None