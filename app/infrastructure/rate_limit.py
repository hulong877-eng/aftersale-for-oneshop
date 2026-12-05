"""令牌桶限流 + 短时防重 + 分布式锁（docs/03 §6 + 高并发章节的落地）

令牌桶（Lua 原子实现）：
  bucket = {tokens, last_refill}；refill = rate * elapsed；cap = capacity；
  消费 1 token，不足则拒绝。Redis 不可用时降级放行（DB 校验兜底，宁可少拦不误伤）。
"""
import logging
import time
from dataclasses import dataclass

from app.core.config import Settings
from app.infrastructure.redis_store import RedisStore, get_redis_store

log = logging.getLogger(__name__)

_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_per_sec = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local window = tonumber(ARGV[4])  -- 桶数据保留时长（秒）

local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then
  tokens = capacity
  ts = now
else
  tokens = math.min(capacity, tokens + (now - ts) * refill_per_sec)
end
if tokens >= 1 then
  redis.call('HSET', key, 'tokens', tokens - 1, 'ts', now)
  redis.call('EXPIRE', key, window)
  return 1
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, window)
return 0
"""

_RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


class RateLimitedError(Exception):
    """限流拒绝：映射 HTTP 429"""

    def __init__(self, scope: str, detail: str = "") -> None:
        super().__init__(f"请求过于频繁（{scope}）")
        self.scope = scope
        self.detail = detail


@dataclass(frozen=True)
class Bucket:
    """桶参数：capacity=容量（突发），refill_per_sec=每秒补充"""

    capacity: float
    refill_per_sec: float


class TokenBucketLimiter:
    """分布式令牌桶：Lua 原子执行，Redis 挂掉时放行（降级）"""

    def __init__(self, store: RedisStore | None = None) -> None:
        self._store = store or get_redis_store()

    async def allow(self, key: str, bucket: Bucket, window: int = 3600, *, strict: bool = False) -> bool:
        try:
            result = await self._store.eval(
                _TOKEN_BUCKET_LUA,
                1,
                key,
                str(bucket.capacity),
                str(bucket.refill_per_sec),
                str(time.time()),
                str(window),
            )
            return int(result) == 1
        except Exception as exc:
            log.warning("rate limiter degraded (redis unavailable): %s", exc)
            if strict:
                # 创建/资金类高风险入口不允许在风控失效时继续放行
                from app.domain.exceptions import ExternalDependencyException

                raise ExternalDependencyException("redis", "限流依赖不可用，拒绝高风险操作") from exc
            return True  # 低风险场景（如 LLM QPS）可继续放行


class OrderDedup:
    """工单短时防重：同一订单 N 秒内禁止重复发起（漏斗第二层，DB 规则兜底）"""

    def __init__(self, store: RedisStore | None = None) -> None:
        self._store = store or get_redis_store()

    async def try_mark(self, order_id: str, ttl_seconds: int = 10, *, strict: bool = False) -> bool:
        """首次标记返回 True（放行），窗口内重复返回 False（拒绝）"""
        try:
            return await self._store.set_nx_ex(f"dedup:create:{order_id}", "1", ttl_seconds)
        except Exception as exc:
            log.warning("order dedup degraded (redis unavailable): %s", exc)
            if strict:
                from app.domain.exceptions import ExternalDependencyException

                raise ExternalDependencyException("redis", "防重依赖不可用，拒绝创建工单") from exc
            return True


class RedisLock:
    """分布式锁：SET NX EX + token 释放（Lua 比较删除防误删）"""

    def __init__(self, store: RedisStore | None = None) -> None:
        self._store = store or get_redis_store()

    async def acquire(self, key: str, ttl_seconds: int = 30, *, strict: bool = False) -> str | None:
        """成功返回锁 token；失败/Redis 不可用返回 None（无锁运行，乐观锁兜底）"""
        token = f"{time.time_ns()}-{id(self):x}"
        try:
            ok = await self._store.set_nx_ex(f"lock:{key}", token, ttl_seconds)
            return token if ok else None
        except Exception as exc:
            log.warning("lock acquire degraded (redis unavailable): %s", exc)
            if strict:
                from app.domain.exceptions import ExternalDependencyException

                raise ExternalDependencyException("redis", "分布式锁依赖不可用，跳过定时任务") from exc
            return "degraded-noop"  # 低风险任务：视为获得锁（业务乐观锁兜底）

    async def release(self, key: str, token: str) -> None:
        try:
            await self._store.eval(_RELEASE_LOCK_LUA, 1, f"lock:{key}", token)
        except Exception as exc:
            log.debug("lock release degraded: %s", exc)


def build_bucket(settings: Settings) -> Bucket:
    """买家提交频率桶：capacity=窗口内最大次数，refill=最大次数/窗口时长"""
    r = settings.risk
    return Bucket(capacity=float(r.ticket_freq_max), refill_per_sec=r.ticket_freq_max / r.ticket_freq_window_seconds)


def build_llm_buckets(settings: Settings) -> tuple[Bucket, Bucket]:
    """LLM 双桶：全局 QPS 桶 + 单用户分钟桶"""
    s = settings.llm
    return Bucket(capacity=s.global_qps, refill_per_sec=s.global_qps), Bucket(
        capacity=float(s.user_limit_per_minute), refill_per_sec=s.user_limit_per_minute / 60.0
    )
