"""工单详情读缓存（Cache Aside + 穿透/击穿/雪崩三防）：

- **key 带主体**：`ticket:detail:{buyer_id}:{ticket_id}` —— 越权在结构上不可能；
- **穿透防护**：查不到时写短 TTL 负缓存（30s），同一不存在 ID 不再反复打 DB；
- **击穿防护**：miss 时用 Redis `SET NX EX` 抢重建锁，只有一个请求回源，其余短暂等待重读缓存；
- **雪崩防护**：TTL 加随机抖动（120s + [0, 30)s），避免一批 key 同时过期；
- Redis 不可用时整条链路降级为直读 DB（不阻断主流程）。
"""
import json
import logging
import random
import uuid
from typing import Any

from app.infrastructure.redis_store import RedisStore, get_redis_store

log = logging.getLogger(__name__)

TTL_SECONDS = 120
TTL_JITTER_SECONDS = 30
NEGATIVE_TTL_SECONDS = 30
LOCK_TTL_SECONDS = 5
_MISSING_MARK = {"__cache__": "missing"}

_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


class TicketDetailCache:
    def __init__(self, store: RedisStore | None = None) -> None:
        self.store = store or get_redis_store()

    @staticmethod
    def _key(buyer_id: str, ticket_id: str) -> str:
        return f"ticket:detail:{buyer_id}:{ticket_id}"

    @staticmethod
    def _lock_key(buyer_id: str, ticket_id: str) -> str:
        return f"ticket:detail:{buyer_id}:{ticket_id}:lock"

    @staticmethod
    def is_missing(payload: dict[str, Any] | None) -> bool:
        """负缓存标记：表示「查无此单」，调用方应直接按不存在处理而不回源 DB。"""
        return isinstance(payload, dict) and payload.get("__cache__") == "missing"

    async def get(self, buyer_id: str, ticket_id: str) -> dict[str, Any] | None:
        try:
            raw = await self.store.get(self._key(buyer_id, ticket_id))
            return json.loads(raw) if raw else None
        except Exception as exc:
            log.debug("ticket cache read degraded: %s", exc)
            return None

    async def put(self, buyer_id: str, ticket_id: str, payload: dict[str, Any]) -> None:
        try:
            # 雪崩防护：TTL 加随机抖动，避免同批 key 同时过期
            ttl = TTL_SECONDS + random.randint(0, TTL_JITTER_SECONDS)
            await self.store.put(
                self._key(buyer_id, ticket_id),
                json.dumps(payload, ensure_ascii=False, default=str),
                ex=ttl,
            )
        except Exception as exc:
            log.debug("ticket cache write degraded: %s", exc)

    async def put_missing(self, buyer_id: str, ticket_id: str) -> None:
        """穿透防护：短 TTL 负缓存标记「查无此单」。"""
        try:
            await self.store.put(
                self._key(buyer_id, ticket_id),
                json.dumps(_MISSING_MARK),
                ex=NEGATIVE_TTL_SECONDS,
            )
        except Exception as exc:
            log.debug("ticket cache negative write degraded: %s", exc)

    async def acquire_rebuild_lock(self, buyer_id: str, ticket_id: str) -> str | None:
        """击穿防护：SET NX 抢重建锁。抢到返回 token；Redis 不可用时返回 token（降级直读 DB）。"""
        token = uuid.uuid4().hex
        try:
            ok = await self.store.set_nx_ex(
                self._lock_key(buyer_id, ticket_id), token, LOCK_TTL_SECONDS
            )
            return token if ok else None
        except Exception as exc:
            log.debug("ticket cache lock degraded: %s", exc)
            return token  # 降级：拿不到分布式锁就直接单请求回源

    async def release_rebuild_lock(self, buyer_id: str, ticket_id: str, token: str) -> None:
        """只释放自己持有的锁（Lua 比对 token，避免误删别人的锁）。"""
        try:
            await self.store.eval(
                _RELEASE_LOCK_LUA, 1, self._lock_key(buyer_id, ticket_id), token
            )
        except Exception as exc:
            log.debug("ticket cache unlock degraded: %s", exc)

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
