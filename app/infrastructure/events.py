"""事件发布抽象：生产走 RabbitMQ；MQ 不可用降级为日志发布（事件可见、可人工补偿）。

后续 M2 消费者落地后升级为 Publisher Confirm + 发送失败告警。
"""
import json
import logging
from typing import Protocol

import aio_pika

from app.core.config import Settings, get_settings
from app.domain.events import DomainEvent

log = logging.getLogger(__name__)

EXCHANGE_NAME = "aftersale.events"


class EventPublisher(Protocol):
    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None: ...


class LoggingPublisher:
    """降级实现：仅记录事件（无 MQ 环境/连接失败时兜底，事件不丢失可见性）"""

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        log.warning("MQ_UNAVAILABLE event=%s ticket=%s", event.event_type.value, event.ticket_id)


class RabbitMQPublisher:
    def __init__(self, settings: Settings) -> None:
        self._url = settings.rabbitmq_url
        self._conn: aio_pika.abc.AbstractRobustConnection | None = None
        self._channel: aio_pika.abc.AbstractChannel | None = None
        self._exchange: aio_pika.abc.AbstractExchange | None = None

    async def _ensure_exchange(self) -> aio_pika.abc.AbstractExchange:
        if self._conn is None or self._conn.is_closed:
            self._conn = await aio_pika.connect_robust(self._url)
        if self._channel is None or self._channel.is_closed:
            # 显式开启 publisher confirm：broker 未确认时 publish 抛错（禁止误标已发送）
            self._channel = await self._conn.channel(publisher_confirms=True)
        if self._exchange is None:
            self._exchange = await self._channel.declare_exchange(
                EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True
            )
        return self._exchange

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        # 注意：必须发布到 topic exchange（按 routing key 路由），
        # 不能用 default_exchange（按队列名路由，消息会被静默丢弃）。
        # routing_key 覆盖用于直投延迟队列（通知合并等窗口化场景）。
        exchange = await self._ensure_exchange()
        message = aio_pika.Message(
            body=json.dumps(event.to_message(), ensure_ascii=False).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            headers={"trace_id": event.trace_id or event.ticket_id},
        )
        await exchange.publish(message, routing_key=routing_key or event.routing_key)


class FallbackPublisher:
    """（已废弃）历史降级发布器：会吞异常导致"假发送"。

    保留类定义仅为向后兼容；业务代码已全部改为 stage_event + 唯一投递器，
    build_publisher 不再返回该类型。
    """

    def __init__(self, primary: EventPublisher) -> None:
        self._primary = primary
        self._fallback = LoggingPublisher()

    async def publish(self, event: DomainEvent, routing_key: str | None = None) -> None:
        try:
            await self._primary.publish(event, routing_key)
        except Exception:
            log.exception("publish failed, fallback to log event=%s", event.event_type.value)
            await self._fallback.publish(event, routing_key)


def build_publisher(settings: Settings | None = None) -> EventPublisher:
    """应用级发布器（当前仅用于兼容注入；业务事件一律走 outbox 投递器）"""
    return build_raw_publisher(settings)


def build_raw_publisher(settings: Settings | None = None) -> EventPublisher:
    """不带降级的发布器：失败必须抛出（供 outbox 投递器使用，禁止误标已发送）"""
    settings = settings or get_settings()
    if settings.mq_enabled:
        return RabbitMQPublisher(settings)
    return LoggingPublisher()
