"""悬单对账任务（docs/03 模块7）：定时扫描 + 主动查询资金侧真实状态收敛。

多实例并发安全：收敛动作统一走工单乐观锁（repo.persist），
同一工单被多实例同时扫描时，先成功者提交、其余抛 OptimisticLockException 跳过，
因此无需额外分布式锁/分片即可安全收敛（单商户售后为低频业务，单实例足够）。
"""
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now_naive
from app.domain.actor import SYSTEM
from app.domain.enums import (
    EventType,
    LifecycleStatus,
    OperatorRole,
    TicketFundStatus,
    TicketStatus,
)
from app.domain.events import DomainEvent
from app.domain.exceptions import OptimisticLockException
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import FundRecordModel, TicketModel
from app.infrastructure.outbox import stage_event
from app.modules.fund.client import FundClient
from app.modules.fund.service import FundService, backoff_delay

log = logging.getLogger(__name__)


async def reconcile_once(
    session: AsyncSession,
    publisher: EventPublisher,
    fund_client: FundClient,
) -> dict:
    """一轮对账：FUNDING 超时悬单 + FUND_FAILED 悬单 → 查资金真实状态 → 收敛/重试/关闭

    覆盖两类死单：
    - FUNDING 超时（回调丢失）：主动查询收敛；
    - FUND_FAILED（出款失败）：资金侧成功则补成功；仍失败且未超重试上限则幂等重发。
    """
    settings = get_settings().fund
    deadline = datetime.now(UTC) - timedelta(hours=settings.funding_timeout_hours)
    deadline_naive = deadline.replace(tzinfo=None)
    max_retry = settings.payout_max_retry

    rows = list(
        (
            await session.scalars(
                select(TicketModel)
                .where(
                    TicketModel.lifecycle == LifecycleStatus.EXECUTING.value,
                    TicketModel.fund_state.in_(
                        (TicketFundStatus.PENDING.value, TicketFundStatus.FAILED.value)
                    ),
                    TicketModel.updated_at < deadline_naive,
                )
                .order_by(TicketModel.ticket_id)
                .limit(settings.reconcile_batch_size)
            )
        ).all()
    )

    stats: dict = {
        "scanned": len(rows),
        "resolved_success": 0,
        "resolved_failed": 0,
        "requeued": 0,
        "manual": 0,
        "skipped": 0,
        "skip_reasons": {},
    }

    def _skip(reason: str) -> None:
        stats["skipped"] += 1
        stats["skip_reasons"][reason] = stats["skip_reasons"].get(reason, 0) + 1
    svc = FundService(session, publisher, fund_client)
    for ticket_model in rows:
        fund = await session.scalar(
            select(FundRecordModel)
            .where(FundRecordModel.ticket_id == ticket_model.ticket_id)
            .order_by(FundRecordModel.created_at.desc())
        )
        if fund is None:
            if ticket_model.fund_state == TicketFundStatus.PENDING.value:
                # FUNDING 无流水：approved 事件未消费（历史丢事件/积压）→ 直接补偿执行（幂等）
                # 不重发事件：避免事件驱动下每轮对账生成新 event_id 导致无限堆积
                await svc.exec_payout(
                    DomainEvent(
                        EventType.TICKET_APPROVED,
                        ticket_model.ticket_id,
                        payload={"recovery": True, "amount": str(ticket_model.approve_amount)},
                    )
                )
                stats["requeued"] += 1
            else:
                _skip("no_fund_record")
            continue
        savepoint = None
        try:
            # 逐单 SAVEPOINT：失败/乐观锁冲突只回滚这一单，不回滚整轮对账
            savepoint = await session.begin_nested()
            if ticket_model.fund_state == TicketFundStatus.FAILED.value:
                # 悬单：资金侧已成功 → 直接收敛为终态（无需先转 FUNDING 造中间态）
                real = await fund_client.query(fund.fund_id)
                if real.status == "SUCCESS":
                    fund.status = "SUCCESS"
                    await session.flush()
                    await svc.apply_callback_by_fund_id(fund.fund_id, "SUCCESS")
                    stats["resolved_success"] += 1
                    stage_event(
                        session,
                        DomainEvent(
                            EventType.FUND_CALLBACK_RECEIVED,
                            ticket_model.ticket_id,
                            payload={"fund_id": fund.fund_id, "status": "SUCCESS",
                                     "amount": str(fund.amount)},
                        ),
                    )
                    await session.flush()
                elif fund.retry_count < max_retry:
                    # FUND_FAILED = 资金侧**明确**返回失败（非网络错误）。重试需先把工单
                    # 从 FUND_FAILED 迁回 FUNDING（_revive_failed_ticket，走聚合根+乐观锁），
                    # 只有对账做得到；因此这条路径留在 reconcile，且按对账周期(300s)固定节流
                    # ——比 INIT 的指数退避更保守，是刻意的（明确失败不宜高频自动重发）。
                    await _revive_failed_ticket(session, svc, ticket_model.ticket_id)
                    await fund_client.payout(
                        fund.fund_id,
                        ticket_model.order_id,
                        ticket_model.approve_amount or fund.amount,
                        f"{settings.callback_base_url}/api/v1/callback/fund",
                    )
                    fund.status = "PROCESSING"
                    # 成功发出不算失败，retry_count 不累加（语义与 INIT 路径一致）
                    await session.flush()
                    stats["requeued"] += 1
                else:
                    stats["manual"] += 1  # 超过重试上限：转人工（finance 接口关闭/重试）
                    log.warning(
                        "fund retry exhausted, manual action required fund=%s ticket=%s",
                        fund.fund_id, ticket_model.ticket_id,
                    )
                await savepoint.commit()
                continue

            if fund.status == "INIT":
                # 发起侧重试已拆到 retry_due_payouts（指数退避快速重试）；
                # 对账只负责把「超重试上限仍未发出」的单标记转人工。
                if fund.retry_count >= max_retry:
                    stats["manual"] += 1  # 超过重试上限：转人工，不再无限自动重试
                    log.warning(
                        "init fund retry exhausted, manual action required fund=%s ticket=%s",
                        fund.fund_id, ticket_model.ticket_id,
                    )
                else:
                    _skip("await_retry")
                await savepoint.commit()
                continue

            real = await fund_client.query(fund.fund_id)
            if real.status == "SUCCESS":
                # 资金侧已成功但本地未收敛：补成功
                fund.status = "SUCCESS"
                fund.paid_at = (
                    datetime.fromisoformat(real.paid_at).replace(tzinfo=None)
                    if real.paid_at
                    else utc_now_naive()
                )
                await session.flush()
                await svc.apply_callback_by_fund_id(fund.fund_id, "SUCCESS")
                stats["resolved_success"] += 1
                # 对账收敛同样触发到账通知（与回调通道一致）
                stage_event(
                    session,
                    DomainEvent(
                        EventType.FUND_CALLBACK_RECEIVED,
                        ticket_model.ticket_id,
                        payload={
                            "fund_id": fund.fund_id,
                            "status": "SUCCESS",
                            "amount": str(fund.amount),
                        },
                    ),
                )
                await session.flush()
            elif real.status == "FAILED":
                fund.status = "FAILED"
                await session.flush()
                await svc.apply_callback_by_fund_id(fund.fund_id, "FAILED")
                await session.flush()
                stats["resolved_failed"] += 1
            else:
                fund.retry_count += 1
                await session.flush()
                _skip(f"fund_status:{real.status}")
            await savepoint.commit()
        except OptimisticLockException:
            if savepoint is not None:
                await savepoint.rollback()
            _skip("optimistic_lock")  # 其他实例已收敛
        except Exception as exc:
            if savepoint is not None:
                await savepoint.rollback()
            log.warning("reconcile item failed fund=%s err=%s", fund.fund_id, exc)
            _skip(f"error:{type(exc).__name__}")
    return stats


