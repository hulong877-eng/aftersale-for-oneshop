"""测试夹具：SQLite 临时库 + 依赖覆盖 + 测试客户端"""
import contextlib
import os

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.infrastructure.redis_store as rs_mod
from app.core.config import Settings
from app.domain.enums import OperatorRole
from app.infrastructure import models  # noqa: F401 注册全部 ORM 模型
from app.infrastructure.db import Base, get_session
from app.infrastructure.rate_limit import OrderDedup, RedisLock, TokenBucketLimiter
from app.infrastructure.redis_store import RedisStore
from app.infrastructure.security import create_access_token, hash_password
from app.main import create_app


@pytest.fixture(autouse=True)
def _fake_redis_singleton():
    """所有测试统一使用 FakeRedis 单例：不依赖本机 Redis，杜绝跨测试键污染（CI 安全）"""
    import fakeredis.aioredis

    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    rs_mod._store = RedisStore(url="fake://", client=fake)
    yield
    rs_mod.reset_redis_store()


@pytest_asyncio.fixture
async def session_factory(tmp_path):
    """每测试独立临时库文件；设置 TEST_DB_URL 时改用外部库（MySQL CI 集成测试）。

    MySQL 分支按「每测试 drop_all+create_all」隔离，覆盖 SQLite 测不到的事务/锁/JSON/索引差异。
    """
    test_db = os.environ.get("TEST_DB_URL")
    if test_db:
        # NullPool：不池化连接，避免 asyncmy 后台任务在函数级事件循环关闭后残留
        # （"Event loop is closed" 的来源），MySQL 集成测试用不到连接复用。
        engine = create_async_engine(test_db, poolclass=NullPool)
        async with engine.begin() as conn:
            # MySQL 外键约束下 drop_all 可能因表依赖顺序报错：显式关 FK 再重建
            from sqlalchemy import text

            await conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    else:
        db_file = tmp_path / "test.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    with contextlib.suppress(RuntimeError):  # 事件循环已关闭：连接已随之释放
        await engine.dispose()


@pytest_asyncio.fixture
async def session(session_factory):
    async with session_factory() as s:
        yield s


@pytest_asyncio.fixture
async def client(session_factory):
    settings = Settings(env="test", mq_enabled=False, dev_auth_enabled=True)
    app = create_app(settings)

    # Redis 替身：fakeredis（含 Lua 支持），保证限流/防重/锁测试确定性与 CI 无 Redis 可跑
    import fakeredis.aioredis

    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    fake_store = RedisStore(url="fake://", client=fake)
    app.state.redis_store = fake_store
    app.state.rate_limiter = TokenBucketLimiter(fake_store)
    app.state.order_dedup = OrderDedup(fake_store)
    app.state.locker = RedisLock(fake_store)

    async def override_session():
        # 与生产 get_session 保持一致：用例边界提交/回滚（否则会掩盖"未提交事件"缺陷）
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def buyer_token(buyer_id: str = "buyer_1") -> str:
    return create_access_token(buyer_id, OperatorRole.BUYER)


def staff_token(username: str, role: OperatorRole) -> str:
    return create_access_token(username, role)


def buyer_headers(buyer_id: str = "buyer_1") -> dict[str, str]:
    return {"Authorization": f"Bearer {buyer_token(buyer_id)}"}


async def seed_staff(session_factory, username: str, role: OperatorRole, password: str = "pass123") -> None:
    async with session_factory() as s:
        s.add(
            models.SysUserModel(
                username=username, password_hash=hash_password(password), role=role.value
            )
        )
        await s.commit()


async def seed_reservation(
    session,
    *,
    ticket_id: str,
    order_id: str,
    buyer_id: str,
    amount,
    round_no: int = 0,
    status: str = "RESERVED",
    paid_amount=None,
) -> None:
    """测试夹具：为已进入资金链路的工单补一条结算授权。"""
    from decimal import Decimal

    from app.modules.settlement.repository import SettlementRepository

    value = Decimal(str(amount))
    repo = SettlementRepository()
    await repo.reserve(
        session,
        ticket_id=ticket_id,
        round_no=round_no,
        order_id=order_id,
        buyer_id=buyer_id,
        amount=value,
        paid_amount=Decimal(str(paid_amount or value)),
        daily_max=Decimal("300"),
        reason="test_fixture",
    )
    if status == "CONFIRMED":
        await repo.confirm(session, ticket_id, round_no, f"FD_TEST_{ticket_id}_{round_no}")


async def outbox_events(session) -> list:
    """读取本会话可见的发件箱行（业务只 stage，不再直接 publish）"""
    from sqlalchemy import select

    from app.domain.enums import EventType
    from app.domain.events import DomainEvent
    from app.infrastructure.models import TicketEventOutboxModel

    rows = list(
        await session.scalars(
            select(TicketEventOutboxModel).order_by(TicketEventOutboxModel.id)
        )
    )
    return [
        DomainEvent(
            EventType(r.event_type),
            r.ticket_id,
            event_id=r.event_id,
            payload=(r.payload or {}).get("payload", {}),
        )
        for r in rows
    ]
