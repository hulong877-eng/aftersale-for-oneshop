"""对抗性测试：资金回调的晚到 / 乱序 / 重复必须不能回退工单状态（以抓错为目标）。

攻击面：
- SUCCESS 已收敛后，晚到的 FAILED 回调不能让工单从终态回退；
- FAILED 重复回调必须幂等，不能重复写审计/重复变更状态；
- 悬单（FUND_FAILED）收到资金侧成功回调后必须能收敛到终态（对账兜底路径）。

任何"让已收敛工单回退"或"重复回调重复生效"的实现改动都会在这里翻车。
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain.enums import ClaimType, TicketStatus
from app.domain.exceptions import TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.models import FundRecordModel
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fund.fund_repo import FundRepository
from app.modules.fund.service import FundService
from tests.conftest import seed_reservation


class FakePublisher:
    async def publish(self, event, routing_key=None):
        return None


async def _seed_funding(session, ticket_id="AS20261204ADV01", fund_id="FD_ADV_1", amount="59.90"):
    t = Ticket(
        ticket_id=ticket_id,
        apply_no=f"AP_{ticket_id}",
        order_id="ORD-1001",
        buyer_id="buyer_1",
        claim_type=ClaimType.REFUND,
        claim_amount=Decimal(amount),
        trace_id="t1",
        status_in=TicketStatus.FUNDING,
        approve_amount=Decimal(amount),
        final_result="APPROVE",
        version=4,
    )
    await TicketRepository().add(session, t)
    await FundRepository().add(
        session,
        FundRecordModel(
            fund_id=fund_id,
            ticket_id=ticket_id,
            order_id="ORD-1001",
            amount=Decimal(amount),
            status="PROCESSING",
        ),
    )
    await seed_reservation(
        session,
        ticket_id=ticket_id,
        order_id="ORD-1001",
        buyer_id="buyer_1",
        amount=amount,
        round_no=0,
        status="RESERVED",
    )
    await session.commit()


def _svc(session) -> FundService:
    return FundService(session, FakePublisher(), None)  # type: ignore[arg-type]


async def _status(session, ticket_id: str) -> TicketStatus:
    t = await TicketRepository().get(session, ticket_id)
    return t.status


async def test_late_failed_callback_cannot_regress_closed_ticket(session):
    """SUCCESS 已收敛 → 晚到的 FAILED 回调不得把终态回退成 FUND_FAILED"""
    await _seed_funding(session)
    svc = _svc(session)
    await svc.apply_callback_by_fund_id("FD_ADV_1", "SUCCESS")
    await session.flush()
    assert await _status(session, "AS20261204ADV01") == TicketStatus.SUCCESS_CLOSED

    await svc.apply_callback_by_fund_id("FD_ADV_1", "FAILED")  # 晚到/乱序：必须是无害 no-op
    await session.flush()
    assert await _status(session, "AS20261204ADV01") == TicketStatus.SUCCESS_CLOSED


async def test_duplicate_failed_callback_is_idempotent(session):
    """FAILED 重复回调不得重复生效（状态与版本不再变化）"""
    await _seed_funding(session, ticket_id="AS20261204ADV02", fund_id="FD_ADV_2")
    svc = _svc(session)
    await svc.apply_callback_by_fund_id("FD_ADV_2", "FAILED")
    await session.flush()
    t1 = await TicketRepository().get(session, "AS20261204ADV02")
    assert t1.status == TicketStatus.FUND_FAILED
    v1 = t1.version

    await svc.apply_callback_by_fund_id("FD_ADV_2", "FAILED")
    await session.flush()
    t2 = await TicketRepository().get(session, "AS20261204ADV02")
    assert t2.status == TicketStatus.FUND_FAILED
    assert t2.version == v1  # 未发生任何状态变更


async def test_success_after_failed_converges_suspended_ticket(session):
    """悬单收到资金侧成功回调必须能收敛（对账兜底路径不能被堵死）"""
    await _seed_funding(session, ticket_id="AS20261204ADV03", fund_id="FD_ADV_3")
    svc = _svc(session)
    await svc.apply_callback_by_fund_id("FD_ADV_3", "FAILED")
    await session.flush()
    assert await _status(session, "AS20261204ADV03") == TicketStatus.FUND_FAILED

    await svc.apply_callback_by_fund_id("FD_ADV_3", "SUCCESS")
    await session.flush()
    assert await _status(session, "AS20261204ADV03") == TicketStatus.SUCCESS_CLOSED


async def test_unknown_fund_id_raises_not_found(session):
    """不存在的流水号不得被静默吞掉（静默吞 = 悬单永不收敛）"""
    await _seed_funding(session)
    svc = _svc(session)
    with pytest.raises(TicketNotFoundException):
        await svc.apply_callback_by_fund_id("FD_UNKNOWN", "SUCCESS")