async def retry_due_payouts(
    session: AsyncSession,
    fund_client: FundClient,
) -> dict:
    """发起侧重试（指数退避）：只重试「发起请求失败」的 INIT 流水。

    与对账拆开：这里不看资金侧真实状态，只把没发出去的请求按退避重发；
    超 payout_max_retry 仍未发出则清空 next_retry_at，转财务人工处置。
    """
    settings = get_settings().fund
    now = utc_now_naive()
    rows = list(
        (
            await session.scalars(
                select(FundRecordModel)
                .where(
                    FundRecordModel.status == "INIT",
                    FundRecordModel.next_retry_at.is_not(None),
                    FundRecordModel.next_retry_at <= now,
                    FundRecordModel.retry_count < settings.payout_max_retry,
                )
                .order_by(FundRecordModel.next_retry_at)
                .limit(settings.reconcile_batch_size)
            )
        ).all()
    )

    stats: dict = {"due": len(rows), "requeued": 0, "manual": 0, "failed": 0}
    for fund in rows:
        ticket_model = await session.get(TicketModel, fund.ticket_id)
        if ticket_model is None:
            continue
        try:
            await fund_client.payout(
                fund.fund_id,
                ticket_model.order_id,
                fund.amount,
                f"{settings.callback_base_url}/api/v1/callback/fund",
            )
            fund.status = "PROCESSING"
            # retry_count 语义 =「发起失败次数」：成功发出不算失败，不累加
            fund.next_retry_at = None  # 已发出：交给回调/对账收敛
            await session.flush()
            stats["requeued"] += 1
        except Exception as exc:
            fund.retry_count += 1
            if fund.retry_count >= settings.payout_max_retry:
                fund.next_retry_at = None  # 超限：转财务人工
                stats["manual"] += 1
            else:
                fund.next_retry_at = utc_now_naive() + backoff_delay(fund.retry_count)
            await session.flush()
            stats["failed"] += 1
            log.warning("retry payout failed fund=%s err=%s", fund.fund_id, exc)
    return stats


async def _revive_failed_ticket(session: AsyncSession, svc: FundService, ticket_id: str) -> None:
    """FUND_FAILED → FUNDING（重试前置流转；资金侧成功收敛不再经过此函数）"""
    ticket = await svc.repo.get(session, ticket_id)
    if ticket is None or ticket.status != TicketStatus.FUND_FAILED:
        return
    before = ticket.snapshot()
    ticket.transition(TicketStatus.FUNDING, "system_agent", OperatorRole.SYSTEM_AGENT)
    await svc.repo.persist(session, ticket)
    await record_audit(
        session, ticket, "FUND_RETRY", SYSTEM,
        before=before, note="对账重试：悬单重新发起",
    )
    await session.flush()
