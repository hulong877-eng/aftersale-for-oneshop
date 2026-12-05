"""Agent 工具客户端：物流轨迹 + 售后知识库（Mock 上游，可替换真实系统）"""
import httpx

from app.core.config import get_settings
from app.domain.exceptions import ExternalDependencyException

_TIMEOUT = httpx.Timeout(5.0, connect=2.0)


class _ToolClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        base = get_settings().upstream_base_url
        self._client = httpx.AsyncClient(base_url=base, timeout=_TIMEOUT, transport=transport)

    async def close(self) -> None:
        await self._client.aclose()


class LogisticsClient(_ToolClient):
    async def get_logistics(self, order_id: str) -> dict:
        """物流轨迹（Agent 取证工具）"""
        try:
            resp = await self._client.get(f"/orders/{order_id}/logistics")
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise ExternalDependencyException("logistics", str(exc)) from exc


class KnowledgeClient(_ToolClient):
    async def search(self, query: str, top_k: int = 3) -> list[dict]:
        """售后政策知识库检索（Agent 取证工具，Mock 为关键词匹配）"""
        try:
            resp = await self._client.get("/knowledge/search", params={"q": query, "top_k": top_k})
            resp.raise_for_status()
            return resp.json().get("hits", [])
        except httpx.HTTPError as exc:
            raise ExternalDependencyException("knowledge", str(exc)) from exc
