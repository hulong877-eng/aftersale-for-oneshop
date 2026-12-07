"""领域事件定义：每条事件携带业务唯一 event_id，消费端据此幂等（docs/03 §5.2）"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import uuid4

from app.core.time import utc_now
from app.domain.enums import EventType


def _utcnow() -> datetime:
    return utc_now()


@dataclass(slots=True)
class DomainEvent:
    event_type: EventType
    ticket_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: uuid4().hex)
    occurred_at: datetime = field(default_factory=_utcnow)
    trace_id: str | None = None  # 全链路关联号（工单 trace_id），贯穿 API→MQ→Worker→LLM

    @property
    def routing_key(self) -> str:
        return self.event_type.value

    def to_message(self) -> dict[str, Any]:
        """MQ 消息体：occurred_at 用于晚到消息保护（事件时间 < 工单 updated_at → 丢弃）"""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type.value,
            "ticket_id": self.ticket_id,
            "trace_id": self.trace_id or self.ticket_id,
            "payload": self.payload,
            "occurred_at": self.occurred_at.isoformat(),
        }
