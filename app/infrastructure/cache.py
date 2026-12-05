"""工单详情读缓存（Cache Aside）：

- **key 带主体**：`ticket:detail:{buyer_id}:{ticket_id}` —— 越权在结构上不可能，
  不依赖 payload 字段复核（约定式防线容易漏）；
- TTL 120s；写路径统一 await 失效（无 fire-and-forget 任务）；
- Redis 不可用时降级为直读 DB。
"""
import json
import logging
from typing import Any

from app.infrastructure.redis_store import RedisStore, get_redis_store

log = logging.getLogger(__name__)

TTL_SECONDS = 120


class TicketDetailCache:
    def __init__(self, store: RedisStore | None = None) -> None:
        self.store = store or get_redis_store()

    @staticmethod
    def _key(buyer_id: str, ticket_id: str) -> str:
        return f"ticket:detail:{buyer_id}:{ticket_id}"

    async def get(self, buyer_id: str, ticket_id: str) -> dict[str, Any] | None:
        try:
            raw = await self.store.get(self._key(buyer_id, ticket_id))
            return json.loads(raw) if raw else None
        except Exception as exc:
            log.debug("ticket cache read degraded: %s", exc)
            return None

    async def put(self, buyer_id: str, ticket_id: str, payload: dict[str, Any]) -> None:
        try:
            await self.store.put(
                self._key(buyer_id, ticket_id),
                json.dumps(payload, ensure_ascii=False, default=str),
                ex=TTL_SECONDS,
            )
        except Exception as exc:
            log.debug("ticket cache write degraded: %s", exc)

    async def invalidate(self, buyer_id: str, ticket_id: str) -> None:
        try:
            await self.store.delete(self._key(buyer_id, ticket_id))
        except Exception as exc:
            log.debug("ticket cache delete degraded: %s", exc)


_cache: TicketDetailCache | None = None


def get_ticket_cache(store: RedisStore | None = None) -> TicketDetailCache:
    global _cache
    if _cache is None:
        _cache = TicketDetailCache(store)
    return _cache


def reset_ticket_cache() -> None:
    global _cache
    _cache = None
