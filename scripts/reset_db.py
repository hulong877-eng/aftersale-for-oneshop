"""重置数据库 schema（e2e/压测用）：drop_all + 由 alembic upgrade head 重建。

比 `alembic downgrade base` 更稳：不依赖每版 downgrade 的逆操作正确性，
用 FK_CHECKS=0 一次性清空所有表，避免 MySQL 外键/列依赖导致的降级失败。
用法：
    $env:DB_URL='mysql+asyncmy://aftersale:aftersale@127.0.0.1:3306/aftersale?charset=utf8mb4'
    python scripts/reset_db.py
"""
import asyncio
import sys

sys.path.insert(0, ".")

from sqlalchemy import text

from app.infrastructure import models  # noqa: F401  注册全部 ORM 表（否则 drop_all 为空操作）
from app.infrastructure.db import Base, engine


async def main() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        await conn.run_sync(Base.metadata.drop_all)
        # alembic_version 不在 ORM metadata 里：必须单独清掉，否则 upgrade 认为已是最新
        await conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        await conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
    print("schema dropped (incl. alembic_version)")


if __name__ == "__main__":
    asyncio.run(main())
