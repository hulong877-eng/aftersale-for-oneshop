"""工单状态的正交模型（唯一来源）。

旧的单字段 TicketStatus 把「处理阶段、处理队列、资金结果、关单结论」混在一起：
状态机白名单组合爆炸，查询条件要枚举 10 个值，超时升级单还会从客服默认视图消失。
这里把四种语义拆开，并保持与旧枚举的双向映射，供外部契约过渡使用。
"""
from dataclasses import dataclass

from app.domain.enums import (
    CloseResult,
    LifecycleStatus,
    QueueStatus,
    TicketFundStatus,
    TicketStatus,
)


@dataclass(frozen=True, slots=True)
class TicketState:
    lifecycle: LifecycleStatus
    queue: QueueStatus
    fund_state: TicketFundStatus
    close_result: CloseResult

    @property
    def is_mapped(self) -> bool:
        """四维组合是否在旧状态映射表内（用于巡检/迁移后断言）"""
        return self in STATUS_BY_STATE

    @property
    def status(self) -> TicketStatus:
        try:
            return STATUS_BY_STATE[self]
        except KeyError:
            # 不再裸抛 KeyError（会让工单每次读取都 500）：
            # 显式区分「数据被写坏」与「流转不合法」，便于巡检与排障
            from app.domain.exceptions import IllegalStateCombinationException

            raise IllegalStateCombinationException(
                "工单状态组合非法",
                detail={
                    "lifecycle": self.lifecycle.value,
                    "queue": self.queue.value,
                    "fund_state": self.fund_state.value,
                    "close_result": self.close_result.value,
                },
            ) from None


# 旧枚举 → 正交状态：映射表是唯一定义，禁止在业务代码里手写 if/else 翻译。
STATE_BY_STATUS: dict[TicketStatus, TicketState] = {
    TicketStatus.INIT: TicketState(LifecycleStatus.NEW, QueueStatus.NONE,
                                   TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.INFO_VERIFY: TicketState(LifecycleStatus.VERIFYING, QueueStatus.NONE,
                                          TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.PROCESSING: TicketState(LifecycleStatus.ADJUDICATING, QueueStatus.NONE,
                                         TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.PENDING_REVIEW: TicketState(LifecycleStatus.ADJUDICATING, QueueStatus.CS,
                                             TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.EXPERT_REVIEW: TicketState(LifecycleStatus.ADJUDICATING, QueueStatus.EXPERT,
                                            TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.FUNDING: TicketState(LifecycleStatus.EXECUTING, QueueStatus.FUND,
                                      TicketFundStatus.PENDING, CloseResult.NONE),
    TicketStatus.RETURN_PENDING: TicketState(LifecycleStatus.EXECUTING, QueueStatus.RETURN,
                                              TicketFundStatus.NONE, CloseResult.NONE),
    TicketStatus.FUND_FAILED: TicketState(LifecycleStatus.EXECUTING, QueueStatus.FUND,
                                          TicketFundStatus.FAILED, CloseResult.NONE),
    TicketStatus.SUCCESS_CLOSED: TicketState(LifecycleStatus.CLOSED, QueueStatus.NONE,
                                             TicketFundStatus.SUCCESS, CloseResult.APPROVED),
    TicketStatus.REJECTED_CLOSED: TicketState(LifecycleStatus.CLOSED, QueueStatus.NONE,
                                              TicketFundStatus.NONE, CloseResult.REJECTED),
    TicketStatus.MANUAL_CLOSED: TicketState(LifecycleStatus.CLOSED, QueueStatus.NONE,
                                            TicketFundStatus.NONE, CloseResult.MANUAL),
}
STATUS_BY_STATE: dict[TicketState, TicketStatus] = {v: k for k, v in STATE_BY_STATUS.items()}

assert len(STATUS_BY_STATE) == len(STATE_BY_STATUS), "正交状态与旧状态不是一一映射"


def state_from(status: TicketStatus | str) -> TicketState:
    return STATE_BY_STATUS[TicketStatus(status)]


def state_to(state: TicketState) -> TicketStatus:
    return STATUS_BY_STATE[state]


def build_state(
    lifecycle: LifecycleStatus | str,
    queue: QueueStatus | str,
    fund_state: TicketFundStatus | str,
    close_result: CloseResult | str,
) -> TicketState:
    return TicketState(
        LifecycleStatus(lifecycle), QueueStatus(queue),
        TicketFundStatus(fund_state), CloseResult(close_result),
    )


def status_from_parts(
    lifecycle: LifecycleStatus | str,
    queue: QueueStatus | str,
    fund_state: TicketFundStatus | str,
    close_result: CloseResult | str,
) -> TicketStatus:
    return state_to(build_state(lifecycle, queue, fund_state, close_result))
