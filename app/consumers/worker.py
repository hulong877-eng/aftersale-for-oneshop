"""消费者 Worker：声明拓扑 + 每队列独立并发池消费（docs/03 §5）

启动（与 API 进程分离）：
    python -m app.consumers.worker

重试机制（docs/03 §5.2「死信治理」）：
- 可重试异常：发布到本队列的延迟队列（x-message-ttl + x-dead-letter 自动回到主队列），
  有限次数（x-retry 消息头），指数退避由延迟队列 TTL 决定；
- 不可恢复异常 / 超过重试上限：reject(requeue=False) → 死信交换 aftersale.dlx → q.dlx 告警排查。
"""
import asyncio
import contextlib
import logging
from contextlib import suppress
from datetime import timedelta
from typing import Any

import aio_pika
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.consumers.handlers import parse_event
from app.consumers.specs import DLX, EXCHANGE, QueueSpec, build_specs
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.time import utc_now
from app.infrastructure.db import SessionLocal, unit_of_work
from app.infrastructure.events import EventPublisher, build_publisher
from app.infrastructure.rate_limit import RedisLock
from app.modules.fund.client import get_fund_client
from app.modules.fund.reconcile import reconcile_once

log = logging.getLogger(__name__)

MAX_RETRY = 3  # 可重试异常最多延迟重试次数
RETRY_DELAY_MS = 5_000  # 延迟队列 TTL（重试退避）


async def drain_tasks(tasks: set[asyncio.Task[Any]]) -> list[BaseException | None]:
    """优雅收尾：等待在途任务全部结束，返回每个任务的结果异常（None=成功）。

    不因单个任务异常中断，保证进程退出前每个任务都走完 ack/nack 闭环。
    """
    if not tasks:
        return []
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return [r if isinstance(r, BaseException) else None for r in results]


async def process_message(
    message: aio_pika.abc.AbstractIncomingMessage,
    spec: QueueSpec,
    exchange: aio_pika.abc.AbstractExchange,
    publisher: EventPublisher,
) -> None:
    """单条消息处理：按队列绑定分发处理器 → 幂等 → 业务 → 提交；异常分类确认/延迟重试/死信"""
    handler = spec.handler_for(message.routing_key or "")
    if handler is None:
        log.error("unexpected routing key %s on queue %s", message.routing_key, spec.name)
        await message.ack()
        return
    event = parse_event(message.body)
    try:
        # MQ 边界：整个消息处理只有这一个提交点（失败由 unit_of_work 回滚）
        async with unit_of_work() as session:
            await handler(session, publisher, event, consumer=spec.name)
            # 幂等标记与业务改动同事务提交：只有真正处理成功才记为已消费
            from app.infrastructure.repositories.event_repo import DedupRepository

            await DedupRepository().mark(session, event.event_id, spec.name)
    except Exception as exc:  # 统一失败分类：重试性由异常自身声明（retryable）
        if not getattr(exc, "retryable", True):
            # 不可恢复（工单不存在/非法状态/领域规则）：确认不重试，避免毒消息循环
            log.warning(
                "unrecoverable event=%s ticket=%s reason=%s",
                event.event_type,
                event.ticket_id,
                getattr(exc, "message", exc),
            )
        else:
            await _retry_or_dlx(message, spec, exchange, exc, event)
            return
    await message.ack()


async def _retry_or_dlx(
    message: aio_pika.abc.AbstractIncomingMessage,
    spec: QueueSpec,
    exchange: aio_pika.abc.AbstractExchange,
    exc: Exception,
    event,
) -> None:
    """统一可重试失败处理：延迟重投（有限次数）→ 超限进死信队列"""
    retry = _retry_count(message)
    if retry >= MAX_RETRY:
        from app.infrastructure.metrics import dead_letter_total

        dead_letter_total.labels(source=spec.name).inc()
        log.error(
            "event rejected to DLX event=%s ticket=%s trace=%s retries=%d err=%s",
            event.event_type, event.ticket_id, event.trace_id, retry, exc,
        )
        await message.reject(requeue=False)  # → aftersale.dlx → q.dlx
        return
    log.warning(
        "event delayed retry=%d/%d event=%s ticket=%s err=%s",
        retry + 1, MAX_RETRY, event.event_type, event.ticket_id, exc,
    )
    await _retry_later(message, spec, exchange, retry + 1)


