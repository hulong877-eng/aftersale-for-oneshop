"""trace_id 透传与死信指标：事件序列化往返 + 指标存在性。"""
import json

from app.consumers.handlers import parse_event
from app.domain.enums import EventType
from app.domain.events import DomainEvent
from app.infrastructure.metrics import dead_letter_total


def test_to_message_includes_trace_id() -> None:
    e = DomainEvent(EventType.TICKET_APPROVED, "AS1", trace_id="trace-abc")
    assert e.to_message()["trace_id"] == "trace-abc"


def test_trace_id_falls_back_to_ticket_id() -> None:
    e = DomainEvent(EventType.TICKET_APPROVED, "AS1")
    assert e.to_message()["trace_id"] == "AS1"


def test_parse_event_roundtrip_trace_id() -> None:
    e = DomainEvent(EventType.TICKET_APPROVED, "AS2", trace_id="trace-xyz", payload={"k": "v"})
    parsed = parse_event(json.dumps(e.to_message()).encode())
    assert parsed.trace_id == "trace-xyz"
    assert parsed.ticket_id == "AS2"
    assert parsed.payload == {"k": "v"}


def test_dead_letter_metric_registered() -> None:
    # Counter 已注册：能按 label 取值不抛异常即可
    dead_letter_total.labels(source="test").inc()
