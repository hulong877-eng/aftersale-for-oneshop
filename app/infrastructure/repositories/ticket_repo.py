"""Ticket 仓储：domain 聚合根 ↔ ORM 模型映射 + 乐观锁持久化（docs/03 §3.3）"""
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now
from app.domain.enums import (
    ClaimType,
    CloseResult,
    ExpectSolution,
    FinalResult,
    LifecycleStatus,
    QueueStatus,
    RecommendAction,
    RiskLevel,
    TicketFundStatus,
    TicketStatus,
    VerdictSolution,
)
from app.domain.exceptions import OptimisticLockException, TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import TicketModel

# 防重复建单只关心生命周期：未关闭即占用订单唯一键，不再枚举 10 个展示状态
_OPEN_LIFECYCLES = (
    LifecycleStatus.NEW.value,
    LifecycleStatus.VERIFYING.value,
    LifecycleStatus.ADJUDICATING.value,
    LifecycleStatus.EXECUTING.value,
)
_REVIEW_QUEUES = (QueueStatus.CS.value, QueueStatus.EXPERT.value)

# 托管列：由 DB/独立任务维护，不随聚合根写入（persist 自动 values 会跳过）
_MANAGED_COLUMNS = frozenset(
    {"ticket_id", "archived_at", "is_high_risk", "risk_source", "expert_flag"}
)


def _to_naive(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None)


def _to_aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=UTC) if dt else None


def _v(value) -> str:
    """枚举/字符串统一取存储值（防御测试或旧数据传入裸字符串）"""
    return getattr(value, "value", value)


def to_model(t: Ticket) -> TicketModel:
    return TicketModel(
        ticket_id=t.ticket_id,
        apply_no=t.apply_no,
        order_id=t.order_id,
        buyer_id=t.buyer_id,
        claim_type=_v(t.claim_type),
        claim_amount=t.claim_amount,
        subject=t.subject,
        user_description=t.user_description,
        expect_solution=t.expect_solution.value if t.expect_solution else None,
        user_want_amount=t.user_want_amount,
        user_contact=t.user_contact,
        source_channel=t.source_channel,
        submit_ip=t.submit_ip,
        sku_id=t.sku_id,
        sku_name=t.sku_name,
        buy_time=_to_naive(t.buy_time) if t.buy_time else None,
        sign_time=_to_naive(t.sign_time) if t.sign_time else None,
        logistics_no=t.logistics_no,
        is_manual_logistics=int(t.is_manual_logistics),
        risk_tags=t.risk_tags,
        is_high_risk=int(t.is_high_risk or 0),
        risk_source=t.risk_source,
        expert_flag=int(t.expert_flag or 0),
        lifecycle=_v(t.lifecycle),
        queue=_v(t.queue),
        fund_state=_v(t.fund_state),
        close_result=_v(t.close_result),
        risk_level=_v(t.risk_level),
        recommend_result=t.recommend_result.value if t.recommend_result else None,
        final_result=t.final_result.value if t.final_result else None,
        route=t.route,
        route_reason=t.route_reason,
        verdict_solution=t.verdict_solution.value if t.verdict_solution else None,
        verdict_by=t.verdict_by,
        verdict_note=t.verdict_note,
        verdict_at=_to_naive(t.verdict_at) if t.verdict_at else None,
        fund_flow_id=t.fund_flow_id,
        logistics_action=t.logistics_action,
        logistics_result=t.logistics_result,
        warehouse_check_result=t.warehouse_check_result,
        freight_bear=t.freight_bear,
        approve_amount=t.approve_amount,
        appeal_count=t.appeal_count,
        assigned_cs_id=t.assigned_cs_id,
        prompt_version=t.prompt_version,
        trace_id=t.trace_id,
        audit_seq=t.audit_seq,
        audit_head_hash=t.audit_head_hash,
        expire_time=_to_naive(t.expire_time) if t.expire_time else None,
        final_close_reason=t.final_close_reason,
        version=t.version,
        created_at=_to_naive(t.created_at),
        updated_at=_to_naive(t.updated_at),
        closed_at=_to_naive(t.closed_at) if t.closed_at else None,
        # 未关闭工单占用同订单唯一键（DB 层防并发重复建单）
        open_order_key=(
            t.order_id if _v(t.lifecycle) in _OPEN_LIFECYCLES else None
        ),
    )