async def _retry_later(
    message: aio_pika.abc.AbstractIncomingMessage,
    spec: QueueSpec,
    exchange: aio_pika.abc.AbstractExchange,
    next_retry: int,
) -> None:
    """发布到延迟队列：TTL 到期后死信回主队列（x-retry 头累计重试次数）"""
    headers = dict(message.headers or {})
    headers["x-retry"] = next_retry
    await exchange.publish(
        aio_pika.Message(
            body=message.body,
            headers=headers,
            content_type=message.content_type or "application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        ),
        routing_key=spec.delay_routing_key,
    )
    await message.ack()


def _retry_count(message: aio_pika.abc.AbstractIncomingMessage) -> int:
    if not message.headers:
        return 0
    try:
        return int(str(message.headers.get("x-retry", 0)))
    except ValueError:
        return 0


async def _declare_topology(
    channel: aio_pika.abc.AbstractChannel,
) -> aio_pika.abc.AbstractExchange:
    exchange = await channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True)
    dlx = await channel.declare_exchange(DLX, aio_pika.ExchangeType.TOPIC, durable=True)
    # 死信观察队列：告警 + 人工排查
    dlq = await channel.declare_queue("q.dlx", durable=True)
    await dlq.bind(dlx, routing_key="#")
    return exchange


async def _ensure_delay_queue(
    connection: aio_pika.abc.AbstractConnection, spec: QueueSpec, retry_key: str
) -> aio_pika.abc.AbstractQueue:
    """声明延迟重试队列；遇到历史参数不兼容时删除重建（升级自愈）。

    必须在**独立通道**上声明：PRECONDITION_FAILED 会让通道被 broker 关闭，
    若复用消费主通道会连带杀死该队列的消费任务（真实事故：q.notify 整条不消费）。
    """
    args: dict[str, Any] = {
        "x-message-ttl": RETRY_DELAY_MS,
        "x-dead-letter-exchange": EXCHANGE,
        "x-dead-letter-routing-key": retry_key,
    }
    channel = await connection.channel()
    try:
        return await channel.declare_queue(
            spec.delay_queue_name, durable=True, arguments=args
        )
    except aio_pika.exceptions.ChannelPreconditionFailed:
        log.warning(
            "delay queue %s 参数与历史不兼容，删除后重建（仅丢弃在途重试消息）",
            spec.delay_queue_name,
        )
    with suppress(Exception):
        await channel.close()  # 通道已被 broker 关闭，忽略关闭异常
    cleaner = await connection.channel()
    try:
        await cleaner.queue_delete(spec.delay_queue_name)
    finally:
        await cleaner.close()
    fresh = await connection.channel()
    return await fresh.declare_queue(spec.delay_queue_name, durable=True, arguments=args)


