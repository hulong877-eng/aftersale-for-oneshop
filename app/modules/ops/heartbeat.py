"""Worker 心跳：让外部看护进程能判断「消费者是不是还活着」。

worker 每个 cron tick 写一次（TTL 90s）。看护脚本发现心跳过期就说明 worker 已停，
此时它可以独立接管「滞留工单捞回」，不必等 worker 自己恢复。
"""
import logging
from datetime import datetime

from app.core.time import utc_now
from app.infrastructure.redis_store import get_redis_store

log = logging.getLogger(__name__)

KEY = "worker:heartbeat"
TTL_SECONDS = 90


async def touch() -> None:
    try:
        await get_redis_store().put(KEY, utc_now().isoformat(), ex=TTL_SECONDS)
    except Exception as exc:  # 心跳失败不影响主链路
        log.warning("heartbeat write failed: %s", exc)


async def age_seconds() -> float | None:
    """返回心跳距今秒数；None 表示从未写过（或 Redis 不可用）"""
    try:
        raw = await get_redis_store().get(KEY)
    except Exception:
        return None
    if not raw:
        return None
    try:
        seen = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (utc_now() - seen).total_seconds()
