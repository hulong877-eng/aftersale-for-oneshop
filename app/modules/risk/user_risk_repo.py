"""用户风险画像仓储：DB 为强一致基准 + Redis 画像缓存（docs/03 §6 落地）

- 画像缓存 `risk:{buyer_id}`：Cache Aside，TTL 300s，更新即失效（DB 强一致兜底）
- 当日赔付计数直接写 DB：单商户售后为低频业务，`user_risk` 单行热点写不构成瓶颈，
  不做 Redis 计数旁路（避免为不存在的压力引入最终一致复杂度）。
- Redis 不可用时缓存降级为直读 DB。
"""
import json
import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import RiskLevel
from app.infrastructure.models import UserRiskModel
from app.infrastructure.redis_store import RedisStore, get_redis_store

log = logging.getLogger(__name__)

_CACHE_TTL = 300


class UserRiskRepository:
    def __init__(self, store: RedisStore | None = None) -> None:
        self._store = store or get_redis_store()

    # ---------- 基础 ----------

    async def get(self, session: AsyncSession, buyer_id: str) -> UserRiskModel | None:
        return await session.get(UserRiskModel, buyer_id)

    async def get_or_create(self, session: AsyncSession, buyer_id: str) -> UserRiskModel:
        risk = await self.get(session, buyer_id)
        if risk is None:
            risk = UserRiskModel(buyer_id=buyer_id, risk_level=RiskLevel.LOW.value, tags=[])
            session.add(risk)
            await session.flush()
        return risk

    # ---------- 画像缓存（Cache Aside） ----------

    async def get_profile(self, session: AsyncSession, buyer_id: str) -> dict:
        """读路径：缓存命中直接返回；miss 回库并回填"""
        try:
            cached = await self._store.get(f"risk:{buyer_id}")
            if cached:
                return json.loads(cached)
        except Exception as exc:
            log.debug("risk cache read degraded: %s", exc)
        row = await self.get(session, buyer_id)
        profile = {
            "buyer_id": buyer_id,
            "risk_level": row.risk_level if row else RiskLevel.LOW.value,
            "tags": row.tags if row else [],
            "total_appeal_count": row.total_appeal_count if row else 0,
            "total_payout": str(row.total_payout or 0) if row else "0",
            "today_payout": str(row.today_payout or 0) if row else "0",
            "remark": row.remark if row else None,
        }
        try:
            await self._store.put(f"risk:{buyer_id}", json.dumps(profile, ensure_ascii=False), ex=_CACHE_TTL)
        except Exception as exc:
            log.debug("risk cache write degraded: %s", exc)
        return profile

    async def _invalidate_cache(self, buyer_id: str) -> None:
        try:
            await self._store.delete(f"risk:{buyer_id}")
        except Exception as exc:
            log.debug("risk cache invalidate degraded: %s", exc)

    # ---------- 画像更新（写路径：DB 更新 + 缓存失效） ----------

    async def update_stats(
        self,
        session: AsyncSession,
        buyer_id: str,
        *,
        risk_level: RiskLevel | None = None,
        tags: list[str] | None = None,
        total_appeal_count: int | None = None,
        total_payout: float | None = None,
        today_payout: float | None = None,
        remark: str | None = None,
    ) -> UserRiskModel:
        risk = await self.get_or_create(session, buyer_id)
        # 风险等级只升不降（除非显式豁免，由 mark 接口处理）
        if risk_level is not None and _rank(risk_level) > _rank(RiskLevel(risk.risk_level)):
            risk.risk_level = risk_level.value
        if tags:
            merged = set(risk.tags or [])
            merged.update(tags)
            risk.tags = sorted(merged)
        if total_appeal_count is not None:
            risk.total_appeal_count = total_appeal_count
        if total_payout is not None:
            risk.total_payout = Decimal(str(total_payout))
        if today_payout is not None:
            risk.today_payout = Decimal(str(today_payout))
        if remark is not None:
            risk.remark = remark
        await session.flush()
        await self._invalidate_cache(buyer_id)
        return risk


def _rank(level: RiskLevel) -> int:
    return {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2, RiskLevel.BLOCK: 3}[level]
