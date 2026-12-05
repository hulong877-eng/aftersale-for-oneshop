"""手动触发一轮悬单对账（e2e/演示用）：FUND_FUNDING_TIMEOUT_HOURS=0 时扫描全部 FUNDING 工单

必须走 unit_of_work：业务层只 flush / 开 savepoint，不自己提交；
脚本若直接 `async with SessionLocal()` 不提交，对账结果会在会话关闭时全部回滚
（表现：stats 显示收敛成功，但工单仍是 FUNDING、也没有到账通知）。
"""
import asyncio
import sys

sys.path.insert(0, ".")

from app.core.config import get_settings  # noqa: E402
from app.core.logging import setup_logging  # noqa: E402
from app.infrastructure.db import unit_of_work  # noqa: E402
from app.infrastructure.events import build_publisher  # noqa: E402
from app.modules.fund.client import FundClient  # noqa: E402
from app.modules.fund.reconcile import reconcile_once  # noqa: E402


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.env)
    async with unit_of_work() as session:
        client = FundClient()
        try:
            stats = await reconcile_once(session, build_publisher(settings), client)
            print("RECONCILE_STATS:", stats)
        finally:
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())
