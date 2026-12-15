"""分诊路由配置：阈值/权重/高危词/模式（enforce|shadow），默认值来自代码，可 DB 覆盖"""

import asyncio
import logging
import random
import time

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infrastructure.models import RouteConfigModel

log = logging.getLogger(__name__)

_CACHE_TTL = 10.0
_cache: dict | None = None
_cache_ts: float = 0.0
_cache_version: str = "0"
_cache_ttl_value: float = _CACHE_TTL
_rebuild_lock: asyncio.Lock | None = None
_rebuild_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_rebuild_lock() -> asyncio.Lock:
    global _rebuild_lock, _rebuild_lock_loop
    loop = asyncio.get_running_loop()
    if _rebuild_lock is None or _rebuild_lock_loop is not loop:
        _rebuild_lock = asyncio.Lock()
        _rebuild_lock_loop = loop
    return _rebuild_lock
_CONFIG_VERSION_KEY = "config:version:route"


def default_params() -> dict:
    s = get_settings()
    return {
        "mode": s.route_mode,  # enforce：按路由执行；shadow：只记录路由，仍走旧 LLM 单步
        "thresholds": {"complex_score": 6, "simple_score": 2},
        "weights": {
            "claim_complaint": 3,  # 投诉类诉求
            "evidence_multi": 2,  # 多类证据（图+聊天+视频）
            "history_risk": 4,  # 申诉/薅羊毛/历史错判标签
            "order_anomaly": 3,  # 履约异常（如已支付超 72h 未发货）
            "cross_order": 3,  # 同买家 7 天内多订单索赔
            "faq_hit": -6,  # 知识库/FAQ 精确命中 → 拉向简单
        },
        "hard_complex": {
            "amount_over": float(s.risk.single_payout_max),  # 大额硬闸（直接进 Agent）
            "risk_keywords": [
                "假货", "欺诈", "威胁", "起诉", "律师", "12315",
                "曝光", "媒体", "投诉平台", "报警",
            ],
        },
        "faq_keywords": ["发货时间", "什么时候发货", "发票", "怎么退货", "退款多久"],
        "cross_order_days": 7,
        "cross_order_min": 3,
    }


class RouteConfigRepository:
    async def get(self, session: AsyncSession) -> dict:
        global _cache, _cache_ts, _cache_version, _cache_ttl_value
        from app.infrastructure.redis_store import get_redis_store

        try:
            version = await get_redis_store().get(_CONFIG_VERSION_KEY) or "0"
        except Exception:
            version = "0"  # Redis 故障：退回进程内 TTL，不阻断主链路
        now = time.monotonic()
        if (
            _cache is not None
            and _cache_version == version
            and now - _cache_ts < _cache_ttl_value
        ):
            return _cache
        # 击穿防护：进程内单飞，并发 miss 只让一个请求回源
        async with _get_rebuild_lock():
            now = time.monotonic()
            if (
                _cache is not None
                and _cache_version == version
                and now - _cache_ts < _cache_ttl_value
            ):
                return _cache
            params = default_params()
            row = await session.get(RouteConfigModel, "route")
            if row and row.params:
                params = {**params, **row.params}
            _cache = params
            _cache_ts = now
            _cache_version = version
            _cache_ttl_value = _CACHE_TTL + random.uniform(0, 2.0)  # 雪崩防护：TTL 抖动
            return params

    async def upsert(self, session: AsyncSession, params: dict) -> dict:
        row = await session.get(RouteConfigModel, "route")
        if row is None:
            row = RouteConfigModel(key="route", params=params)
            session.add(row)
        else:
            row.params = {**(row.params or {}), **params}
        await session.flush()
        try:
            from app.infrastructure.redis_store import get_redis_store

            await get_redis_store().put(_CONFIG_VERSION_KEY, str(time.time_ns()))
        except Exception:
            log.warning("route config version broadcast failed")
        self.clear_cache()
        return row.params or {}

    @staticmethod
    def clear_cache() -> None:
        global _cache, _cache_ts, _cache_version, _cache_ttl_value
        _cache = None
        _cache_ts = 0.0
        _cache_version = "0"
        _cache_ttl_value = _CACHE_TTL
