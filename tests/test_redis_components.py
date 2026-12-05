"""Redis 组件测试：令牌桶/短时防重/分布式锁/画像缓存（FakeRedis + Lua）"""
import asyncio

import pytest

from app.infrastructure.rate_limit import Bucket, OrderDedup, RedisLock, TokenBucketLimiter
from app.infrastructure.redis_store import RedisStore
from app.modules.risk.user_risk_repo import UserRiskRepository


@pytest.fixture
def store():
    import fakeredis.aioredis

    return RedisStore(url="fake://", client=fakeredis.aioredis.FakeRedis(decode_responses=True))


# ---------- 令牌桶 ----------

async def test_token_bucket_capacity_and_deny(store):
    limiter = TokenBucketLimiter(store)
    bucket = Bucket(capacity=3, refill_per_sec=1.0)
    for _ in range(3):
        assert await limiter.allow("rate:test:a", bucket) is True
    assert await limiter.allow("rate:test:a", bucket) is False  # 桶空拒绝
    assert await limiter.allow("rate:test:b", bucket) is True  # 不同 key 独立


async def test_token_bucket_refill(store):
    limiter = TokenBucketLimiter(store)
    bucket = Bucket(capacity=1, refill_per_sec=2.0)  # 0.5s 补 1 token
    assert await limiter.allow("rate:test:r", bucket) is True
    assert await limiter.allow("rate:test:r", bucket) is False
    await asyncio.sleep(1.1)
    assert await limiter.allow("rate:test:r", bucket) is True  # 补充后放行


async def test_limiter_degrades_open_on_broken_redis():
    class BrokenStore:
        async def eval(self, *a):
            raise ConnectionError("down")

    limiter = TokenBucketLimiter(BrokenStore())  # type: ignore[arg-type]
    assert await limiter.allow("rate:x", Bucket(1, 1)) is True  # 降级放行


# ---------- 短时防重 ----------

async def test_order_dedup_window(store):
    dedup = OrderDedup(store)
    assert await dedup.try_mark("ORD-1") is True
    assert await dedup.try_mark("ORD-1") is False  # 窗口内重复
    assert await dedup.try_mark("ORD-2") is True


# ---------- 分布式锁 ----------

async def test_redis_lock_mutex(store):
    locker = RedisLock(store)
    t1 = await locker.acquire("cron:test")
    assert t1 is not None
    assert await locker.acquire("cron:test") is None  # 互斥
    await locker.release("cron:test", t1)
    t2 = await locker.acquire("cron:test")
    assert t2 is not None


# ---------- 画像缓存 ----------

async def test_profile_cache_and_invalidation(session, store):
    repo = UserRiskRepository(store)
    # miss 回库回填
    p1 = await repo.get_profile(session, "buyer_1")
    assert p1["risk_level"] == "LOW"
    # 命中缓存（绕过 DB 也能读）
    p2 = await repo.get_profile(session, "buyer_1")
    assert p2["total_appeal_count"] == 0
    # 更新即失效
    await repo.update_stats(session, "buyer_1", total_appeal_count=7)
    p3 = await repo.get_profile(session, "buyer_1")
    assert p3["total_appeal_count"] == 7

