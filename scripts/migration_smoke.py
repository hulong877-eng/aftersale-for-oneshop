"""迁移冒烟：真 MySQL 上验证关键表存在（CI 用，防止 Docker/SQLite 差异漏测）。"""
import asyncio

from sqlalchemy import text

from app.infrastructure.db import SessionLocal

REQUIRED = ("buyer_account", "evidence_file_ref", "ticket", "sys_user", "settlement_ledger")


async def main() -> None:
    async with SessionLocal() as session:
        for table in REQUIRED:
            row = await session.execute(text("SHOW TABLES LIKE :t"), {"t": table})
            assert row.first() is not None, f"missing table: {table}"
    print("migration smoke ok:", ", ".join(REQUIRED))


if __name__ == "__main__":
    asyncio.run(main())