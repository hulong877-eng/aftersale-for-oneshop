"""领域异常分层（docs/03 §7）：业务异常可展示给用户，外部/系统异常单独埋点告警"""
from typing import Any


class DomainException(Exception):
    """业务领域异常基类：message 可直接展示给用户

    retryable：是否可安全重试（由异常自身声明，worker 统一分类，无需逐类型特判）。
    """

    code: str = "DOMAIN_ERROR"
    retryable: bool = False

    def __init__(self, message: str, code: str | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.detail = detail


class IllegalTransitionException(DomainException):
    """工单状态非法跳变：禁止从当前状态流转到目标状态"""

    code = "ILLEGAL_TRANSITION"


class OptimisticLockException(DomainException):
    """乐观锁冲突：并发变更工单失败（version 不匹配）——可重试竞争，不是脏数据"""

    code = "OPTIMISTIC_LOCK_CONFLICT"
    retryable = True


class ForbiddenException(DomainException):
    """越权访问：买家访问他人工单、客服处理未分配工单等（埋点告警）"""

    code = "FORBIDDEN"


class BusinessRuleViolation(DomainException):
    """业务硬规则校验失败：超时效、重复工单、赔付超限额等"""

    code = "BUSINESS_RULE_VIOLATION"


class TicketNotFoundException(DomainException):
    code = "TICKET_NOT_FOUND"


class ExternalDependencyException(Exception):
    """外部依赖异常（订单/LLM/资金超时等）：触发降级策略，不直接给用户看原始错误"""

    def __init__(self, dependency: str, message: str, retryable: bool = True) -> None:
        super().__init__(f"[{dependency}] {message}")
        self.dependency = dependency
        self.retryable = retryable


class EventStaleException(Exception):
    """过期事件：事件时间早于工单当前状态，直接丢弃"""


class RateLimitedException(DomainException):
    """限流拒绝（令牌桶/防刷）：映射 HTTP 429"""

    code = "RATE_LIMITED"


class AuditTamperException(DomainException):
    """审计日志被修改/删除：只追加不变量被破坏，必须大声失败。"""

    code = "AUDIT_TAMPER"


class PayoutGuardRejected(BusinessRuleViolation):
    """资金守门拒绝：订单剩余额度/日额度/黑名单/熔断等硬边界不满足。"""

    code = "PAYOUT_GUARD_REJECTED"


class IllegalStateCombinationException(DomainException):
    """四个正交状态维度组合非法（不在映射表内）。

    单独成一个异常，是为了把「字典查不到」和「状态流转不合法」区分开：
    前者说明数据被写坏了（脚本/手工 SQL/迁移），必须显式暴露并可被巡检发现。
    """

    code = "ILLEGAL_STATE_COMBINATION"
    retryable = False
