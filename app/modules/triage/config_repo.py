"""分诊路由配置：阈值/权重/高危词/模式（enforce|shadow），默认值来自代码，可 DB 覆盖"""

import logging
import time

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infrastructure.models import RouteConfigModel

log = logging.getLogger(__name__)

_CACHE_TTL = 10.0
_cache: dict | None = None
_cache_ts: float = 0.0
_cache_version: str = "0"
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
        global _cache, _cache_ts, _cache_version
        from app.infrastructure.redis_store import get_redis_store

        try:
            version = await get_redis_store().get(_CONFIG_VERSION_KEY) or "0"
        except Exception:
            version = "0"  # Redis 故障：退回进程内 TTL，不阻断主链路
        now = time.monotonic()
        if (
            _cache is not None
            and _cache_version == version
            and now - _cache_ts < _CACHE_TTL
        ):
            return _cache
        params = default_params()
        row = await session.get(RouteConfigModel, "route")
        if row and row.params:
            params = {**params, **row.params}
        _cache = params
        _cache_ts = now
        _cache_version = version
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
        global _cache, _cache_ts, _cache_version
        _cache = None
        _cache_ts = 0.0
        _cache_version = "0"
