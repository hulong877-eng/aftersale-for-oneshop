"""工单聚合根（domain 层纯 Python 实现，不含 ORM 细节；持久化映射在 infrastructure 层）"""
from __future__ import annotations

from dataclasses import InitVar, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.time import utc_now
from app.domain.enums import (
    ClaimType,
    CloseResult,
    ExpectSolution,
    FinalResult,
    LifecycleStatus,
    OperatorRole,
    QueueStatus,
    RecommendAction,
    RiskLevel,
    TicketFundStatus,
    TicketStatus,
    VerdictSolution,
)
from app.domain.ticket.state import TicketState, state_from, state_to
from app.domain.ticket.state_machine import ensure_state_transition

# 工单超时时长：进入 PENDING_REVIEW 后超时未处理 → 自动升级专家
REVIEW_TIMEOUT = timedelta(hours=4)
# 专家复核超时时长：EXPERT_REVIEW 亦受 SLA 约束，超时触发告警（已无更高层可升级）
EXPERT_REVIEW_TIMEOUT = timedelta(hours=24)

# SLA 是工单状态的不变量，而不是某个 handler 的局部逻辑：
# 所有非终态都有 deadline，超时统一由 escalation 任务扫描，避免 INIT/FUNDING 静默饿死。
SLA_BY_STATUS: dict[TicketStatus, timedelta] = {
    TicketStatus.INIT: timedelta(minutes=5),
    TicketStatus.INFO_VERIFY: timedelta(minutes=5),
    TicketStatus.PROCESSING: timedelta(minutes=30),
    TicketStatus.PENDING_REVIEW: REVIEW_TIMEOUT,
    TicketStatus.EXPERT_REVIEW: EXPERT_REVIEW_TIMEOUT,
    TicketStatus.RETURN_PENDING: timedelta(days=14),  # 退货履约：等买家寄回
    TicketStatus.FUNDING: timedelta(hours=1),
    TicketStatus.FUND_FAILED: timedelta(hours=1),
}

# 金额字段：统一 Decimal，避免 float 二进制误差渗入资损链路
_MONEY_FIELDS = frozenset({"claim_amount", "approve_amount", "user_want_amount"})

# 审计哈希链的起点：工单头指针从这里开始，链路缺行/改行都能被重算发现
AUDIT_GENESIS_HASH = "0" * 64


def _utcnow() -> datetime:
    return utc_now()