async def _run_consumer_spec(
    spec: QueueSpec,
    connection: aio_pika.abc.AbstractConnection,
    channel: aio_pika.abc.AbstractChannel,
    exchange: aio_pika.abc.AbstractExchange,
    publisher: EventPublisher,
    stop: asyncio.Event,
) -> None:
    """每队列独立消费任务：Semaphore 硬封顶并发 + prefetch 配合"""
    await channel.set_qos(prefetch_count=spec.concurrency * 2)
    queue = await channel.declare_queue(
        spec.name,
        durable=True,
        arguments={"x-dead-letter-exchange": DLX},
    )
    for binding in spec.bindings:
        await queue.bind(exchange, routing_key=binding.routing_key)

    # 延迟重试队列：TTL 到期 → 死信回主交换。
    # 死信路由键必须是**与业务路由集合无关的稳定值**（<队列>.retry）：早期用
    # bindings[0].routing_key，业务路由一增删就会变成不兼容参数（PRECONDITION_FAILED），
    # 导致该队列的消费任务整条崩掉、消息静默堆积。
    retry_key = f"{spec.name}.retry"
    delay_queue = await _ensure_delay_queue(connection, spec, retry_key)
    await delay_queue.bind(exchange, routing_key=spec.delay_routing_key)
    # 主队列同时绑定稳定的重试键，保证死信回到本队列（不再依赖业务键）
    await queue.bind(exchange, routing_key=retry_key)

    sem = asyncio.Semaphore(spec.concurrency)
    in_flight: set[asyncio.Task[None]] = set()

    async def wrapped(message: aio_pika.abc.AbstractIncomingMessage) -> None:
        async with sem:
            await process_message(message, spec, exchange, publisher)

    def _discard(task: asyncio.Task[None]) -> None:
        in_flight.discard(task)

    async with queue.iterator() as it:
        async for message in it:
            if stop.is_set():
                break
            task = asyncio.create_task(wrapped(message))
            in_flight.add(task)
            task.add_done_callback(_discard)

    # 优雅收尾：先停拉新，再等在途任务完成（含 ack/nack），避免进程退出时半截处理被 cancel
    if in_flight:
        log.info("draining %d in-flight message(s) on queue %s", len(in_flight), spec.name)
        await drain_tasks(in_flight)


async def _reconcile_job(publisher: EventPublisher) -> None:
    """悬单对账：扫描 FUNDING 超时工单，主动查询资金侧真实状态收敛。

    多实例安全：任务级 Redis 分布式锁（抢不到直接跳过）+ 收敛动作乐观锁。
    """
    locker = RedisLock()
    token = await locker.acquire("cron:reconcile", ttl_seconds=120, strict=True)
    if token is None:
        log.info("reconcile skipped: another instance holds the lock")
        return
    try:
        async with unit_of_work() as session:
            stats = await reconcile_once(session, publisher, get_fund_client())
            if stats["scanned"]:
                log.info("reconcile stats=%s", stats)
    finally:
        await locker.release("cron:reconcile", token)


