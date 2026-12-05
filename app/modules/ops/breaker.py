"""多级熔断开关（docs/03 §7 熔断与降级策略）

等级语义：
  0 正常
  1 预警：仅告警，不改变业务行为
  2 压力上涨：关闭自动赔付 → 风控将所有工单强制人工
  3 紧急熔断：拒绝新工单创建 + 关闭自动赔付

状态存 ops_state 表（多实例一致）；进程内缓存 5 秒避免每请求读库。
"""
import time

from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.metrics import circuit_level
from app.infrastructure.models import OpsStateModel

CIRCUIT_KEY = "circuit_level"
_CACHE_TTL = 5.0
_cache_level: int | None = None
_cache_ts: float = 0.0


class CircuitOpenException(Exception):
    """熔断开启：新工单创建被拒绝（映射 503）"""

    def __init__(self, level: int) -> None:
        super().__init__(f"系统熔断中（等级 {level}），暂不接受新工单")
        self.level = level


async def current_level(session: AsyncSession) -> int:
    global _cache_level, _cache_ts
    now = time.monotonic()
    if _cache_level is not None and now - _cache_ts < _CACHE_TTL:
        circuit_level.set(_cache_level)
        return _cache_level
    row = await session.get(OpsStateModel, CIRCUIT_KEY)
    level = int(row.value) if row else 0
    _cache_level = level
    _cache_ts = now
    circuit_level.set(level)
    return level


async def set_level(session: AsyncSession, level: int) -> int:
    global _cache_level, _cache_ts
    if not 0 <= level <= 3:
        raise ValueError("熔断等级必须为 0-3")
    row = await session.get(OpsStateModel, CIRCUIT_KEY)
    if row is None:
        row = OpsStateModel(key=CIRCUIT_KEY, value=str(level))
        session.add(row)
    else:
        row.value = str(level)
    await session.flush()
    _cache_level = level
    _cache_ts = time.monotonic()
    circuit_level.set(level)
    return level


def clear_cache() -> None:
    """测试用：重置进程内缓存"""
    global _cache_level, _cache_ts
    _cache_level = None
    _cache_ts = 0.0
