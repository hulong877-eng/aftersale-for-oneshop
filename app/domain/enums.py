"""领域枚举：全系统唯一的状态/类型定义（docs/03 §2-3 的代码化）"""
from enum import StrEnum


class TicketStatus(StrEnum):
    """工单状态的对外展示视图（不再是存储字段）。

    10 个取值混了「处理阶段 / 处理队列 / 资金结果 / 关单结论」四种语义。
    存储层已改为四个正交字段（LifecycleStatus / QueueStatus / TicketFundStatus /
    CloseResult），本枚举是**过渡期的对外视图**：用于 API 契约、审计快照与前端展示。

    现状（诚实记录）：部分守卫仍在用它（aijudge/risk/fund/review 的入口判断），
    等价于「单字段状态机 + 四列存储」，尚未完全迁移到按维度判断。
    新代码禁止再用它做数据库过滤；逐步把守卫替换成 lifecycle/queue 判定。
    """

    INIT = "INIT"  # 已受理待核验
    INFO_VERIFY = "INFO_VERIFY"  # 信息核验中
    PROCESSING = "PROCESSING"  # AI & 风控判定中
    PENDING_REVIEW = "PENDING_REVIEW"  # 人工待复核
    EXPERT_REVIEW = "EXPERT_REVIEW"  # 专家复核中
    FUNDING = "FUNDING"  # 资金执行中
    SUCCESS_CLOSED = "SUCCESS_CLOSED"  # 赔付成功关闭（终态）
    REJECTED_CLOSED = "REJECTED_CLOSED"  # 驳回关闭（终态）
    RETURN_PENDING = "RETURN_PENDING"  # 退货履约中（等寄回/签收，签收通过才打款）
    FUND_FAILED = "FUND_FAILED"  # 资金失败悬单（对账收敛）
    MANUAL_CLOSED = "MANUAL_CLOSED"  # 人工关闭悬单（终态）

    @property
    def is_terminal(self) -> bool:
        # 业务终态（归档由 archived_at 字段承载，与状态正交，不走状态机）
        return self in (
            TicketStatus.SUCCESS_CLOSED,
            TicketStatus.REJECTED_CLOSED,
            TicketStatus.MANUAL_CLOSED,
        )


class LifecycleStatus(StrEnum):
    """工单生命周期：只回答「走到哪一步」，不回答谁在处理、钱怎么样。"""

    NEW = "NEW"  # 新建待核验
    VERIFYING = "VERIFYING"  # 信息核验中
    ADJUDICATING = "ADJUDICATING"  # 判定/复核中
    EXECUTING = "EXECUTING"  # 履约执行中（资金侧）
    CLOSED = "CLOSED"  # 已关闭（终态，关单结论看 close_result）


class QueueStatus(StrEnum):
    """处理队列：只回答「当前责任方是谁」，与生命周期正交。"""

    NONE = "NONE"  # 未分配，系统处理
    CS = "CS"  # 客服队列
    EXPERT = "EXPERT"  # 专家队列
    FUND = "FUND"  # 资金队列
    RETURN = "RETURN"  # 退货履约队列（等买家寄回 / 等仓库签收）


class TicketFundStatus(StrEnum):
    """工单维度的资金状态：与资金流水 FundStatus 分开，表示本轮出款进展。"""

    NONE = "NONE"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class CloseResult(StrEnum):
    """关单结论：只有 lifecycle=CLOSED 时才有意义，申诉重开时重置为 NONE。"""

    NONE = "NONE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    MANUAL = "MANUAL"


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    BLOCK = "BLOCK"


class ClaimType(StrEnum):
    REFUND = "REFUND"  # 退款
    PARTIAL_REFUND = "PARTIAL_REFUND"  # 部分补偿
    RESEND = "RESEND"  # 补发
    CONSULT = "CONSULT"  # 咨询
    COMPLAINT = "COMPLAINT"  # 投诉


class ExpectSolution(StrEnum):
    """用户期望方案（用户填写，与系统裁决 verdict_solution 严格区分）"""

    REFUND_ONLY = "REFUND_ONLY"  # 仅退款（不退货）
    PARTIAL_REFUND = "PARTIAL_REFUND"  # 部分退款
    RETURN_REFUND = "RETURN_REFUND"  # 退货退款
    RESEND = "RESEND"  # 补发换货
    CONSULT = "CONSULT"  # 咨询解答
    COMPLAINT = "COMPLAINT"  # 投诉
    CLAIM = "CLAIM"  # 索赔


# 用户期望方案 → 工单类型（内部判定链路用）
_EXPECT_TO_CLAIM: dict[ExpectSolution, ClaimType] = {
    ExpectSolution.REFUND_ONLY: ClaimType.REFUND,
    ExpectSolution.PARTIAL_REFUND: ClaimType.PARTIAL_REFUND,
    ExpectSolution.RETURN_REFUND: ClaimType.REFUND,
    ExpectSolution.RESEND: ClaimType.RESEND,
    ExpectSolution.CONSULT: ClaimType.CONSULT,
    ExpectSolution.COMPLAINT: ClaimType.COMPLAINT,
    ExpectSolution.CLAIM: ClaimType.COMPLAINT,
}

