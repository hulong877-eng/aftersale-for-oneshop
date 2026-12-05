"""数据库会话管理：engine 惰性连接（DB 不可用时应用仍可启动，业务接口才报错）"""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
engine = create_async_engine(
    _settings.db_url,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=10,
    max_overflow=20,
    echo=_settings.debug,
)

if _settings.db_url.startswith("sqlite"):
    # SQLite（本地开发/压测/单测）：WAL + busy_timeout 降低并发写锁竞争
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")  # SQLite 默认关闭外键：测试/本地与生产语义对齐
        cursor.close()

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@asynccontextmanager
async def unit_of_work_from(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    """任意会话工厂的事务边界：定时任务、后台合并发送等独立会话都走这里。

    业务代码只允许 flush（拿自增 id / 提前撞唯一约束），不得自己 commit。
    """
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def unit_of_work() -> AsyncIterator[AsyncSession]:
    """默认会话工厂的边界包装器（HTTP / MQ / cron 共用）。"""
    async with unit_of_work_from(SessionLocal) as session:
        yield session


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：每请求一个会话，用例边界统一提交/回滚。

    把提交点收敛到依赖出口后，任何 service 忘记 commit 的 stage_event 也不会丢。
    测试的 dependency_overrides 必须保持同样语义（见 tests/conftest.py）。
    """
    async with unit_of_work() as session:
        yield session
