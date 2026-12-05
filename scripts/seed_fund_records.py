"""资金回调洪峰压测种子：灌入 N 条 PROCESSING 资金流水（回调签收压测用）

用法：
    $env:DB_URL='mysql+asyncmy://aftersale:aftersale@127.0.0.1:3306/aftersale_loadtest?charset=utf8mb4'
    python scripts/seed_fund_records.py --count 3000
"""
import argparse
import asyncio
import sys
from decimal import Decimal

sys.path.insert(0, ".")

from app.infrastructure.db import SessionLocal  # noqa: E402
from app.infrastructure.models import FundRecordModel  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=3000)
    parser.add_argument("--prefix", default="FDLOAD")
    args = parser.parse_args()
    async with SessionLocal() as session:
        for i in range(args.count):
            session.add(
                FundRecordModel(
                    fund_id=f"{args.prefix}{i:06d}",
                    ticket_id=f"AST{args.prefix}{i:06d}",
                    order_id=f"ORD-{args.prefix}-{i:06d}",
                    amount=Decimal("10.00"),
                    status="PROCESSING",
                )
            )
        await session.commit()
    print(f"seeded {args.count} fund records")


if __name__ == "__main__":
    asyncio.run(main())