def to_domain(m: TicketModel) -> Ticket:
    return Ticket(
        ticket_id=m.ticket_id,
        apply_no=m.apply_no,
        order_id=m.order_id,
        buyer_id=m.buyer_id,
        claim_type=ClaimType(m.claim_type),
        claim_amount=m.claim_amount,
        subject=m.subject,
        user_description=m.user_description,
        expect_solution=ExpectSolution(m.expect_solution) if m.expect_solution else None,
        user_want_amount=m.user_want_amount,
        user_contact=m.user_contact,
        source_channel=m.source_channel,
        submit_ip=m.submit_ip,
        sku_id=m.sku_id,
        sku_name=m.sku_name,
        buy_time=_to_aware(m.buy_time),
        sign_time=_to_aware(m.sign_time),
        logistics_no=m.logistics_no,
        is_manual_logistics=bool(m.is_manual_logistics),
        risk_tags=m.risk_tags,
        lifecycle=LifecycleStatus(m.lifecycle),
        queue=QueueStatus(m.queue),
        fund_state=TicketFundStatus(m.fund_state),
        close_result=CloseResult(m.close_result),
        risk_level=RiskLevel(m.risk_level),
        recommend_result=RecommendAction(m.recommend_result) if m.recommend_result else None,
        final_result=FinalResult(m.final_result) if m.final_result else None,
        route=m.route,
        route_reason=m.route_reason,
        verdict_solution=VerdictSolution(m.verdict_solution) if m.verdict_solution else None,
        verdict_by=m.verdict_by,
        verdict_note=m.verdict_note,
        verdict_at=_to_aware(m.verdict_at),
        fund_flow_id=m.fund_flow_id,
        logistics_action=m.logistics_action,
        logistics_result=m.logistics_result,
        warehouse_check_result=m.warehouse_check_result,
        freight_bear=m.freight_bear,
        approve_amount=m.approve_amount,
        appeal_count=m.appeal_count,
        assigned_cs_id=m.assigned_cs_id,
        prompt_version=m.prompt_version,
        trace_id=m.trace_id,
        audit_seq=m.audit_seq,
        audit_head_hash=m.audit_head_hash,
        expire_time=_to_aware(m.expire_time),
        final_close_reason=m.final_close_reason,
        version=m.version,
        created_at=_to_aware(m.created_at) or utc_now(),
        updated_at=_to_aware(m.updated_at) or utc_now(),
        closed_at=_to_aware(m.closed_at),
    )


