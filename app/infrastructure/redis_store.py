"""Redis 基础设施：统一客户端封装（docs/03 §6 缓存设计的落地）

- 连接失败自动降级：所有依赖 Redis 的能力（限流/防重/锁/缓存/计数）在 Redis
  不可用时回退到 DB 基准实现或放行（限流降级原则：宁可用 DB 兜底也不拖垮主链路）；
- 测试可注入 FakeRedis（fakeredis），CI 无 Redis 环境也能全量跑。
"""
import contextlib
import logging
from typing import Any, cast

from redis.asyncio import Redis

from app.core.config import Settings, get_settings

log = logging.getLogger(__name__)

_store: "RedisStore | None" = None


class RedisStore:
    """薄封装：按能力暴露方法，隐藏 redis-py 细节，便于测试替换

    decode_responses=True 保证返回 str；mypy 不知该配置，故对返回值做 cast。
    """

    def __init__(self, url: str, client: Redis | None = None) -> None:
        self._client = client or Redis.from_url(url, decode_responses=True)

    @property
    def client(self) -> Redis:
        return self._client

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except Exception:
            return False

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> Any:
        return await self._client.eval(script, numkeys, *keys_and_args)

    async def set_nx_ex(self, key: str, value: str, ttl_seconds: int) -> bool:
        """SET NX EX：短时防重/分布式锁的原子原语"""
        return bool(await self._client.set(key, value, nx=True, ex=ttl_seconds))

    async def get(self, key: str) -> str | None:
        return cast("str | None", await self._client.get(key))

    async def put(self, key: str, value: str, ex: int | None = None) -> None:
        """注意：方法名不叫 set —— 会遮蔽内建 set 导致类内类型注解失效"""
        await self._client.set(key, value, ex=ex)

    async def delete(self, key: str) -> None:
        await self._client.delete(key)

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        return float(await self._client.hincrbyfloat(key, field, amount))

    async def hget(self, key: str, field: str) -> str | None:
        return cast("str | None", await self._client.hget(key, field))

    async def sadd(self, key: str, member: str) -> None:
        await self._client.sadd(key, member)

    async def srem(self, key: str, member: str) -> None:
        await self._client.srem(key, member)

    async def smembers(self, key: str) -> set[str]:
        return cast("set[str]", await self._client.smembers(key))

    async def flushdb(self) -> None:
        """仅演示/测试用：清空当前库"""
        await self._client.flushdb()

    async def close(self) -> None:
        with contextlib.suppress(Exception):  # pragma: no cover
            await self._client.aclose()


def get_redis_store(settings: Settings | None = None) -> RedisStore:
    """进程级单例（worker/API 各自持有连接池）"""
    global _store
    if _store is None:
        settings = settings or get_settings()
        _store = RedisStore(settings.redis_url)
    return _store


def reset_redis_store() -> None:
    """测试用：重置单例"""
    global _store
    _store = None
