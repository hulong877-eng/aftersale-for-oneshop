"""风控规则运行时配置仓储（docs 高并发章节「规则可配置」）：

- 默认值来自 Settings（首次读取自动落库），可经 API 覆盖阈值/开关，无需发版
- 进程内缓存 10 秒，避免每工单读库；更新即失效
"""
import asyncio
import logging
import random
import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.domain.exceptions import BusinessRuleViolation
from app.infrastructure.models import RiskRuleConfigModel

log = logging.getLogger(__name__)

_CACHE_TTL = 10.0
_cache: dict | None = None
_cache_ts: float = 0.0
_cache_version: str = "0"
_cache_ttl_value: float = _CACHE_TTL
# 击穿防护：进程内单飞锁（按事件循环惰性创建，避免跨 loop 复用的坑）
_rebuild_lock: asyncio.Lock | None = None
_rebuild_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_rebuild_lock() -> asyncio.Lock:
    global _rebuild_lock, _rebuild_lock_loop
    loop = asyncio.get_running_loop()
    if _rebuild_lock is None or _rebuild_lock_loop is not loop:
        _rebuild_lock = asyncio.Lock()
        _rebuild_lock_loop = loop
    return _rebuild_lock
_CONFIG_VERSION_KEY = "config:version:risk"
# 资损红线不可关闭：开关只影响提示/软规则，不影响 PayoutGuard
_IMMUTABLE_ENABLED = {"R2_OVER_PAID", "R3_BLACKLIST"}


def default_rules() -> dict[str, dict]:
    s = get_settings().risk
    return {
        "R1_SINGLE_MAX": {"name": "单笔赔付阈值", "params": {"max_amount": s.single_payout_max}},
        "R2_OVER_PAID": {"name": "赔付不得超过订单实付", "params": {}},
        "R3_BLACKLIST": {"name": "黑名单用户", "params": {}},
        "R4_DAILY_MAX": {"name": "用户当日累计赔付上限", "params": {"daily_max": s.daily_payout_max}},
        "R5_HIGH_FREQ": {
            "name": "短时间高频发起售后",
            "params": {"window_seconds": s.ticket_freq_window_seconds, "max_count": s.ticket_freq_max},
        },
        "R6_LLM_REVIEW": {"name": "LLM 建议人工复核", "params": {}},
    }


class RiskRuleRepository:
    async def get_effective(self, session: AsyncSession) -> dict[str, dict]:
        """code → {name, enabled, params}；默认规则 + DB 覆盖合并（缓存 10s）"""
        global _cache, _cache_ts, _cache_version, _cache_ttl_value
        from app.infrastructure.redis_store import get_redis_store

        try:
            version = await get_redis_store().get(_CONFIG_VERSION_KEY) or "0"
        except Exception:
            version = "0"
        now = time.monotonic()
        if (
            _cache is not None
            and _cache_version == version
            and now - _cache_ts < _cache_ttl_value
        ):
            return _cache
        # 击穿防护：进程内单飞，并发 miss 只让一个请求回源，其余等回填后直接读缓存
        async with _get_rebuild_lock():
            now = time.monotonic()
            if (
                _cache is not None
                and _cache_version == version
                and now - _cache_ts < _cache_ttl_value
            ):
                return _cache
            rules = default_rules()
            rows = list(await session.scalars(select(RiskRuleConfigModel)))
            for row in rows:
                if row.rule_code in rules:
                    rules[row.rule_code]["enabled"] = bool(row.enabled)
                    rules[row.rule_code]["name"] = row.name or rules[row.rule_code]["name"]
                    if row.params:
                        rules[row.rule_code]["params"] = {**rules[row.rule_code]["params"], **row.params}
            _cache = rules
            _cache_ts = now
            _cache_version = version
            _cache_ttl_value = _CACHE_TTL + random.uniform(0, 2.0)  # 雪崩防护：TTL 抖动
            return rules

    async def upsert(
        self,
        session: AsyncSession,
        rule_code: str,
        *,
        enabled: bool | None = None,
        params: dict | None = None,
    ) -> RiskRuleConfigModel:
        defaults = default_rules()
        if rule_code not in defaults:
            raise KeyError(f"未知规则: {rule_code}")
        if rule_code in _IMMUTABLE_ENABLED and enabled is False:
            raise BusinessRuleViolation(f"资损红线 {rule_code} 不允许关闭")
        row = await session.get(RiskRuleConfigModel, rule_code)
        if row is None:
            row = RiskRuleConfigModel(
                rule_code=rule_code,
                name=defaults[rule_code]["name"],
                params={**defaults[rule_code]["params"], **(params or {})},
                enabled=1 if enabled is None else int(enabled),
            )
            session.add(row)
        else:
            if enabled is not None:
                row.enabled = enabled  # bool 直赋（列声明 Mapped[bool]，底层 Integer 存储）
            if params:
                row.params = {**(row.params or {}), **params}
        await session.flush()
        try:
            from app.infrastructure.redis_store import get_redis_store

            await get_redis_store().put(_CONFIG_VERSION_KEY, str(time.time_ns()))
        except Exception:
            log.warning("risk rule config version broadcast failed")
        self.clear_cache()
        return row

    @staticmethod
    def clear_cache() -> None:
        global _cache, _cache_ts, _cache_version, _cache_ttl_value
        _cache = None
        _cache_ts = 0.0
        _cache_version = "0"
        _cache_ttl_value = _CACHE_TTL
