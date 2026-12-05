"""外部看护进程：worker 挂了也能把滞留工单捞回来。

为什么需要它：INIT/PROCESSING 看门狗本身跑在 worker 的 cron 里——worker 全挂时
没人救（虽然恢复后会补，但中间可能停很久）。这个脚本独立运行，负责：
  1. 检查 worker 心跳，过期就打 ERROR（可接告警）；
  2. 独立执行三条滞留兜底（INIT / PROCESSING / 超时 Agent 运行）。

用法：
    python scripts/watchdog.py --once      # 跑一轮（适合 cron / CI）
    python scripts/watchdog.py --loop 60   # 常驻，每 60 秒一轮
"""
import argparse
import asyncio
import logging
import sys

sys.path.insert(0, ".")

from app.infrastructure.db import unit_of_work
from app.modules.ops import heartbeat
from app.modules.ops.escalation import (
    rescue_stuck_new_tickets,
    rescue_stuck_processing_tickets,
)

log = logging.getLogger("watchdog")

HEARTBEAT_STALE_SECONDS = 180


class _NoopPublisher:
    """看护进程只发事件（走 outbox），不需要直连 MQ"""

    async def publish(self, event, routing_key: str | None = None) -> None:
        return None


async def run_once() -> int:
    age = await heartbeat.age_seconds()
    if age is None:
        log.error("worker 心跳缺失：消费者可能从未启动（或 Redis 不可用）")
    elif age > HEARTBEAT_STALE_SECONDS:
        log.error("worker 心跳已过期 %.0fs（阈值 %ds）：消费者可能已停", age, HEARTBEAT_STALE_SECONDS)
    else:
        log.info("worker 心跳正常（%.0fs）", age)

    total = {"redelivered": 0, "escalated": 0, "skipped": 0, "stale_runs": 0}
    async with unit_of_work() as session:
        for fn in (rescue_stuck_new_tickets, rescue_stuck_processing_tickets):
            try:
                stats = await fn(session, _NoopPublisher())
            except Exception:
                log.exception("rescue failed: %s", fn.__name__)
                continue
            for k, v in stats.items():
                if k in total:
                    total[k] += v
    if any(total.values()):
        log.warning("watchdog 捞回：%s", total)
    else:
        log.info("watchdog：无滞留工单")
    return sum(total.values())


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="只跑一轮")
    parser.add_argument("--loop", type=int, default=0, help="常驻模式，间隔秒数")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.loop:
        while True:
            try:
                await run_once()
            except Exception:
                log.exception("watchdog round failed")
            await asyncio.sleep(max(10, args.loop))
    else:
        await run_once()


if __name__ == "__main__":
    asyncio.run(main())
