"""批次3 测试：工单详情缓存（延迟双删语义）+ 冷热归档"""
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.enums import ClaimType, TicketStatus
from app.domain.ticket.ticket import Ticket
from app.infrastructure.cache import TicketDetailCache
from app.infrastructure.models import TicketModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.ops.archive import archive_closed_tickets


@pytest.fixture
def store():
    import fakeredis.aioredis

    from app.infrastructure.redis_store import RedisStore

    return RedisStore(url="fake://", client=fakeredis.aioredis.FakeRedis(decode_responses=True))


# ---------- 详情缓存 ----------

async def test_cache_put_get_invalidate(store):
    cache = TicketDetailCache(store)
    assert await cache.get("buyer_1", "AS1") is None
    await cache.put("buyer_1", "AS1", {"status": "INIT", "n": 1})
    assert (await cache.get("buyer_1", "AS1"))["status"] == "INIT"
    # key 带主体：其他买家读不到（结构上不可能越权）
    assert await cache.get("buyer_2", "AS1") is None
    await cache.invalidate("buyer_1", "AS1")
    assert await cache.get("buyer_1", "AS1") is None


async def test_cache_degraded_on_broken_store():
    class Broken:
        async def get(self, *a, **k):
            raise ConnectionError("down")

        async def put(self, *a, **k):
            raise ConnectionError("down")

        async def delete(self, *a, **k):
            raise ConnectionError("down")

    cache = TicketDetailCache(Broken())  # type: ignore[arg-type]
    assert await cache.get("buyer_1", "AS1") is None
    await cache.put("buyer_1", "AS1", {})  # 不抛异常
    await cache.invalidate("buyer_1", "AS1")  # 不抛异常


# ---------- 冷热归档 ----------

async def seed_closed(session, ticket_id: str, days_ago: int) -> None:
    closed_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days_ago)
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id=f"ORD-{ticket_id[-4:]}",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=10.0,
        trace_id="tr1",
        status_in=TicketStatus.SUCCESS_CLOSED,
        version=3,
        closed_at=closed_at,
    )
    await TicketRepository().add(session, t)
    await session.commit()
    # closed_at 由构造传入；确保落库
    await session.execute(
        TicketModel.__table__.update()
        .where(TicketModel.ticket_id == ticket_id)
        .values(closed_at=closed_at)
    )
    await session.commit()


async def test_archive_only_old_closed(session):
    await seed_closed(session, "AS2026120100000001", days_ago=120)  # 应归档
    await seed_closed(session, "AS2026120100000002", days_ago=10)  # 近期关闭：不归档
    n = await archive_closed_tickets(session, older_than_days=90)
    assert n == 1
    old = await session.get(TicketModel, "AS2026120100000001")
    recent = await session.get(TicketModel, "AS2026120100000002")
    assert old.archived_at is not None
    assert recent.archived_at is None


async def test_archive_idempotent(session):
    await seed_closed(session, "AS2026120100000003", days_ago=120)
    assert await archive_closed_tickets(session, older_than_days=90) == 1
    assert await archive_closed_tickets(session, older_than_days=90) == 0  # 已归档不重复


async def test_list_by_buyer_hot_cold_separation(session):
    await seed_closed(session, "AS2026120100000004", days_ago=120)
    await seed_closed(session, "AS2026120100000005", days_ago=5)
    await archive_closed_tickets(session, older_than_days=90)

    repo = TicketRepository()
    hot, has_more = await repo.list_by_buyer(session, "buyer_1", None, 20)
    assert [t.ticket_id for t in hot] == ["AS2026120100000005"]  # 默认只查热数据

    all_t, _ = await repo.list_by_buyer(session, "buyer_1", None, 20, include_archived=True)
    assert len(all_t) == 2  # 显式包含归档