class TicketRepository:
    async def add(self, session: AsyncSession, ticket: Ticket) -> None:
        session.add(to_model(ticket))

    async def get(self, session: AsyncSession, ticket_id: str) -> Ticket | None:
        m = await session.get(TicketModel, ticket_id)
        return to_domain(m) if m else None

    async def get_or_raise(self, session: AsyncSession, ticket_id: str) -> Ticket:
        ticket = await self.get(session, ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {ticket_id}")
        return ticket

    async def get_by_apply_no(self, session: AsyncSession, apply_no: str) -> Ticket | None:
        m = await session.scalar(select(TicketModel).where(TicketModel.apply_no == apply_no))
        return to_domain(m) if m else None

    async def persist(self, session: AsyncSession, ticket: Ticket) -> None:
        """乐观锁持久化：UPDATE ... WHERE version = 旧版本；冲突抛 OptimisticLockException。

        domain 层 transition 已把 version +1，因此旧版本 = ticket.version - 1。
        并发下另一事务先提交 → rowcount=0 → 冲突。
        """
        if ticket.version < 1:
            raise ValueError("persist 仅用于已持久化工单（version>=1），新工单请用 add")
        expected = ticket.version - 1
        m = to_model(ticket)
        # 字段清单不再手写：从 ORM 列自动生成（新增字段零改动，杜绝漏字段静默丢数据）
        # 托管列（不在聚合根中、由基础设施/任务单独管理）必须排除，否则 persist 会静默重置
        values = {
            c.key: getattr(m, c.key)
            for c in sa_inspect(TicketModel).column_attrs
            if c.key not in _MANAGED_COLUMNS
        }
        values["version"] = ticket.version
        result = cast(
            CursorResult[Any],
            await session.execute(
                update(TicketModel)
                .where(
                    TicketModel.ticket_id == ticket.ticket_id,
                    TicketModel.version == expected,
                )
                .values(**values)
            ),
        )
        if result.rowcount == 0:
            raise OptimisticLockException(
                f"工单并发变更冲突: {ticket.ticket_id} (version {expected})",
                detail={"ticket_id": ticket.ticket_id, "version": expected},
            )
        # 写路径统一失效详情缓存（延迟双删，见 infrastructure/cache.py）
        from app.infrastructure.cache import get_ticket_cache

        await get_ticket_cache().invalidate(ticket.buyer_id, ticket.ticket_id)

    async def count_open_for_order(self, session: AsyncSession, order_id: str) -> int:
        stmt = select(func.count()).where(
            TicketModel.order_id == order_id,
            TicketModel.lifecycle.in_(_OPEN_LIFECYCLES),
        )
        return int((await session.scalar(stmt)) or 0)

    async def sum_paid_for_order(self, session: AsyncSession, order_id: str) -> Decimal:
        """该订单已真实赔付的累计金额（fund_record.status='SUCCESS' 为准）。

        用累计金额而非「有无记录」判定：部分退款后另一件商品仍可再次售后，
        只有累计赔付 ≥ 订单实付才视为「已全额赔付」。
        """
        from app.infrastructure.models import FundRecordModel

        stmt = (
            select(func.coalesce(func.sum(FundRecordModel.amount), 0))
            .select_from(FundRecordModel)
            .where(
                FundRecordModel.order_id == order_id,
                FundRecordModel.status == "SUCCESS",
            )
        )
        return Decimal(str(await session.scalar(stmt) or 0))

    async def count_paid_for_order(self, session: AsyncSession, order_id: str) -> int:
        """该订单真实赔付记录数：以 fund_record.status='SUCCESS' 为准（而非工单终态）

        补发/咨询答复等非资金终态不应阻塞同订单后续退款申请。
        """
        from app.infrastructure.models import FundRecordModel

        stmt = (
            select(func.count())
            .select_from(FundRecordModel)
            .join(TicketModel, FundRecordModel.ticket_id == TicketModel.ticket_id)
            .where(
                TicketModel.order_id == order_id,
                FundRecordModel.status == "SUCCESS",
            )
        )
        return int((await session.scalar(stmt)) or 0)

    async def count_all_for_buyer(self, session: AsyncSession, buyer_id: str) -> int:
        """买家历史工单总数（风险画像统计）"""
        stmt = select(func.count()).where(TicketModel.buyer_id == buyer_id)
        return int((await session.scalar(stmt)) or 0)

    async def list_reviewable(
        self,
        session: AsyncSession,
        *,
        status: TicketStatus | None,
        risk_level: RiskLevel | None,
        assigned_cs_id: str | None,
        cursor: str | None,
        limit: int,
        include_unassigned: bool = False,
    ) -> tuple[list[Ticket], bool]:
        """待复核队列：客服看「未分配 ∪ 分配给自己的」，风控/管理员看全部；游标分页。

        status=None 时按「队列 ∈ {客服, 专家}」过滤，默认视图不会漏掉超时升级单；
        显式 status 时把兼容视图展开为正交条件，避免手写 10 状态枚举。
        """
        from app.domain.ticket.state import state_from

        stmt = select(TicketModel)
        if status is None:
            stmt = stmt.where(
                TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
                TicketModel.queue.in_(_REVIEW_QUEUES),
            )
        else:
            target = state_from(status)
            stmt = stmt.where(
                TicketModel.lifecycle == target.lifecycle.value,
                TicketModel.queue == target.queue.value,
                TicketModel.fund_state == target.fund_state.value,
                TicketModel.close_result == target.close_result.value,
            )
        if assigned_cs_id is not None:
            if include_unassigned:
                from sqlalchemy import or_

                stmt = stmt.where(
                    or_(
                        TicketModel.assigned_cs_id == assigned_cs_id,
                        TicketModel.assigned_cs_id.is_(None),
                    )
                )
            else:
                stmt = stmt.where(TicketModel.assigned_cs_id == assigned_cs_id)
        if risk_level is not None:
            stmt = stmt.where(TicketModel.risk_level == risk_level.value)
        if cursor:
            stmt = stmt.where(TicketModel.ticket_id < cursor)
        stmt = stmt.order_by(TicketModel.ticket_id.desc()).limit(limit + 1)
        rows = list((await session.scalars(stmt)).all())
        has_more = len(rows) > limit
        return [to_domain(m) for m in rows[:limit]], has_more

    async def count_recent_by_buyer(self, session: AsyncSession, buyer_id: str, since: datetime) -> int:
        stmt = select(func.count()).where(
            TicketModel.buyer_id == buyer_id, TicketModel.created_at >= _to_naive(since)
        )
        return int((await session.scalar(stmt)) or 0)

    async def list_by_buyer(
        self,
        session: AsyncSession,
        buyer_id: str,
        cursor: str | None,
        limit: int,
        include_archived: bool = False,
    ) -> tuple[list[Ticket], bool]:
        """游标分页：ticket_id 时间序嵌入（AS+日期+序号），按 ticket_id 倒序取 cursor 之后。

        冷热分离：默认只查热数据（未归档），历史工单需显式 include_archived。
        返回 (工单列表, has_more)；多取 1 条判断是否还有下一页。
        """
        stmt = select(TicketModel).where(TicketModel.buyer_id == buyer_id)
        if not include_archived:
            stmt = stmt.where(TicketModel.archived_at.is_(None))
        if cursor:
            stmt = stmt.where(TicketModel.ticket_id < cursor)
        stmt = stmt.order_by(TicketModel.ticket_id.desc()).limit(limit + 1)
        rows = list((await session.scalars(stmt)).all())
        has_more = len(rows) > limit
        return [to_domain(m) for m in rows[:limit]], has_more
