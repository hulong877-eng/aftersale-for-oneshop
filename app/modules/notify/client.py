"""通知服务客户端：调用 Mock 通知服务（弱一致，失败由服务层有限重试）"""
import httpx

from app.core.config import get_settings
from app.domain.exceptions import ExternalDependencyException

_TIMEOUT = httpx.Timeout(5.0, connect=2.0)


class NotifyClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        base = get_settings().upstream_base_url
        self._client = httpx.AsyncClient(base_url=base, timeout=_TIMEOUT, transport=transport)

    async def close(self) -> None:
        await self._client.aclose()

    async def send(
        self, user_id: str, notify_type: str, content: str, ticket_id: str | None = None
    ) -> None:
        try:
            body = {"user_id": user_id, "type": notify_type, "content": content}
            if ticket_id:
                body["ticket_id"] = ticket_id
            resp = await self._client.post("/notify", json=body)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalDependencyException("notify", f"通知发送失败: {exc}", retryable=True) from exc


_shared_notify: NotifyClient | None = None
_loop = None


def get_notify_client() -> NotifyClient:
    """共享通知客户端（连接池复用）：调用方不要 close 共享实例。"""
    global _shared_notify, _loop
    import asyncio

    loop = asyncio.get_running_loop()
    if _loop is not loop:
        _loop = loop
        _shared_notify = None
    if _shared_notify is None:
        _shared_notify = NotifyClient()
    return _shared_notify


async def close_notify_client() -> None:
    global _shared_notify
    if _shared_notify is not None:
        await _shared_notify.close()
    _shared_notify = None