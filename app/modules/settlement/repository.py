"""结算账本仓储：审批预占、成功确认、失败释放的单一真相源。

根因修复：
- 资金边界从「工单/申诉轮次」上移到「订单累计 + 用户当日累计」；
- 并发控制用账本乐观锁，而不是到账后累加画像；
- 资金执行只认 RESERVED 授权，任何通道都不能绕过审批直接打款。
"""
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import OptimisticLockException, PayoutGuardRejected
from app.infrastructure.models import SettlementLedgerModel, SettlementReservationModel

ORDER_SCOPE = "ORDER"
BUYER_DAY_SCOPE = "BUYER_DAY"


def _decimal(value: object) -> Decimal:
    return Decimal(str(value or 0))


def buyer_day_key(buyer_id: str, at: datetime | None = None) -> str:
    day = (at or datetime.now(UTC)).strftime("%Y-%m-%d")
    return f"{buyer_id}:{day}"


class SettlementRepository:
    async def _get_or_create_ledger(
        self,
        session: AsyncSession,
        scope: str,
        scope_key: str,
        limit_amount: Decimal,
    ) -> SettlementLedgerModel:
        row = await session.get(SettlementLedgerModel, (scope, scope_key))
        if row is None:
            row = SettlementLedgerModel(
                scope=scope,
                scope_key=scope_key,
                limit_amount=limit_amount,
                reserved_amount=Decimal("0"),
                settled_amount=Decimal("0"),
                version=0,
            )
            try:
                async with session.begin_nested():
                    session.add(row)
                    await session.flush()
            except IntegrityError:
                # 并发首建：回查胜出者，后续由乐观锁决定谁继续；不回滚外层业务事务
                row = await session.get(SettlementLedgerModel, (scope, scope_key))
                if row is None:  # pragma: no cover - 极端并发下仍失败
                    raise OptimisticLockException("结算账本创建冲突") from None
        if _decimal(row.limit_amount) < limit_amount:
            # 上限只会单调抬高：用带条件的原子 UPDATE，避免并发下「后写的小值」覆盖大值
            await session.execute(
                update(SettlementLedgerModel)
                .where(
                    SettlementLedgerModel.scope == scope,
                    SettlementLedgerModel.scope_key == scope_key,
                    SettlementLedgerModel.limit_amount < limit_amount,
                )
                .values(limit_amount=limit_amount)
            )
            await session.refresh(row)
        return row

    async def _mutate(
        self,
        session: AsyncSession,
        row: SettlementLedgerModel,
        *,
        reserved_delta: Decimal,
        settled_delta: Decimal,
        enforce_limit: bool,
    ) -> None:
        """数据库内原子加减：留白由 WHERE 条件兜底，应用不读旧值再写回。

        同一买家同一天、同一订单的多笔授权会串行在 DB 行锁上，
        「限额内 + 余额非负」成为数据库层面的不变量，而不是应用层读改写竞态。
        """
        m = SettlementLedgerModel
        conditions = [
            m.scope == row.scope,
            m.scope_key == row.scope_key,
            m.reserved_amount + reserved_delta >= 0,
            m.settled_amount + settled_delta >= 0,
        ]
        if enforce_limit:
            conditions.append(
                m.reserved_amount + m.settled_amount + reserved_delta + settled_delta
                <= m.limit_amount
            )
        result = await session.execute(
            update(m)
            .where(and_(*conditions))
            .values(
                reserved_amount=m.reserved_amount + reserved_delta,
                settled_amount=m.settled_amount + settled_delta,
                version=m.version + 1,
            )
        )
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            raise PayoutGuardRejected(
                f"额度不足或账本余额不足：限额 {row.limit_amount}，"
                f"本次预占 {reserved_delta}，结算 {settled_delta}"
            )
        await session.refresh(row)

    async def get_reservation(
        self, session: AsyncSession, ticket_id: str, round_no: int
    ) -> SettlementReservationModel | None:
        return await session.get(SettlementReservationModel, (ticket_id, round_no))

    async def active_reservation(
        self, session: AsyncSession, ticket_id: str, round_no: int, amount: Decimal | None = None
    ) -> SettlementReservationModel:
        row = await self.get_reservation(session, ticket_id, round_no)
        if row is None or row.status != "RESERVED":
            raise PayoutGuardRejected("工单未获得有效的资金授权，不能执行打款")
        if amount is not None and _decimal(row.amount) != _decimal(amount):
            raise PayoutGuardRejected("资金授权金额与实际审批金额不一致")
        return row

    async def reserve(
        self,
        session: AsyncSession,
        *,
        ticket_id: str,
        round_no: int,
        order_id: str,
        buyer_id: str,
        amount: Decimal,
        paid_amount: Decimal,
        daily_max: Decimal,
        reason: str | None = None,
    ) -> SettlementReservationModel:
        amount = _decimal(amount)
        if amount <= 0:
            raise PayoutGuardRejected("赔付金额必须大于 0")

        existing = await self.get_reservation(session, ticket_id, round_no)
        if existing is not None:
            if existing.status == "CONFIRMED":
                raise PayoutGuardRejected("该轮结算已完成，不能重复赔付")
            if existing.status != "RELEASED":
                if _decimal(existing.amount) == amount:
                    return existing  # 已预占且金额一致：幂等返回
                await self.release(session, ticket_id, round_no, "授权金额变更，释放旧额度")
            # RELEASED：额度已随释放归还，这里重新预占
            # （退货被拒 → 释放额度 → 人工重判再次裁决 会走到这条，不能永久拒付）

        order_ledger = await self._get_or_create_ledger(
            session, ORDER_SCOPE, order_id, _decimal(paid_amount)
        )
        daily_ledger = await self._get_or_create_ledger(
            session, BUYER_DAY_SCOPE, buyer_day_key(buyer_id), _decimal(daily_max)
        )

        order_reserved = False
        try:
            await self._mutate(
                session, order_ledger, reserved_delta=amount, settled_delta=Decimal("0"),
                enforce_limit=True,
            )
            order_reserved = True
            await self._mutate(
                session, daily_ledger, reserved_delta=amount, settled_delta=Decimal("0"),
                enforce_limit=True,
            )
        except PayoutGuardRejected:
            # 第二个账本失败时归还第一个账本，避免调用方降级后留下幽灵预占
            if order_reserved:
                await self._mutate(
                    session, order_ledger, reserved_delta=-amount, settled_delta=Decimal("0"),
                    enforce_limit=False,
                )
            raise

        row = existing or SettlementReservationModel(
            ticket_id=ticket_id, round_no=round_no, status="RESERVED"
        )
        row.order_id = order_id
        row.buyer_id = buyer_id
        row.amount = amount
        row.status = "RESERVED"
        row.reason = reason
        row.fund_id = None
        row.confirmed_at = None
        row.released_at = None
        session.add(row)
        await session.flush()
        return row

    async def bind_fund(
        self, session: AsyncSession, ticket_id: str, round_no: int, fund_id: str
    ) -> None:
        row = await self.active_reservation(session, ticket_id, round_no)
        row.fund_id = fund_id
        await session.flush()

    async def confirm(
        self, session: AsyncSession, ticket_id: str, round_no: int, fund_id: str
    ) -> None:
        row = await self.get_reservation(session, ticket_id, round_no)
        if row is None:
            raise PayoutGuardRejected("缺少资金授权记录，无法确认结算")
        if row.status == "CONFIRMED":
            if row.fund_id != fund_id:
                raise PayoutGuardRejected("同一轮结算已被另一笔资金流水确认")
            return
        if row.status != "RESERVED":
            raise PayoutGuardRejected("已释放的资金授权不能确认")

        amount = _decimal(row.amount)
        order_ledger = await self._get_or_create_ledger(
            session, ORDER_SCOPE, row.order_id, amount
        )
        daily_ledger = await self._get_or_create_ledger(
            session, BUYER_DAY_SCOPE, buyer_day_key(row.buyer_id), amount
        )
        for ledger in (order_ledger, daily_ledger):
            await self._mutate(
                session, ledger, reserved_delta=-amount, settled_delta=amount,
                enforce_limit=False,
            )
        row.status = "CONFIRMED"
        row.fund_id = fund_id
        row.confirmed_at = datetime.now(UTC).replace(tzinfo=None)
        await session.flush()

    async def release(
        self, session: AsyncSession, ticket_id: str, round_no: int, reason: str | None = None
    ) -> None:
        row = await self.get_reservation(session, ticket_id, round_no)
        if row is None:
            return
        if row.status == "CONFIRMED":
            # 已到账结算不可回滚；申诉只能新增轮次并在订单剩余额度内授权。
            return
        if row.status == "RELEASED":
            return

        amount = _decimal(row.amount)
        for scope, key in (
            (ORDER_SCOPE, row.order_id),
            (BUYER_DAY_SCOPE, buyer_day_key(row.buyer_id)),
        ):
            ledger = await session.get(SettlementLedgerModel, (scope, key))
            if ledger is None:
                continue
            await self._mutate(
                session, ledger, reserved_delta=-amount, settled_delta=Decimal("0"),
                enforce_limit=False,
            )
        row.status = "RELEASED"
        row.released_at = datetime.now(UTC).replace(tzinfo=None)
        row.reason = reason
        await session.flush()

    async def remaining_order_amount(
        self, session: AsyncSession, order_id: str, paid_amount: Decimal
    ) -> Decimal:
        row = await session.get(SettlementLedgerModel, (ORDER_SCOPE, order_id))
        if row is None:
            return _decimal(paid_amount)
        return max(
            Decimal("0"),
            _decimal(row.limit_amount) - _decimal(row.reserved_amount) - _decimal(row.settled_amount),
        )


async def active_reservations_for_ticket(session: AsyncSession, ticket_id: str) -> list[SettlementReservationModel]:
    rows = list(
        await session.scalars(
            select(SettlementReservationModel)
            .where(SettlementReservationModel.ticket_id == ticket_id)
            .order_by(SettlementReservationModel.round_no)
        )
    )
    return rows
