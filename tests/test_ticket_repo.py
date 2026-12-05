"""Ticket 仓储测试：持久化映射 + 乐观锁冲突（docs/03 §3.3 核心验证）"""
import pytest

from app.domain.enums import ClaimType, OperatorRole, TicketStatus
from app.domain.exceptions import OptimisticLockException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.repositories.ticket_repo import TicketRepository

repo = TicketRepository()


def make_ticket(
    buyer_id: str = "buyer_1",
    order_id: str = "ORD1",
    ticket_id: str = "AS20261201A1B2C3D4",
    apply_no: str = "AP_UNIQUE_1",
) -> Ticket:
    return Ticket(
        ticket_id=ticket_id,
        apply_no=apply_no,
        order_id=order_id,
        buyer_id=buyer_id,
        claim_type=ClaimType.REFUND,
        claim_amount=50.0,
        trace_id="trace_1",
    )


async def test_add_and_get_roundtrip(session):
    t = make_ticket()
    await repo.add(session, t)
    await session.commit()
    loaded = await repo.get(session, t.ticket_id)
    assert loaded is not None
    assert loaded.apply_no == t.apply_no
    assert loaded.claim_amount == 50.0
    assert loaded.status == TicketStatus.INIT


async def test_optimistic_lock_conflict(session_factory):
    # 会话 A 与 B 同时加载 version=0 的工单
    async with session_factory() as s1, session_factory() as s2:
        await repo.add(s1, make_ticket())
        await s1.commit()

        a = await repo.get(s1, "AS20261201A1B2C3D4")
        b = await repo.get(s2, "AS20261201A1B2C3D4")

        a.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
        b.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)

        await repo.persist(s1, a)
        await s1.commit()
        # B 基于过期 version 提交 → 乐观锁冲突
        with pytest.raises(OptimisticLockException):
            await repo.persist(s2, b)


async def test_count_open_for_order_only_counts_open(session):
    await repo.add(session, make_ticket(order_id="ORD_OPEN", ticket_id="AS1", apply_no="AP_OPEN_1"))
    closed = make_ticket(order_id="ORD_CLOSED", ticket_id="AS2", apply_no="AP_CLOSED_1")
    closed.transition(TicketStatus.INFO_VERIFY, "sys", OperatorRole.SYSTEM_AGENT)
    closed.transition(TicketStatus.REJECTED_CLOSED, "sys", OperatorRole.SYSTEM_AGENT)
    await repo.add(session, closed)
    await session.commit()
    assert await repo.count_open_for_order(session, "ORD_OPEN") == 1
    assert await repo.count_open_for_order(session, "ORD_CLOSED") == 0


async def test_list_by_buyer_cursor_pagination(session):
    # 同一买家多条 + 游标翻页
    for i in range(4):
        t = make_ticket(order_id=f"ORD_M{i}")
        t.ticket_id = f"AS20261201{i:08d}"
        t.apply_no = f"AP_MULTI_{i}"
        await repo.add(session, t)
    await session.commit()
    page1, more1 = await repo.list_by_buyer(session, "buyer_1", None, 2)
    assert len(page1) == 2 and more1 is True
    page2, more2 = await repo.list_by_buyer(session, "buyer_1", page1[-1].ticket_id, 2)
    assert len(page2) == 2 and more2 is False
    # 倒序且无重叠
    ids = [t.ticket_id for t in page1 + page2]
    assert ids == sorted(ids, reverse=True)
    assert len(set(ids)) == 4
