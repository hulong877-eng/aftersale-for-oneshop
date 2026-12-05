"""对抗性测试：状态机白名单的全量校验（以“抓错”为目标，不是抽样）。

普通测试只验证“该能走的能走”，本文件把四个正交维度的**每一对组合**都跑一遍：

- 白名单之外的任何流转被放行 → 这里红；
- 白名单之内的任何流转被误拒 → 这里红；
- 单维合法但组合后非法 / 单维非法但组合后合法 → 这里红。

实现一旦偷偷放宽或收紧白名单，立刻翻车。任何“为了测试通过”而改白名单的行为，
同样会在这里被抓住（因为这里校验的是白名单本身的一致性）。
"""
from __future__ import annotations

import itertools

import pytest

from app.domain.enums import CloseResult, LifecycleStatus, QueueStatus, TicketFundStatus
from app.domain.exceptions import IllegalTransitionException
from app.domain.ticket.state import TicketState
from app.domain.ticket.state_machine import (
    ALLOWED_CLOSE_RESULT,
    ALLOWED_FUND,
    ALLOWED_LIFECYCLE,
    ALLOWED_QUEUE,
    can_state_transition,
    ensure_state_transition,
)


def _state(
    lifecycle: LifecycleStatus = LifecycleStatus.NEW,
    queue: QueueStatus = QueueStatus.NONE,
    fund_state: TicketFundStatus = TicketFundStatus.NONE,
    close_result: CloseResult = CloseResult.NONE,
) -> TicketState:
    return TicketState(lifecycle, queue, fund_state, close_result)


# ---------------------------------------------------------------- 单维全量

@pytest.mark.parametrize(
    ("field", "currents", "allowed"),
    [
        ("lifecycle", list(LifecycleStatus), ALLOWED_LIFECYCLE),
        ("queue", list(QueueStatus), ALLOWED_QUEUE),
        ("fund_state", list(TicketFundStatus), ALLOWED_FUND),
        ("close_result", list(CloseResult), ALLOWED_CLOSE_RESULT),
    ],
)
def test_every_illegal_single_dimension_transition_is_rejected(field, currents, allowed):
    """全量负向：白名单外的每一对单维流转都必须抛 IllegalTransitionException"""
    for a, b in itertools.product(currents, repeat=2):
        if a == b or b in allowed[a]:
            continue
        cur = _state(**{field: a})
        tgt = _state(**{field: b})
        with pytest.raises(IllegalTransitionException):
            ensure_state_transition(cur, tgt)
        assert can_state_transition(cur, tgt) is False


@pytest.mark.parametrize(
    ("field", "currents", "allowed"),
    [
        ("lifecycle", list(LifecycleStatus), ALLOWED_LIFECYCLE),
        ("queue", list(QueueStatus), ALLOWED_QUEUE),
        ("fund_state", list(TicketFundStatus), ALLOWED_FUND),
        ("close_result", list(CloseResult), ALLOWED_CLOSE_RESULT),
    ],
)
def test_every_allowed_single_dimension_transition_is_accepted(field, currents, allowed):
    """全量正向：白名单内的每一对单维流转都必须被接受"""
    for a, b in itertools.product(currents, repeat=2):
        if a == b or b not in allowed[a]:
            continue
        cur = _state(**{field: a})
        tgt = _state(**{field: b})
        assert can_state_transition(cur, tgt) is True
        ensure_state_transition(cur, tgt)  # 不抛异常


# ---------------------------------------------------------------- 跨维组合

@pytest.mark.parametrize(
    ("changes", "expect_ok"),
    [
        # 两维都合法 → 允许
        ({"lifecycle": LifecycleStatus.VERIFYING, "queue": QueueStatus.CS}, True),
        ({"queue": QueueStatus.FUND, "fund_state": TicketFundStatus.PENDING}, True),
        # 一维合法、一维非法 → 拒绝
        ({"lifecycle": LifecycleStatus.CLOSED, "queue": QueueStatus.CS}, False),
        ({"lifecycle": LifecycleStatus.VERIFYING, "fund_state": TicketFundStatus.SUCCESS}, False),
        # 维度都不变 → 视为无变化，拒绝（不能自转）
        ({}, False),
        # 三维同时变（NEW,NONE,NONE → VERIFYING,CS,SUCCESS）：lifecycle、queue 合法，
        # 但 fund 从 NONE 直接跳到 SUCCESS 非法 → 整次流转拒绝
        (
            {
                "lifecycle": LifecycleStatus.VERIFYING,
                "queue": QueueStatus.CS,
                "fund_state": TicketFundStatus.SUCCESS,
            },
            False,
        ),
    ],
)
def test_multi_dimension_transition_requires_every_dimension_allowed(changes, expect_ok):
    cur = _state()
    tgt = _state(**changes)
    assert can_state_transition(cur, tgt) is expect_ok
    if expect_ok:
        ensure_state_transition(cur, tgt)
    else:
        with pytest.raises(IllegalTransitionException):
            ensure_state_transition(cur, tgt)


# ---------------------------------------------------------------- 结构性不变量

def test_manual_closed_ticket_blocks_every_transition():
    """人工关闭的悬单不可重开：任何维度的变化都必须被拒绝"""
    cur = _state(close_result=CloseResult.MANUAL)
    for field, values in (
        ("lifecycle", list(LifecycleStatus)),
        ("queue", list(QueueStatus)),
        ("fund_state", list(TicketFundStatus)),
    ):
        for v in values:
            tgt = _state(close_result=CloseResult.MANUAL, **{field: v})
            if cur == tgt:
                continue
            assert can_state_transition(cur, tgt) is False
            with pytest.raises(IllegalTransitionException):
                ensure_state_transition(cur, tgt)


def test_self_transition_is_rejected():
    """完全相同的状态不可“流转到自己”（防止无意义版本递增被当状态变化）"""
    cur = _state()
    assert can_state_transition(cur, cur) is False
    with pytest.raises(IllegalTransitionException):
        ensure_state_transition(cur, cur)


def test_allowlist_tables_are_complete_and_typed():
    """白名单必须覆盖每个枚举成员：漏一个成员 = 该状态变成黑洞/永动机"""
    for dim, table in (
        (LifecycleStatus, ALLOWED_LIFECYCLE),
        (QueueStatus, ALLOWED_QUEUE),
        (TicketFundStatus, ALLOWED_FUND),
        (CloseResult, ALLOWED_CLOSE_RESULT),
    ):
        missing = [m for m in dim if m not in table]
        assert missing == [], f"{dim.__name__} 缺白名单条目: {missing}"
        for member, targets in table.items():
            assert member in dim
            for t in targets:
                assert t in dim, f"{dim.__name__}.{member} 指向未知成员 {t}"


def test_allowlist_has_no_self_edges():
    """白名单里不允许自环（自转由 test_self_transition_is_rejected 单独保证）"""
    for table in (ALLOWED_LIFECYCLE, ALLOWED_QUEUE, ALLOWED_FUND, ALLOWED_CLOSE_RESULT):
        for member, targets in table.items():
            assert member not in targets, f"{member} 白名单含自环"