# 工单类型 → 默认期望方案（老接口兼容 / 未传 expect_solution 时兜底）
_CLAIM_TO_EXPECT: dict[ClaimType, ExpectSolution] = {
    ClaimType.REFUND: ExpectSolution.REFUND_ONLY,
    ClaimType.PARTIAL_REFUND: ExpectSolution.PARTIAL_REFUND,
    ClaimType.RESEND: ExpectSolution.RESEND,
    ClaimType.CONSULT: ExpectSolution.CONSULT,
    ClaimType.COMPLAINT: ExpectSolution.COMPLAINT,
}


def expect_to_claim(expect: ExpectSolution) -> ClaimType:
    return _EXPECT_TO_CLAIM[expect]


def claim_to_expect(claim: ClaimType) -> ExpectSolution:
    return _CLAIM_TO_EXPECT[claim]


class VerdictSolution(StrEnum):
    """裁决方案（对下游履约的结构化契约，资金/物流/通知只读这个，不读用户描述）"""

    APPROVE_REFUND_ONLY = "APPROVE_REFUND_ONLY"  # 同意仅退款
    APPROVE_PARTIAL_REFUND = "APPROVE_PARTIAL_REFUND"  # 同意部分退款
    APPROVE_RETURN_REFUND = "APPROVE_RETURN_REFUND"  # 同意退货退款
    APPROVE_RESEND = "APPROVE_RESEND"  # 同意补发换货
    REJECT = "REJECT"  # 驳回诉求
    GUIDE_RETURN = "GUIDE_RETURN"  # 引导退货退款协商
    CONSULT_ANSWER = "CONSULT_ANSWER"  # 咨询答复
    ESCALATE_LAW = "ESCALATE_LAW"  # 升级法务/专家

    @property
    def is_approve(self) -> bool:
        return self in (
            VerdictSolution.APPROVE_REFUND_ONLY,
            VerdictSolution.APPROVE_PARTIAL_REFUND,
            VerdictSolution.APPROVE_RETURN_REFUND,
            VerdictSolution.APPROVE_RESEND,
        )


class VerdictBy(StrEnum):
    """裁决来源"""

    RULE_ENGINE = "rule_engine"  # 规则引擎自动
    TEMPLATE = "template"  # 模板化决策（简单单）
    AGENT_SHADOW = "agent_shadow"  # Agent 推荐（影子，人工采纳）
    HUMAN_EXPERT = "human_expert"  # 人工/专家


class FreightBear(StrEnum):
    """运费承担方"""

    MERCHANT = "MERCHANT"  # 商家承担
    USER = "USER"  # 用户承担
    NONE = "NONE"  # 不涉及


class SourceChannel(StrEnum):
    """工单来源渠道"""

    FORM = "FORM"  # 表单
    API = "API"  # 接口
    CS_AGENT = "CS_AGENT"  # 客服代建（后续）


class RecommendAction(StrEnum):
    """LLM 推荐动作：只是推荐，不是裁决"""

    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REVIEW = "REVIEW"


class FinalResult(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class OperatorRole(StrEnum):
    """操作者角色：审计中一眼区分人判 / AI 判"""

    BUYER = "BUYER"
    CS = "CS"
    RISK = "RISK"
    FINANCE = "FINANCE"
    ADMIN = "ADMIN"
    SYSTEM_AGENT = "SYSTEM_AGENT"


class FundStatus(StrEnum):
    """资金流水状态：独立于工单状态（docs/03 §2.2）"""

    INIT = "INIT"
    PROCESSING = "PROCESSING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class EvidenceType(StrEnum):
    TEXT = "TEXT"
    IMAGE = "IMAGE"
    CHAT = "CHAT"
    OTHER = "OTHER"


class EventType(StrEnum):
    """领域事件（只保留真正被发布/消费的事件；未落地的事件不要声明）"""

    TICKET_CREATED = "ticket.created"
    INFO_VERIFY_SUCCESS = "ticket.info_verified"
    INFO_VERIFY_FAILED = "ticket.info_verify_failed"
    AI_JUDGE_FINISHED = "ticket.ai_judged"
    TICKET_AGENT_DISPATCHED = "ticket.agent_dispatched"  # 复杂单派发给 Agent 取证
    TICKET_LEGACY_JUDGE = "ticket.legacy_judge"  # shadow 模式下走旧 LLM 单步裁决
    TICKET_PENDING_REVIEW = "ticket.pending_review"
    TICKET_APPROVED = "ticket.approved"
    TICKET_RETURN_RECEIVED = "ticket.return_received"  # 退货签收通过（钱货两清节点）
    TICKET_REJECTED = "ticket.rejected"
    TICKET_APPEALED = "ticket.appealed"
    FUND_CALLBACK_RECEIVED = "fund.callback"
    TICKET_TIMEOUT_ESCALATED = "ticket.timeout_escalated"
    EVIDENCE_RESUBMITTED = "ticket.evidence_resubmitted"


class RouteDecision(StrEnum):
    """分诊路由（docs 分诊层）：LLM 只服务 COMPLEX"""

    SIMPLE = "SIMPLE"  # 模板化处理，零 LLM
    GREY = "GREY"  # 灰区：直接轻人工，零 LLM
    COMPLEX = "COMPLEX"  # 复杂纠纷：Agent 多步取证


class SampleLabelType(StrEnum):
    LLM_MISJUDGE = "llm_misjudge"
    WOOL_ATTACK = "wool_attack"
