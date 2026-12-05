"""工单状态机单元测试：全量合法流转 + 非法跳变拒绝（docs/03 §3.2 验收）"""
import pytest

from app.domain.enums import OperatorRole, TicketStatus
from app.domain.exceptions import IllegalTransitionException
from app.domain.ticket.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    can_transition,
)
from app.domain.ticket.ticket import Ticket, _utcnow

ALLOWED_CASES = [
    (TicketStatus.INIT, TicketStatus.INFO_VERIFY),
    (TicketStatus.INFO_VERIFY, TicketStatus.PROCESSING),
    (TicketStatus.INFO_VERIFY, TicketStatus.PENDING_REVIEW),
    (TicketStatus.INFO_VERIFY, TicketStatus.REJECTED_CLOSED),
    (TicketStatus.PROCESSING, TicketStatus.FUNDING),
    (TicketStatus.PROCESSING, TicketStatus.REJECTED_CLOSED),
    (TicketStatus.PROCESSING, TicketStatus.PENDING_REVIEW),
    (TicketStatus.PENDING_REVIEW, TicketStatus.FUNDING),
    (TicketStatus.PENDING_REVIEW, TicketStatus.REJECTED_CLOSED),
    (TicketStatus.PENDING_REVIEW, TicketStatus.EXPERT_REVIEW),
    (TicketStatus.PENDING_REVIEW, TicketStatus.PROCESSING),
    (TicketStatus.EXPERT_REVIEW, TicketStatus.FUNDING),
    (TicketStatus.EXPERT_REVIEW, TicketStatus.REJECTED_CLOSED),
    (TicketStatus.FUNDING, TicketStatus.SUCCESS_CLOSED),
    (TicketStatus.FUNDING, TicketStatus.FUND_FAILED),
    (TicketStatus.FUND_FAILED, TicketStatus.FUNDING),
    (TicketStatus.FUND_FAILED, TicketStatus.MANUAL_CLOSED),
    (TicketStatus.SUCCESS_CLOSED, TicketStatus.PENDING_REVIEW),
    (TicketStatus.SUCCESS_CLOSED, TicketStatus.EXPERT_REVIEW),
    (TicketStatus.REJECTED_CLOSED, TicketStatus.PENDING_REVIEW),
    (TicketStatus.REJECTED_CLOSED, TicketStatus.EXPERT_REVIEW),
]

ILLEGAL_CASES = [
    (TicketStatus.INIT, TicketStatus.SUCCESS_CLOSED),  # 禁止跳变：INIT 直接到成功
    (TicketStatus.INIT, TicketStatus.FUNDING),  # 禁止跳过核验直接出款
    (TicketStatus.MANUAL_CLOSED, TicketStatus.PENDING_REVIEW),  # 人工关闭悬单后不可重开
    (TicketStatus.FUNDING, TicketStatus.INIT),
    (TicketStatus.PROCESSING, TicketStatus.INIT),
    (TicketStatus.SUCCESS_CLOSED, TicketStatus.FUNDING),
]


def make_ticket(status: TicketStatus = TicketStatus.INIT) -> Ticket:
    t = Ticket(
        ticket_id="AS2026120100000001",
        apply_no="AP1",
        order_id="ORD1",
        buyer_id="buyer_1",
        claim_type="REFUND",
        claim_amount=50.0,
        status_in=status,
    )
    return t


@pytest.mark.parametrize("current,target", ALLOWED_CASES)
def test_allowed_transitions(current, target):
    assert can_transition(current, target)
    t = make_ticket(current)
    result = t.transition(target, "system_agent", OperatorRole.SYSTEM_AGENT)
    assert t.status == target
    assert t.version == 1
    assert result["from"] == current.value
    assert result["operator_role"] == "SYSTEM_AGENT"


@pytest.mark.parametrize("current,target", ILLEGAL_CASES)
def test_illegal_transitions_raise(current, target):
    t = make_ticket(current)
    with pytest.raises(IllegalTransitionException):
        t.transition(target, "system_agent", OperatorRole.SYSTEM_AGENT)
    # 非法跳变后状态与版本不变
    assert t.status == current
    assert t.version == 0


def test_terminal_states_are_terminal():
    assert {
        TicketStatus.SUCCESS_CLOSED,
        TicketStatus.REJECTED_CLOSED,
        TicketStatus.MANUAL_CLOSED,
    } == TERMINAL_STATES


def test_transition_increments_version_and_sets_closed_at():
    t = make_ticket(TicketStatus.FUNDING)
    t.transition(TicketStatus.SUCCESS_CLOSED, "system_agent", OperatorRole.SYSTEM_AGENT)
    assert t.closed_at is not None
    assert t.updated_at >= t.created_at


def test_enter_review_queue_sets_expire_time():
    t = make_ticket(TicketStatus.PROCESSING)
    t.enter_review_queue("risk_1", OperatorRole.RISK)
    assert t.status == TicketStatus.PENDING_REVIEW
    assert t.expire_time is not None
    assert t.expire_time > _utcnow()


def test_stale_event_detection():
    from datetime import timedelta

    t = make_ticket()
    assert not t.is_stale_event(_utcnow())  # 事件时间不早于工单变更 → 有效
    old = _utcnow() - timedelta(seconds=10)
    t.transition(TicketStatus.INFO_VERIFY, "system_agent", OperatorRole.SYSTEM_AGENT)
    assert t.is_stale_event(old)  # 事件时间早于最近变更 → 过期丢弃


def test_stale_event_tolerance_for_storage_precision():
    """回归：MySQL DATETIME 秒级四舍五入曾导致事件被误判过期（静默丢消息）。

    事件比工单 updated_at 早 <1 秒（存储精度截断/时钟偏差）→ 不视为过期。
    """
    from datetime import timedelta

    t = make_ticket()
    slightly_old = t.updated_at - timedelta(milliseconds=500)
    assert not t.is_stale_event(slightly_old)  # 1 秒容差内不误杀
    clearly_old = t.updated_at - timedelta(seconds=5)
    assert t.is_stale_event(clearly_old)


def test_whitelist_covers_all_statuses():
    """白名单完整性：每个非终态状态都至少有一条出边"""
    for status in TicketStatus:
        if status not in TERMINAL_STATES:
            assert ALLOWED_TRANSITIONS[status], f"{status} 缺少合法出边"
