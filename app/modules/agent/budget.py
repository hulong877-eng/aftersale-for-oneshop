"""Agent 成本护栏（D 步）：熔断联动 + 当日调用配额 + 单轮预算。

三层刹车，任一层触发都不抛错，而是把工单收敛成「建议人工」：
1. 熔断级别 ≥ 2（预警/停自动）时不烧模型；
2. 全局当日 Agent 调用配额（防单点故障时无限重试把费用打爆）；
3. 单轮预算（步数/工具调用数/截止时间）由循环本身检查（见 loop）。
"""
import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import LLMSettings, get_settings
from app.domain.ticket.ticket import Ticket
from app.infrastructure.redis_store import RedisStore, get_redis_store

log = logging.getLogger(__name__)


class AgentBudget:
    def __init__(
        self,
        session: AsyncSession,
        settings: LLMSettings | None = None,
        store: RedisStore | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or get_settings().llm
        self._store = store

    @property
    def store(self) -> RedisStore:
        if self._store is None:
            self._store = get_redis_store()
        return self._store

    @staticmethod
    def _today_key() -> str:
        return f"agent:calls:{datetime.now(UTC).strftime('%Y%m%d')}"

    async def skip_reason(self, ticket: Ticket) -> str | None:
        """返回跳过 Agent 的原因；None 表示可以调用模型。"""
        from app.modules.ops.breaker import current_level

        level = await current_level(self.session)
        if level >= 2:
            return f"熔断级别 {level}：暂停 Agent 取证，直接转人工"

        cap = int(getattr(self.settings, "agent_daily_call_cap", 0) or 0)
        if cap > 0:
            try:
                used = await self.store.hget(self._today_key(), "calls")
                if int(float(used or 0)) >= cap:
                    return f"当日 Agent 调用已达上限 {cap}，转人工"
            except Exception as exc:  # 计数不可用时不阻塞主链路（与限流降级一致）
                log.warning("agent budget counter degraded: %s", exc)
        return None

    async def consume(self) -> None:
        """记一次调用（失败不影响主流程）"""
        try:
            await self.store.hincrbyfloat(self._today_key(), "calls", 1.0)
        except Exception as exc:
            log.warning("agent budget consume failed: %s", exc)

    @property
    def max_steps(self) -> int:
        return int(getattr(self.settings, "agent_max_steps", 4) or 4)

    @property
    def max_tool_calls(self) -> int:
        return int(getattr(self.settings, "agent_max_tool_calls", 6) or 6)

    @property
    def deadline_seconds(self) -> int:
        return int(getattr(self.settings, "agent_run_deadline_seconds", 30) or 30)
