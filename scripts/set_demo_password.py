"""把演示账号的密码统一重置为指定值（默认 123456）。

用法（compose 网络内，容器里才有 DB_URL）：
    python scripts/set_demo_password.py --password 123456

影响：buyer_account 全部买家 + sys_user 全部员工。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.infrastructure.security import hash_password


async def main(password: str) -> None:
    url = os.environ.get("DB_URL")
    if not url:
        raise SystemExit("缺少 DB_URL 环境变量（请在 app 容器内运行）")

    # bcrypt 每次约 0.2~0.3s：只用算一次哈希，然后全部复用
    digest = hash_password(password)

    engine = create_async_engine(url)
    total = {"buyer_account": 0, "sys_user": 0}
    async with engine.begin() as conn:
        for table, id_col in (("buyer_account", "buyer_id"), ("sys_user", "username")):
            result = await conn.execute(
                text(f"UPDATE `{table}` SET password_hash = :h"),
                {"h": digest},
            )
            total[table] = result.rowcount or 0
    await engine.dispose()
    print(
        f"[ok] 密码已重置为 {password}："
        f"买家 {total['buyer_account']} 个、员工 {total['sys_user']} 个"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--password", default="123456")
    args = ap.parse_args()
    try:
        asyncio.run(main(args.password))
    except Exception as exc:  # noqa: BLE001
        print(f"失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
