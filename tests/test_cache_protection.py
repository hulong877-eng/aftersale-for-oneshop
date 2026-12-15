"""缓存三防（穿透/击穿/雪崩）测试：负缓存、重建互斥锁、TTL 抖动与降级。"""
import pytest

from app.infrastructure.cache import (
    NEGATIVE_TTL_SECONDS,
    TTL_JITTER_SECONDS,
    TTL_SECONDS,
    TicketDetailCache,
)
from app.infrastructure.redis_store import RedisStore


@pytest.fixture
def store():
    import fakeredis.aioredis

    return RedisStore(url="fake://", client=fakeredis.aioredis.FakeRedis(decode_responses=True))


async def test_ttl_has_jitter(store):
    """雪崩防护：TTL 不是固定值，而是 120s + [0,30)s 抖动。"""
    cache = TicketDetailCache(store)
    await cache.put("buyer_1", "AS1", {"x": 1})
    ttl = await store.client.ttl("ticket:detail:buyer_1:AS1")
    assert TTL_SECONDS <= ttl <= TTL_SECONDS + TTL_JITTER_SECONDS


async def test_negative_cache_marks_missing(store):
    """穿透防护：查无此单写短 TTL 负缓存标记。"""
    cache = TicketDetailCache(store)
    await cache.put_missing("buyer_1", "AS-NOPE")
    got = await cache.get("buyer_1", "AS-NOPE")
    assert TicketDetailCache.is_missing(got)
    ttl = await store.client.ttl("ticket:detail:buyer_1:AS-NOPE")
    assert 0 < ttl <= NEGATIVE_TTL_SECONDS


async def test_rebuild_lock_is_exclusive(store):
    """击穿防护：同一 key 只有一个请求拿到重建锁。"""
    cache = TicketDetailCache(store)
    t1 = await cache.acquire_rebuild_lock("buyer_1", "AS1")
    assert t1 is not None
    assert await cache.acquire_rebuild_lock("buyer_1", "AS1") is None
    # 用错 token 释放不掉别人的锁
    await cache.release_rebuild_lock("buyer_1", "AS1", "wrong-token")
    assert await cache.acquire_rebuild_lock("buyer_1", "AS1") is None
    await cache.release_rebuild_lock("buyer_1", "AS1", t1)
    assert await cache.acquire_rebuild_lock("buyer_1", "AS1") is not None


async def test_lock_degrades_on_broken_store():
    """Redis 故障时锁降级：返回 token 直读 DB，不阻断主链路。"""

    class Broken:
        async def get(self, *a, **k):
            raise ConnectionError("down")

        async def put(self, *a, **k):
            raise ConnectionError("down")

        async def delete(self, *a, **k):
            raise ConnectionError("down")

    cache = TicketDetailCache(Broken())  # type: ignore[arg-type]
    token = await cache.acquire_rebuild_lock("buyer_1", "AS1")
    assert token is not None
    await cache.release_rebuild_lock("buyer_1", "AS1", token)  # 不抛异常


async def test_risk_rule_config_cache_hit_without_db(session):
    """配置类缓存命中时不再回源 DB；并验证单飞锁路径可正常回填。"""
    from app.modules.risk.rule_config_repo import RiskRuleRepository

    repo = RiskRuleRepository()
    repo.clear_cache()
    rules = await repo.get_effective(session)
    assert "R1_SINGLE_MAX" in rules

    class Boom:
        def __getattr__(self, name):
            raise AssertionError("缓存命中时不应回源 DB")

    again = await repo.get_effective(Boom())  # type: ignore[arg-type]
    assert again is rules
