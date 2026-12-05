"""队列规格与事件契约：**单一声明源**（EventType → 消费者队列 → 处理器 / 通知模板）

关键约束：
- 同一事件可 fanout 到多个队列，各队列处理器不同（如 ticket.approved → 资金 + 通知），
  因此处理器按「队列」绑定，而不是按事件类型；
- `EVENT_ROUTES` 是唯一真相：specs 由它生成、启动时校验（每个事件必须有消费者、
  q.notify 的事件必须有通知模板），杜绝"声明了事件但没人消费"的空头支票。
"""
from collections.abc import Callable
from dataclasses import dataclass

from app.consumers.handlers import (
    handle_agent_dispatched,
    handle_ai_judged,
    handle_fund_callback,
    handle_legacy_judge,
    handle_notify,
    handle_ticket_approved,
    handle_ticket_created,
    handle_triage,
)
from app.core.config import get_settings
from app.domain.enums import EventType

_PREFIX = get_settings().mq_prefix
EXCHANGE = f"{_PREFIX}aftersale.events"
DLX = f"{_PREFIX}aftersale.dlx"

Handler = Callable


@dataclass(frozen=True)
class Binding:
    routing_key: str
    handler: Handler


@dataclass(frozen=True)
class QueueSpec:
    name: str
    bindings: tuple[Binding, ...]
    concurrency: int

    @property
    def delay_queue_name(self) -> str:
        return f"{self.name}.delay"

    @property
    def delay_routing_key(self) -> str:
        return f"delay.{self.name}"

    def handler_for(self, routing_key: str) -> Handler | None:
        for b in self.bindings:
            if b.routing_key == routing_key:
                return b.handler
        return None


# 队列 → 统一处理器（每个队列语义单一：校验/分诊/取证/裁决/风控/资金/回调/通知）
QUEUE_HANDLERS: dict[str, Handler] = {
    "q.info_verify": handle_ticket_created,
    "q.triage": handle_triage,
    "q.agent_complex": handle_agent_dispatched,
    "q.ai_judge": handle_legacy_judge,  # shadow 模式专用（enforce 下不建）
    "q.risk_eval": handle_ai_judged,
    "q.fund_exec": handle_ticket_approved,
    "q.fund_callback": handle_fund_callback,
    "q.notify": handle_notify,
}

QUEUE_CONCURRENCY: dict[str, int] = {
    "q.info_verify": 4,
    "q.triage": 4,  # 纯规则分诊：零 LLM、零外部调用
    "q.agent_complex": 2,  # 复杂纠纷单：低频高价值，独立队列不占主链路
    "q.ai_judge": 4,
    "q.risk_eval": 4,
    "q.fund_exec": 4,
    "q.fund_callback": 8,  # 回调洪峰
    "q.notify": 2,  # 弱一致通知
}

# 事件契约：唯一声明源（新增事件必须在此登记 + 提供消费者/模板）
EVENT_ROUTES: dict[EventType, tuple[str, ...]] = {
    EventType.TICKET_CREATED: ("q.info_verify",),
    EventType.INFO_VERIFY_SUCCESS: ("q.triage",),
    EventType.EVIDENCE_RESUBMITTED: ("q.triage", "q.notify"),
    EventType.INFO_VERIFY_FAILED: ("q.notify",),
    EventType.AI_JUDGE_FINISHED: ("q.risk_eval",),
    EventType.TICKET_AGENT_DISPATCHED: ("q.agent_complex",),
    EventType.TICKET_LEGACY_JUDGE: ("q.ai_judge",),
    EventType.TICKET_PENDING_REVIEW: ("q.notify",),
    EventType.TICKET_APPROVED: ("q.fund_exec", "q.notify"),
    EventType.TICKET_RETURN_RECEIVED: ("q.notify",),
    EventType.TICKET_REJECTED: ("q.notify",),
    EventType.TICKET_APPEALED: ("q.notify",),
    EventType.FUND_CALLBACK_RECEIVED: ("q.fund_callback", "q.notify"),
    EventType.TICKET_TIMEOUT_ESCALATED: ("q.notify",),
}


def build_specs() -> list[QueueSpec]:
    """由事件契约生成队列规格；enforce 模式下不建 shadow 专用队列"""
    settings = get_settings()
    specs: list[QueueSpec] = []
    for queue, handler in QUEUE_HANDLERS.items():
        if queue == "q.ai_judge" and settings.route_mode == "enforce":
            continue  # 只有 shadow 灰度需要旧 LLM 单步消费者
        routing_keys = tuple(
            e.value for e, queues in EVENT_ROUTES.items() if queue in queues
        )
        if not routing_keys:
            continue
        specs.append(
            QueueSpec(
                name=f"{_PREFIX}{queue}",
                bindings=tuple(Binding(rk, handler) for rk in routing_keys),
                concurrency=QUEUE_CONCURRENCY[queue],
            )
        )
    return specs


def validate_event_contracts() -> None:
    """启动自检：杜绝「声明了事件但没人消费」/「路由到未知队列」/「通知无模板」"""
    from app.modules.notify.service import template_event_types

    problems: list[str] = []
    for event in EventType:
        queues = EVENT_ROUTES.get(event)
        if not queues:
            problems.append(f"{event.value} 未登记消费者")
            continue
        for queue in queues:
            if queue not in QUEUE_HANDLERS:
                problems.append(f"{event.value} 路由到未知队列 {queue}")
    notify_events = {e for e, qs in EVENT_ROUTES.items() if "q.notify" in qs}
    missing = notify_events - template_event_types()
    if missing:
        problems.append(f"通知事件缺模板: {sorted(e.value for e in missing)}")
    if problems:
        raise RuntimeError("事件契约不一致：" + "；".join(problems))
