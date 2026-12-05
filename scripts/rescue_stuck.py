"""运维工具：手动跑 N 轮 INIT 滞留看门狗（重投 → 上限后转人工）。

用法：
    python scripts/rescue_stuck.py            # 默认 4 轮（正好走完「3 次重投 + 1 次转人工」）
    python scripts/rescue_stuck.py -n 6       # 多跑几轮

生产里这个逻辑由 worker 的定时任务调用（见 app/consumers/worker.py 的 escalation job），
这里用于「线上已卡住的存量工单」一次性捞回。
"""
import argparse
import asyncio
import sys

sys.path.insert(0, ".")

from app.infrastructure.db import unit_of_work
from app.modules.ops.escalation import INIT_REDISPATCH_LIMIT, rescue_stuck_new_tickets


class _NoopPublisher:
    async def publish(self, event, routing_key: str | None = None) -> None:
        return None


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", type=int, default=INIT_REDISPATCH_LIMIT + 1)
    parser.add_argument("--minutes", type=int, default=10, help="判定滞留的时间阈值")
    args = parser.parse_args()

    total = {"redelivered": 0, "escalated": 0, "skipped": 0}
    for i in range(args.n):
        async with unit_of_work() as session:
            stats = await rescue_stuck_new_tickets(
                session, _NoopPublisher(), older_than_minutes=args.minutes
            )
        for k in total:
            total[k] += stats.get(k, 0)
        print(f"round {i + 1}: {stats}")
        if not any(stats.values()):
            break
    print(f"合计: {total}")


if __name__ == "__main__":
    asyncio.run(main())