async def _retry_payouts_job() -> None:
    """发起侧重试（指数退避）：只重发「发起失败」的 INIT 流水，不查资金真实状态。

    与对账任务拆开：对账负责收敛已发出流水，这里负责快速补发没发出去的请求。
    """
    locker = RedisLock()
    token = await locker.acquire("cron:retry_payouts", ttl_seconds=30, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            from app.modules.fund.reconcile import retry_due_payouts

            stats = await retry_due_payouts(session, get_fund_client())
            if stats.get("due"):
                log.info("retry_payouts stats=%s", stats)
    finally:
        await locker.release("cron:retry_payouts", token)


async def _escalation_job(publisher: EventPublisher) -> None:
    """超时工单升级专家（防工单饿死）：任务级分布式锁防多实例重复执行"""
    locker = RedisLock()
    token = await locker.acquire("cron:escalation", ttl_seconds=60, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            from app.modules.ops import heartbeat
            from app.modules.ops.escalation import (
                escalate_timeouts,
                rescue_stuck_new_tickets,
                rescue_stuck_processing_tickets,
            )

            await heartbeat.touch()  # 心跳：外部看护据此判断消费者是否存活
            try:
                n = await escalate_timeouts(session, publisher)
                if n:
                    log.info("timeout escalated %s tickets", n)
            except Exception:
                log.exception("escalation job failed")
            # INIT 滞留看门狗：核验事件丢失时把工单救回来（重投 → 上限后转人工）
            try:
                stats = await rescue_stuck_new_tickets(session, publisher)
                if any(stats.values()):
                    log.warning("stuck INIT rescued: %s", stats)
            except Exception:
                log.exception("init rescue job failed")
            # PROCESSING 滞留（分诊/Agent 消费端崩溃）+ 超时 RUNNING 的 Agent 运行
            try:
                stats = await rescue_stuck_processing_tickets(session, publisher)
                if any(stats.values()):
                    log.warning("stuck PROCESSING rescued: %s", stats)
            except Exception:
                log.exception("processing rescue job failed")
    finally:
        await locker.release("cron:escalation", token)


async def _retention_job() -> None:
    """数据保留：清理已投递 outbox / 已结束运行的 Agent 步骤（审计日志永不清理）"""
    locker = RedisLock()
    token = await locker.acquire("cron:retention", ttl_seconds=120, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            from app.modules.ops.retention import purge_old_records

            try:
                stats = await purge_old_records(session)
                if any(stats.values()):
                    log.info("retention purge done: %s", stats)
            except Exception:
                log.exception("retention job failed")
    finally:
        await locker.release("cron:retention", token)


async def _outbox_job() -> None:
    """唯一投递器：扫描未投递事件，用 raw publisher 发送（失败必须抛，成功才置 sent_at）。

    多实例安全：Redis 锁（抢不到跳过），避免多实例重复全表扫描。
    """
    from sqlalchemy import func, select

    from app.domain.enums import LifecycleStatus
    from app.infrastructure.events import build_raw_publisher
    from app.infrastructure.metrics import init_stuck_total, outbox_pending
    from app.infrastructure.models import TicketModel
    from app.infrastructure.outbox import deliver_pending

    settings = get_settings()
    if not settings.mq_enabled:
        return  # 无 MQ 环境：不投递、不置 sent_at（避免"没发"被标成"已发"）
    locker = RedisLock()
    token = await locker.acquire("cron:outbox", ttl_seconds=25, strict=True)
    if token is None:
        return
    raw_publisher = build_raw_publisher()
    try:
        async with unit_of_work() as session:
            sent, pending, dead = await deliver_pending(session, raw_publisher)
            outbox_pending.set(pending)
            from app.infrastructure.metrics import outbox_dead_total

            outbox_dead_total.set(dead)
            if sent:
                log.info("outbox delivered %s events (pending=%s dead=%s)", sent, pending, dead)
            # 卡 INIT 观测（未进入核验的历史遗留/异常工单）
            stuck = int(
                (
                    await session.scalar(
                        select(func.count()).where(
                            TicketModel.lifecycle == LifecycleStatus.NEW.value,
                            TicketModel.created_at
                            < (utc_now() - timedelta(minutes=5)).replace(tzinfo=None),
                        )
                    )
                )
                or 0
            )
            init_stuck_total.set(stuck)
    finally:
        await locker.release("cron:outbox", token)


async def _backlog_job() -> None:
    """待复核积压指标校正：以 DB 计数为准（唯一来源，不做 inc/dec 推导）"""
    from sqlalchemy import func, select

    from app.domain.enums import LifecycleStatus, QueueStatus
    from app.infrastructure.metrics import pending_review_backlog
    from app.infrastructure.models import TicketModel

    locker = RedisLock()
    token = await locker.acquire("cron:backlog", ttl_seconds=20, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            count = int(
                (
                    await session.scalar(
                        select(func.count()).where(
                            TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
                            TicketModel.queue.in_(
                                (QueueStatus.CS.value, QueueStatus.EXPERT.value)
                            ),
                        )
                    )
                )
                or 0
            )
        pending_review_backlog.set(count)
    finally:
        await locker.release("cron:backlog", token)


async def _notify_sweep_job() -> None:
    """通知清扫：重发窗口合并中丢失排定/失败待重试的通知（弱一致兜底）"""
    from app.modules.notify.service import NotifyService

    locker = RedisLock()
    token = await locker.acquire("cron:notify_sweep", ttl_seconds=50, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            try:
                n = await NotifyService(
                    session, None, None, session_factory=SessionLocal
                ).sweep_pending(session)
                if n:
                    log.info("notify sweep resent %s groups", n)
            except Exception:
                log.exception("notify sweep job failed")
    finally:
        await locker.release("cron:notify_sweep", token)


async def _archive_job() -> None:
    """冷热归档：已关闭老工单打 archived_at（热查询过滤，docs 高并发章节冷热分离）"""
    locker = RedisLock()
    token = await locker.acquire("cron:archive", ttl_seconds=300, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            from app.modules.ops.archive import archive_closed_tickets

            try:
                n = await archive_closed_tickets(session)
                if n:
                    log.info("archived %s closed tickets", n)
            except Exception:
                log.exception("archive job failed")
    finally:
        await locker.release("cron:archive", token)


async def _eval_job() -> None:
    """LLM 评估报告：滚动 24h 一致率/转人工率/错判数（docs 模块9 样本回流评估）"""
    locker = RedisLock()
    token = await locker.acquire("cron:eval", ttl_seconds=300, strict=True)
    if token is None:
        return
    try:
        async with unit_of_work() as session:
            from app.modules.ops.eval_report import build_eval_report

            try:
                row = await build_eval_report(session)
                if row:
                    log.info(
                        "eval report updated: judged=%s agree=%.2f%% transfer=%.2f%% misjudge=%s",
                        row.judged_total,
                        float(row.agree_rate or 0) * 100,
                        float(row.transfer_total / row.judged_total if row.judged_total else 0) * 100,
                        row.misjudge_total,
                    )
            except Exception:
                log.exception("eval job failed")
    finally:
        await locker.release("cron:eval", token)


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.env)
    publisher = build_publisher(settings)

    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = await connection.channel()
    exchange = await _declare_topology(channel)    # 悬单对账调度（多实例安全：收敛走工单乐观锁）+ 超时工单升级
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        _reconcile_job,
        "interval",
        seconds=settings.fund.reconcile_interval_seconds,
        args=[publisher],
        id="fund_reconcile",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _retry_payouts_job,
        "interval",
        seconds=10,  # 略大于退避基数 5s：到期 INIT 流水尽快补发，不等对账 300s
        id="retry_payouts",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _escalation_job,
        "interval",
        seconds=60,
        args=[publisher],
        id="timeout_escalation",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _outbox_job,
        "interval",
        seconds=5,  # 唯一投递器：短周期保证受理后事件尽快被消费
        id="outbox_deliver",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _retention_job,
        "interval",
        hours=1,  # 只清已投递事件与已结束运行的步骤；审计日志不动
        id="data_retention",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _backlog_job,
        "interval",
        seconds=30,
        id="backlog_recalc",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _notify_sweep_job,
        "interval",
        seconds=60,
        id="notify_sweep",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _archive_job,
        "interval",
        seconds=86400,  # 每天一次
        id="cold_archive",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _eval_job,
        "interval",
        seconds=3600,  # 每小时一次
        id="llm_eval",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()

    stop = asyncio.Event()
    specs = build_specs()
    tasks = []

    def _report_task_result(task: asyncio.Task) -> None:
        """消费任务异常兜底：任务静默死亡会导致消息堆积不消费，必须大声告警"""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("consumer task crashed: %r", exc, exc_info=exc)

    for spec in specs:
        task = asyncio.create_task(_run_consumer_spec(spec, connection, channel, exchange, publisher, stop))
        task.add_done_callback(_report_task_result)
        tasks.append(task)
    log.info("consumer worker started, queues=%s", [s.name for s in specs])
    try:
        await asyncio.Future()  # 常驻运行
    finally:
        stop.set()
        scheduler.shutdown(wait=False)
        for task in tasks:
            task.cancel()
        await connection.close()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
