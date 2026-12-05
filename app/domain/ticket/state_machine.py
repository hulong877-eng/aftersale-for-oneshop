"""工单状态机：四个正交维度各自有白名单（docs/03 §3）。

原则：
- 生命周期只管「走到哪一步」，队列只管「谁负责」，资金只管「钱到哪了」，
  关单结论只在已关闭时有意义；非法流转抛 IllegalTransitionException。
- 本模块为纯 Python 领域代码，零框架依赖，可独立单测。
- ALLOWED_TRANSITIONS / can_transition 是给旧调用方的兼容视图，
  真实校验发生在 ensure_state_transition 的逐维度检查。
"""
from app.domain.enums import (
    CloseResult,
    LifecycleStatus,
    QueueStatus,
    TicketFundStatus,
    TicketStatus,
)
from app.domain.exceptions import IllegalTransitionException
from app.domain.ticket.state import TicketState, state_from

ALLOWED_LIFECYCLE: dict[LifecycleStatus, frozenset[LifecycleStatus]] = {
    LifecycleStatus.NEW: frozenset({LifecycleStatus.VERIFYING}),
    LifecycleStatus.VERIFYING: frozenset({
        LifecycleStatus.ADJUDICATING, LifecycleStatus.CLOSED,  # 核验失败直接驳回
    }),
    LifecycleStatus.ADJUDICATING: frozenset({
        LifecycleStatus.EXECUTING, LifecycleStatus.CLOSED,
    }),
    # EXECUTING -> ADJUDICATING：退货被拒（货不对板/影响二次销售）退回人工重判
    LifecycleStatus.EXECUTING: frozenset({LifecycleStatus.CLOSED, LifecycleStatus.ADJUDICATING}),
    LifecycleStatus.CLOSED: frozenset({LifecycleStatus.ADJUDICATING}),  # 申诉重开
}

ALLOWED_QUEUE: dict[QueueStatus, frozenset[QueueStatus]] = {
    QueueStatus.NONE: frozenset({
        QueueStatus.CS, QueueStatus.EXPERT, QueueStatus.FUND, QueueStatus.RETURN,
    }),
    QueueStatus.CS: frozenset({
        QueueStatus.NONE, QueueStatus.EXPERT, QueueStatus.FUND, QueueStatus.RETURN,
    }),
    QueueStatus.EXPERT: frozenset({
        QueueStatus.NONE, QueueStatus.CS, QueueStatus.FUND, QueueStatus.RETURN,
    }),
    # 退货履约：签收通过 -> 资金；退货被拒 -> 回客服重判
    QueueStatus.RETURN: frozenset({QueueStatus.FUND, QueueStatus.CS, QueueStatus.EXPERT}),
    QueueStatus.FUND: frozenset({
        QueueStatus.NONE, QueueStatus.CS, QueueStatus.EXPERT, QueueStatus.RETURN,
    }),
}

ALLOWED_FUND: dict[TicketFundStatus, frozenset[TicketFundStatus]] = {
    TicketFundStatus.NONE: frozenset({TicketFundStatus.PENDING}),
    TicketFundStatus.PENDING: frozenset({
        TicketFundStatus.SUCCESS, TicketFundStatus.FAILED, TicketFundStatus.CANCELLED,
    }),
    # FAILED -> NONE：悬单人工关闭，本轮出款作废（关单结论为 MANUAL）
    TicketFundStatus.FAILED: frozenset({
        TicketFundStatus.PENDING, TicketFundStatus.SUCCESS, TicketFundStatus.NONE,
    }),
    TicketFundStatus.CANCELLED: frozenset({TicketFundStatus.NONE}),
    TicketFundStatus.SUCCESS: frozenset({TicketFundStatus.NONE}),  # 申诉重开，新轮次重新出款
}

ALLOWED_CLOSE_RESULT: dict[CloseResult, frozenset[CloseResult]] = {
    CloseResult.NONE: frozenset({
        CloseResult.APPROVED, CloseResult.REJECTED, CloseResult.MANUAL,
    }),
    # 已关单只能在申诉时重置为 NONE；人工关闭的悬单不可重开
    CloseResult.APPROVED: frozenset({CloseResult.NONE}),
    CloseResult.REJECTED: frozenset({CloseResult.NONE}),
    CloseResult.MANUAL: frozenset(),
}

# 业务终态集合：生命周期关闭即为终态（归档由 archived_at 承载）
TERMINAL_STATES: frozenset[TicketStatus] = frozenset(
    {
        TicketStatus.SUCCESS_CLOSED,
        TicketStatus.REJECTED_CLOSED,
        TicketStatus.MANUAL_CLOSED,
    }
)


def can_state_transition(current: TicketState, target: TicketState) -> bool:
    if current == target:
        return False
    if current.close_result is CloseResult.MANUAL:
        return False
    if (target.lifecycle != current.lifecycle
            and target.lifecycle not in ALLOWED_LIFECYCLE[current.lifecycle]):
        return False
    if target.queue != current.queue and target.queue not in ALLOWED_QUEUE[current.queue]:
        return False
    if (target.fund_state != current.fund_state
            and target.fund_state not in ALLOWED_FUND[current.fund_state]):
        return False
    return not (
        target.close_result != current.close_result
        and target.close_result not in ALLOWED_CLOSE_RESULT[current.close_result]
    )

def ensure_state_transition(current: TicketState, target: TicketState) -> None:
    """唯一校验出口：逐维度校验，任何一维非法都拒绝整次流转。"""
    if not can_state_transition(current, target):
        raise IllegalTransitionException(
            f"非法状态流转: {current.lifecycle.value}/{current.queue.value}/{current.fund_state.value}/{current.close_result.value} -> {target.lifecycle.value}/{target.queue.value}/{target.fund_state.value}/{target.close_result.value}",
            detail={
                "from": f"{current.lifecycle.value}/{current.queue.value}/{current.fund_state.value}/{current.close_result.value}",
                "to": f"{target.lifecycle.value}/{target.queue.value}/{target.fund_state.value}/{target.close_result.value}",
                "lifecycle": f"{current.lifecycle.value}->{target.lifecycle.value}",
                "queue": f"{current.queue.value}->{target.queue.value}",
                "fund": f"{current.fund_state.value}->{target.fund_state.value}",
            },
        )


def can_transition(current: TicketStatus, target: TicketStatus) -> bool:
    """兼容视图：旧状态枚举之间的流转是否合法。新代码请用 can_state_transition。"""
    return can_state_transition(state_from(current), state_from(target))


def ensure_transition(current: TicketStatus, target: TicketStatus) -> None:
    ensure_state_transition(state_from(current), state_from(target))


# 兼容旧测试/旧代码的白名单展示：由正交规则推导，不单独维护一份。
ALLOWED_TRANSITIONS: dict[TicketStatus, frozenset[TicketStatus]] = {
    status: frozenset(
        target for target in TicketStatus
        if can_transition(status, target)
    )
    for status in TicketStatus
}