@dataclass(slots=True)
class Ticket:
    """工单聚合根：一切操作最终都是变更它的状态、资产与审计记录"""

    ticket_id: str
    apply_no: str
    order_id: str
    buyer_id: str
    claim_type: ClaimType
    claim_amount: Decimal
    # 用户诉求区（用户填写）
    subject: str | None = None
    user_description: str | None = None
    expect_solution: ExpectSolution | None = None
    user_want_amount: Decimal | None = None
    user_contact: str | None = None
    source_channel: str = "FORM"
    submit_ip: str | None = None
    # 商品&物流（核验阶段从订单快照回填）
    sku_id: str | None = None
    sku_name: str | None = None
    buy_time: datetime | None = None
    sign_time: datetime | None = None
    logistics_no: str | None = None
    is_manual_logistics: bool = False
    # 分诊/风控标记
    risk_tags: list[str] | None = None
    # 四个正交状态字段是唯一事实来源；status 只是对外展示的兼容视图（InitVar 不落库）
    lifecycle: LifecycleStatus = LifecycleStatus.NEW
    queue: QueueStatus = QueueStatus.NONE
    fund_state: TicketFundStatus = TicketFundStatus.NONE
    close_result: CloseResult = CloseResult.NONE
    # 旧枚举入参：一次性展开成四维状态（仅用于构造，不落库、不暴露为属性）
    status_in: InitVar[TicketStatus | str | None] = None
    risk_level: RiskLevel = RiskLevel.LOW
    recommend_result: RecommendAction | None = None
    final_result: FinalResult | None = None
    route: str | None = None  # 分诊路由：SIMPLE/GREY/COMPLEX
    route_reason: dict | None = None  # 路由判定依据
    # 裁决方案区（对下游履约的结构化契约）
    verdict_solution: VerdictSolution | None = None
    verdict_by: str | None = None
    verdict_note: str | None = None
    verdict_at: datetime | None = None
    # 履约执行区
    fund_flow_id: str | None = None
    logistics_action: list[str] | None = None
    logistics_result: dict | None = None
    warehouse_check_result: str | None = None
    freight_bear: str | None = None
    approve_amount: Decimal = Decimal("0")
    appeal_count: int = 0
    assigned_cs_id: str | None = None
    prompt_version: str | None = None
    trace_id: str = ""
    audit_seq: int = 0
    audit_head_hash: str = AUDIT_GENESIS_HASH
    is_high_risk: int = 0
    risk_source: str | None = None
    expert_flag: int = 0
    expire_time: datetime | None = None
    final_close_reason: str | None = None
    version: int = 0
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)
    closed_at: datetime | None = None

    @property
    def status(self) -> TicketStatus:
        """对外状态视图：由四个正交字段推导，只读、不存储、不可直接赋值。"""
        return state_to(
            TicketState(self.lifecycle, self.queue, self.fund_state, self.close_result)
        )

    def __post_init__(self, status_in: TicketStatus | str | None) -> None:
        """枚举字段容错 + 旧 status 入参一次性展开为正交字段。"""
        if isinstance(self.claim_type, str):
            self.claim_type = ClaimType(self.claim_type)
        if status_in is not None:
            target = state_from(TicketStatus(status_in))
            self.lifecycle = target.lifecycle
            self.queue = target.queue
            self.fund_state = target.fund_state
            self.close_result = target.close_result
        self.lifecycle = LifecycleStatus(self.lifecycle)
        self.queue = QueueStatus(self.queue)
        self.fund_state = TicketFundStatus(self.fund_state)
        self.close_result = CloseResult(self.close_result)
        if isinstance(self.risk_level, str):
            self.risk_level = RiskLevel(self.risk_level)
        if isinstance(self.final_result, str):
            self.final_result = FinalResult(self.final_result)
        if isinstance(self.recommend_result, str):
            self.recommend_result = RecommendAction(self.recommend_result)
        if isinstance(self.expect_solution, str):
            self.expect_solution = ExpectSolution(self.expect_solution)
        if isinstance(self.verdict_solution, str):
            self.verdict_solution = VerdictSolution(self.verdict_solution)
        # 金额字段统一 Decimal：容忍调用方传 int/float/str，经 str 归一化避免 float 二进制误差
        for name in _MONEY_FIELDS:
            value = getattr(self, name)
            if value is not None and not isinstance(value, Decimal):
                setattr(self, name, Decimal(str(value)))
        if self.expire_time is None and self.status in SLA_BY_STATUS:
            self.expire_time = self.created_at + SLA_BY_STATUS[self.status]

    def transition(
        self,
        target: TicketStatus,
        operator_id: str,
        operator_role: OperatorRole,
        **changes: object,
    ) -> dict[str, object]:
        """状态变更统一入口：
        1. 把旧枚举目标展开成正交状态，逐维度校验（禁止跳变）
        2. 应用四个维度与额外变更字段
        3. 版本 +1（乐观锁）、更新时间戳
        4. 返回审计所需的变更信息（before/after 快照由调用方落库）
        """
        before_state = TicketState(self.lifecycle, self.queue, self.fund_state,
                                   self.close_result)
        target_state = state_from(target)
        ensure_state_transition(before_state, target_state)
        before = self.snapshot()
        self.lifecycle = target_state.lifecycle
        self.queue = target_state.queue
        self.fund_state = target_state.fund_state
        self.close_result = target_state.close_result
        for key, value in changes.items():
            if not hasattr(self, key):
                raise AttributeError(f"工单无字段: {key}")
            # 枚举字段强制转换（调用方允许传字符串值）
            if key == "final_result" and isinstance(value, str):
                value = FinalResult(value)
            elif key == "risk_level" and isinstance(value, str):
                value = RiskLevel(value)
            elif key in _MONEY_FIELDS and value is not None and not isinstance(value, Decimal):
                value = Decimal(str(value))
            setattr(self, key, value)
        self.updated_at = _utcnow()
        self.version += 1
        if target.is_terminal:
            self.closed_at = self.updated_at
            self.expire_time = None
        elif "expire_time" not in changes:
            # 未在调用点显式给定时，由状态自身决定 SLA（避免每个 handler 各写一份）
            self.expire_time = self.updated_at + SLA_BY_STATUS[target]
        return {"from": before["status"], "to": target.value, "operator": operator_id,
                "operator_role": operator_role.value}

    def snapshot(self) -> dict[str, object]:
        """审计快照（before/after 复用）"""
        return {
            "ticket_id": self.ticket_id,
            "status": self.status.value,
            "lifecycle": self.lifecycle.value,
            "queue": self.queue.value,
            "fund_state": self.fund_state.value,
            "close_result": self.close_result.value,
            "risk_level": self.risk_level.value,
            "route": self.route,
            "claim_amount": str(self.claim_amount),
            "approve_amount": str(self.approve_amount),
            "appeal_count": self.appeal_count,
            "assigned_cs_id": self.assigned_cs_id,
            "version": self.version,
            "updated_at": self.updated_at.isoformat(),
        }

    def touch(self) -> None:
        """无状态变更的内容更新（如记录 LLM 推荐结果）：
        同样走乐观锁版本保护 —— 版本 +1，防止并发覆盖。
        """
        self.updated_at = _utcnow()
        self.version += 1

    def enter_review_queue(self, operator_id: str, operator_role: OperatorRole) -> None:
        """进入人工复核：设置超时时间（超时任务扫描 expire_time 自动升级专家）"""
        self.transition(
            TicketStatus.PENDING_REVIEW,
            operator_id,
            operator_role,
            expire_time=_utcnow() + REVIEW_TIMEOUT,
        )

    def enter_expert_review(self, operator_id: str, operator_role: OperatorRole) -> None:
        """进入专家复核：同样受 SLA 约束，超时触发告警（已无更高层可升级，见 ops.escalation）"""
        self.transition(
            TicketStatus.EXPERT_REVIEW,
            operator_id,
            operator_role,
            expire_time=_utcnow() + EXPERT_REVIEW_TIMEOUT,
        )

    def is_stale_event(self, event_time: datetime) -> bool:
        """晚到消息保护：事件时间早于工单最近变更 → 过期，直接丢弃。

        1 秒容差：容忍跨进程时钟微小偏差与存储精度截断
        （MySQL DATETIME(6) 之前存在四舍五入导致的误判，见 models.DT 注释）。
        """
        return event_time < self.updated_at - timedelta(seconds=1)

