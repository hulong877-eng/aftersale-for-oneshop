"""ORM 模型（SQLAlchemy 2.0 typed 风格）—— docs/03 §4 数据库设计的落点。

时间统一存 UTC naive（MySQL/SQLite 兼容），仓库层负责与 domain 层的 aware datetime 转换。
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.dialects.mysql import DATETIME as MYSQL_DATETIME
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.domain.enums import (
    CloseResult,
    LifecycleStatus,
    QueueStatus,
    RiskLevel,
    TicketFundStatus,
    TicketStatus,
)
from app.domain.ticket.state import state_from, status_from_parts
from app.domain.ticket.ticket import AUDIT_GENESIS_HASH
from app.infrastructure.db import Base

# MySQL DATETIME 秒级精度会四舍五入（:29.789 → :30），导致晚到消息防护误判：
# 事件时间戳保留微秒而工单 updated_at 被进位 → 事件"早于"工单 → 被静默丢弃。
# 统一使用 DATETIME(6) 微秒精度（SQLite 原生微秒，不受影响）。
DT = DateTime().with_variant(MYSQL_DATETIME(fsp=6), "mysql")
def utcnow_naive() -> datetime:
    # 单一时间源：统一从 core.time 取，避免散落 datetime.now(UTC).replace(...)
    from app.core.time import utc_now_naive

    return utc_now_naive()


class TicketModel(Base):
    __tablename__ = "ticket"

    ticket_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    apply_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    order_id: Mapped[str] = mapped_column(String(32), index=True)
    buyer_id: Mapped[str] = mapped_column(String(32), index=True)
    claim_type: Mapped[str] = mapped_column(String(32))
    claim_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    # ---- 用户诉求区（用户填写，与裁决区严格分离）----
    subject: Mapped[str | None] = mapped_column(String(200))  # 简短标题
    user_description: Mapped[str | None] = mapped_column(Text)  # 用户文字描述
    expect_solution: Mapped[str | None] = mapped_column(String(32))  # 期望方案 enum
    user_want_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))  # 期望金额
    user_contact: Mapped[str | None] = mapped_column(String(32))  # 联系手机（脱敏）
    source_channel: Mapped[str] = mapped_column(String(16), default="FORM")  # 来源渠道
    submit_ip: Mapped[str | None] = mapped_column(String(64))
    # ---- 商品&物流信息（核验阶段从订单快照回填）----
    sku_id: Mapped[str | None] = mapped_column(String(64))
    sku_name: Mapped[str | None] = mapped_column(String(200))
    buy_time: Mapped[datetime | None] = mapped_column(DT)
    sign_time: Mapped[datetime | None] = mapped_column(DT)  # 签收时间（质保判断）
    logistics_no: Mapped[str | None] = mapped_column(String(64))
    is_manual_logistics: Mapped[int] = mapped_column(Integer, default=0)  # 用户手填物流（可信度低）
    # ---- 分诊/风控标记区 ----
    # 兜底标记：高危（覆盖拦截/大额/黑名单）与专家复核
    is_high_risk: Mapped[int] = mapped_column(Integer, default=0, index=True)
    risk_source: Mapped[str | None] = mapped_column(String(32))
    expert_flag: Mapped[int] = mapped_column(Integer, default=0, index=True)
    risk_tags: Mapped[list | None] = mapped_column(JSON)  # 质保外/重复申请/大额索赔/高危投诉
    # 正交状态字段：生命周期 / 队列 / 资金 / 关单结论，各自独立索引与独立流转规则
    lifecycle: Mapped[str] = mapped_column(
        String(16), index=True, default=LifecycleStatus.NEW.value
    )
    queue: Mapped[str] = mapped_column(
        String(16), index=True, default=QueueStatus.NONE.value
    )
    fund_state: Mapped[str] = mapped_column(
        String(16), index=True, default=TicketFundStatus.NONE.value
    )
    close_result: Mapped[str] = mapped_column(
        String(16), default=CloseResult.NONE.value
    )
    risk_level: Mapped[str] = mapped_column(String(16), default=RiskLevel.LOW.value)
    recommend_result: Mapped[str | None] = mapped_column(String(16))
    final_result: Mapped[str | None] = mapped_column(String(16))
    route: Mapped[str | None] = mapped_column(String(16))  # 分诊路由：SIMPLE/GREY/COMPLEX
    route_reason: Mapped[dict | None] = mapped_column(JSON)  # 路由判定依据（命中特征/分值）
    # ---- 裁决方案区（对下游履约的结构化契约）----
    verdict_solution: Mapped[str | None] = mapped_column(String(32))
    verdict_by: Mapped[str | None] = mapped_column(String(16))
    verdict_note: Mapped[str | None] = mapped_column(Text)
    verdict_at: Mapped[datetime | None] = mapped_column(DT)
    # ---- 履约执行区（资金/物流回填）----
    fund_flow_id: Mapped[str | None] = mapped_column(String(64))  # 资金流水号投影
    logistics_action: Mapped[list | None] = mapped_column(JSON)  # 取消出库/上门取件/补发
    logistics_result: Mapped[dict | None] = mapped_column(JSON)
    warehouse_check_result: Mapped[str | None] = mapped_column(String(64))  # 仓库质检结果
    freight_bear: Mapped[str | None] = mapped_column(String(16))  # 运费承担方
    approve_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    appeal_count: Mapped[int] = mapped_column(Integer, default=0)
    assigned_cs_id: Mapped[str | None] = mapped_column(String(32))
    prompt_version: Mapped[str | None] = mapped_column(String(16))
    trace_id: Mapped[str] = mapped_column(String(32), index=True)
    # 审计链头指针：与审计表逐行哈希配合，删尾行也能被发现
    audit_seq: Mapped[int] = mapped_column(Integer, default=0)
    audit_head_hash: Mapped[str] = mapped_column(
        String(64), default=AUDIT_GENESIS_HASH
    )
    expire_time: Mapped[datetime | None] = mapped_column(DT)
    final_close_reason: Mapped[str | None] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=0)  # 乐观锁
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    closed_at: Mapped[datetime | None] = mapped_column(DT)
    archived_at: Mapped[datetime | None] = mapped_column(DT)  # 冷热分离：归档时间（热查询过滤）
    # 未关闭工单的同订单唯一键：订单号在未关闭时非空且唯一，DB 层兜底防重复建单
    open_order_key: Mapped[str | None] = mapped_column(String(32))
    __table_args__ = (
        Index("ux_ticket_open_order_key", "open_order_key", unique=True),
        # 热查询按 (买家, 是否归档, 创建时间) 过滤；缺这个索引会让归档后的历史行继续拖慢列表
        Index("ix_ticket_buyer_archive_created", "buyer_id", "archived_at", "created_at"),
    )

    @property
    def status(self) -> str:
        """兼容视图：由正交字段推导，不是列，任何写入都不会产生第二个事实来源。"""
        return status_from_parts(
            self.lifecycle, self.queue, self.fund_state, self.close_result
        ).value

    @status.setter
    def status(self, value: str | TicketStatus) -> None:
        state = state_from(TicketStatus(value))
        self.lifecycle = state.lifecycle.value
        self.queue = state.queue.value
        self.fund_state = state.fund_state.value
        self.close_result = state.close_result.value

    evidences: Mapped[list["EvidenceModel"]] = relationship(
        back_populates="ticket", cascade="all, delete-orphan"
    )
    audit_logs: Mapped[list["AuditLogModel"]] = relationship(back_populates="ticket")


class EvidenceModel(Base):
    """证据只增不改：每次补充新增一条记录，禁止覆盖旧证据（审计溯源）"""

    __tablename__ = "ticket_evidence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("ticket.ticket_id"), index=True)
    seq_no: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    file_urls: Mapped[list | None] = mapped_column(JSON)
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)

    ticket: Mapped[TicketModel] = relationship(back_populates="evidences")

    __table_args__ = (UniqueConstraint("ticket_id", "seq_no", name="uq_evidence_ticket_seq"),)


class AuditLogModel(Base):
    """审计快照：每次状态/金额/操作变更一条 before/after 快照（docs/03 §2.2）"""

    __tablename__ = "ticket_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(ForeignKey("ticket.ticket_id"), index=True)
    action: Mapped[str] = mapped_column(String(32))
    from_status: Mapped[str | None] = mapped_column(String(32))
    to_status: Mapped[str | None] = mapped_column(String(32))
    before_json: Mapped[dict | None] = mapped_column(JSON)
    after_json: Mapped[dict | None] = mapped_column(JSON)
    operator_id: Mapped[str] = mapped_column(String(32))
    operator_role: Mapped[str] = mapped_column(String(16))
    llm_raw_json: Mapped[dict | None] = mapped_column(JSON)
    rule_hits_json: Mapped[list | None] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(String(32))
    # 链式哈希：每行带上一条的哈希，任何中间改动都会让后续校验失败
    seq_no: Mapped[int] = mapped_column(Integer, default=0)
    prev_hash: Mapped[str] = mapped_column(String(64), default=AUDIT_GENESIS_HASH)
    entry_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)

    ticket: Mapped[TicketModel] = relationship(back_populates="audit_logs")

    __table_args__ = (
        Index("uq_audit_ticket_seq", "ticket_id", "seq_no", unique=True),
    )


class SysUserModel(Base):
    """内部员工（客服/风控/财务/管理员）：买家鉴权走 Mock 用户中心，不进此表"""

    __tablename__ = "sys_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class BuyerAccountModel(Base):
    """买家本地账号（演示期）：status=ACTIVE/DISABLED，停用后 ≤30s 内 token 失效。

    生产环境买家身份由用户中心认证；本地账号是演示期的吊销面（dev token 也会幂等建号）。
    """

    __tablename__ = "buyer_account"

    buyer_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    password_hash: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class EvidenceFileRefModel(Base):
    """证据文件全局唯一引用：同一个 URL 只能被一个工单使用（防「一张图到处赔」）。

    以主键唯一约束替代原来的全表 JSON 扫描，写入边界直接拒绝复用。
    """

    __tablename__ = "evidence_file_ref"

    url: Mapped[str] = mapped_column(String(512), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class OrderSnapshotModel(Base):
    """信息核验快照：工单生命周期内不重复调上游（docs/03 §2.2）"""

    __tablename__ = "ticket_order_snapshot"

    ticket_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("ticket.ticket_id"), primary_key=True
    )
    order_json: Mapped[dict | None] = mapped_column(JSON)
    user_json: Mapped[dict | None] = mapped_column(JSON)
    verify_result_json: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class EventDedupModel(Base):
    """消费幂等：去重键 = (event_id, consumer)，同一事件被多个队列 fanout 消费时互不干扰"""

    __tablename__ = "event_dedup"

    event_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    consumer: Mapped[str] = mapped_column(String(32), primary_key=True)
    consumed_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketEventOutboxModel(Base):
    """事务性发件箱：工单写入与事件登记同事务提交，投递失败由定时任务重投。

    MQ 抖动/发布失败时事件不丢（消费者按 (event_id, consumer) 去重，重复投递无副作用）。
    """

    __tablename__ = "ticket_event_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(32), unique=True)
    event_type: Mapped[str] = mapped_column(String(32))
    ticket_id: Mapped[str] = mapped_column(String(32), index=True)
    routing_key: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    sent_at: Mapped[datetime | None] = mapped_column(DT)
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DT)  # 重试耗尽：转死事件（可人工重投）
    next_retry_at: Mapped[datetime | None] = mapped_column(DT)  # 指数退避：早于此刻不投递

    __table_args__ = (Index("ix_outbox_pending", "sent_at", "dead_lettered_at"),)
class UserRiskModel(Base):
    """用户风险画像：风控维护，每次工单进入风控阶段拉取评估（docs/03 §2.2）"""

    __tablename__ = "user_risk"

    buyer_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    risk_level: Mapped[str] = mapped_column(String(16), default=RiskLevel.LOW.value)
    tags: Mapped[list | None] = mapped_column(JSON)
    total_appeal_count: Mapped[int] = mapped_column(Integer, default=0)
    total_payout: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    today_payout: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    last_payout_date: Mapped[str | None] = mapped_column(String(10))  # 当日累计归零依据（UTC 日期）
    remark: Mapped[str | None] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, onupdate=utcnow_naive)


class SampleLabelModel(Base):
    """人工打标样本：llm_misjudge / wool_attack 回流优化提示词与规则（docs/03 §2.2）"""

    __tablename__ = "sample_label"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), index=True)
    label_type: Mapped[str] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    labeled_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class CsAssignModel(Base):
    """客服分配：同一工单同一时刻只有一个有效分配（docs/03 §2.2）"""

    __tablename__ = "cs_assign"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    cs_id: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    assigned_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class FundRecordModel(Base):
    """资金流水：独立于工单（工单 ≠ 资金成功），fund_id 即幂等号（docs/03 §2.2）

    appeal_seq：申诉轮次。幂等键从「每工单一条」升级为「每工单每轮一条」，
    避免申诉重开后复用旧流水导致重复/卡死。
    """

    __tablename__ = "fund_record"
    __table_args__ = (
        Index("uq_fund_ticket_attempt", "ticket_id", "appeal_seq", unique=True),
    )

    fund_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(String(32), index=True)
    order_id: Mapped[str] = mapped_column(String(32))
    appeal_seq: Mapped[int] = mapped_column(Integer, default=0)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    status: Mapped[str] = mapped_column(String(16), default="INIT", index=True)
    callback_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    callback_raw: Mapped[dict | None] = mapped_column(JSON)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)  # 发起失败次数（成功发出不计入）
    next_retry_at: Mapped[datetime | None] = mapped_column(DT, nullable=True)  # 发起侧指数退避下次重试时间
    paid_at: Mapped[datetime | None] = mapped_column(DT)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow_naive, onupdate=utcnow_naive
    )


class SettlementLedgerModel(Base):
    """结算账本：按「订单」和「用户+自然日」两个维度记录额度。

    根因修复：审批时预占、成功时确认、失败关闭时释放。任何裁决通道都必须先过账本，
    不再依赖到账后累加的 user_risk.today_payout，也不再以工单/申诉轮次作为资金边界。
    """

    __tablename__ = "settlement_ledger"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)  # ORDER / BUYER_DAY
    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    settled_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, onupdate=utcnow_naive)


class SettlementReservationModel(Base):
    """资金授权（预占）：工单 + 裁决轮次唯一，资金执行只认有效授权。"""

    __tablename__ = "settlement_reservation"

    ticket_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    round_no: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[str] = mapped_column(String(32), index=True)
    buyer_id: Mapped[str] = mapped_column(String(32), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="RESERVED", index=True)
    fund_id: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    confirmed_at: Mapped[datetime | None] = mapped_column(DT)
    released_at: Mapped[datetime | None] = mapped_column(DT)


class NotifyRecordModel(Base):
    """通知记录：弱一致，允许丢失（工单查询兜底），失败有限重试（docs/03 模块8）"""

    __tablename__ = "notify_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), index=True)
    buyer_id: Mapped[str] = mapped_column(String(32))
    type: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING/SENT/FAILED
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class OpsStateModel(Base):
    """运维开关/熔断等级：key-value 单行（docs/03 §7 熔断与降级）"""

    __tablename__ = "ops_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(256))
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class RiskRuleConfigModel(Base):
    """风控规则运行时配置（docs 高并发章节「规则可配置」）：阈值/开关灰度，无需发版"""

    __tablename__ = "risk_rule_config"

    rule_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    params: Mapped[dict | None] = mapped_column(JSON)  # 如 {"max_amount": 100}
    enabled: Mapped[bool] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, onupdate=utcnow_naive)


class RiskRuleChangeModel(Base):
    """规则阈值变更留痕：谁、何时、把什么从多少改成多少（事后追责用）"""

    __tablename__ = "risk_rule_change"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_code: Mapped[str] = mapped_column(String(32), index=True)
    old_params: Mapped[dict | None] = mapped_column(JSON)
    new_params: Mapped[dict | None] = mapped_column(JSON)
    old_enabled: Mapped[bool | None] = mapped_column(Integer)
    new_enabled: Mapped[bool | None] = mapped_column(Integer)
    changed_by: Mapped[str] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(String(200))
    changed_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, index=True)


class EvalReportModel(Base):
    """LLM 评估报告（一致率/转人工率/错判数，滚动 24h，评估任务每小时更新）"""

    __tablename__ = "eval_report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_date: Mapped[str] = mapped_column(String(10), unique=True)  # YYYY-MM-DD
    judged_total: Mapped[int] = mapped_column(Integer, default=0)
    auto_closed_total: Mapped[int] = mapped_column(Integer, default=0)
    transfer_total: Mapped[int] = mapped_column(Integer, default=0)
    agree_rate: Mapped[float] = mapped_column(Numeric(5, 4), default=0)
    misjudge_total: Mapped[int] = mapped_column(Integer, default=0)
    payout_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketAgentEvidenceModel(Base):
    """Agent 取证包（复杂纠纷单）：跨订单/物流/历史/知识库证据 + 引用来源，供人工复核"""

    __tablename__ = "ticket_agent_evidence"

    ticket_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("ticket.ticket_id"), primary_key=True
    )
    # 按轮次留档：申诉重开后再取证不会覆盖上一轮，复盘能看到每一轮的证据包
    round_no: Mapped[int] = mapped_column(Integer, primary_key=True, default=0)
    pack: Mapped[dict | None] = mapped_column(JSON)  # {order, logistics, history, kb_hits, summary}
    model: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketAgentRunModel(Base):
    """Agent 运行实例（一次取证循环）：一个工单每轮申诉一条，步骤明细见 ticket_agent_step。

    为什么单独建表而不塞工单四维：Agent 是可重放的「过程」，工单状态是业务「结果」，
    混在一起会让状态组合爆炸；这里用独立子实体，工单维度完全不动。
    """

    __tablename__ = "ticket_agent_run"
    __table_args__ = (
        UniqueConstraint("ticket_id", "round_no", name="uq_agent_run_ticket_round"),
        Index("ix_agent_run_status_started", "status", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), ForeignKey("ticket.ticket_id"), index=True)
    round_no: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="RUNNING")  # RUNNING/DONE/FAILED
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    deadline_at: Mapped[datetime | None] = mapped_column(DT)  # 预算截止：超时即收敛转人工
    model: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(16))
    error: Mapped[str | None] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    finished_at: Mapped[datetime | None] = mapped_column(DT)


class TicketAgentStepModel(Base):
    """Agent 单步取证（工具调用）：幂等键 (run_id, step_no)，重投不重复执行。"""

    __tablename__ = "ticket_agent_step"
    __table_args__ = (UniqueConstraint("run_id", "step_no", name="uq_agent_step_run_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ticket_agent_run.id"), index=True
    )
    step_no: Mapped[int] = mapped_column(Integer)
    tool: Mapped[str] = mapped_column(String(32))
    args_hash: Mapped[str | None] = mapped_column(String(64))  # 参数指纹：同参数去重
    args_json: Mapped[dict | None] = mapped_column(JSON)
    result_json: Mapped[dict | None] = mapped_column(JSON)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketVerdictBundleModel(Base):
    """裁决快照包：裁决那一刻固化的全部卷宗（不可修改），复审/申诉新增记录不覆盖

    包含：用户诉求、证据清单、订单快照、物流快照、知识库命中、裁决依据（verdict_*）。
    """

    __tablename__ = "ticket_verdict_bundle"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), ForeignKey("ticket.ticket_id"), index=True)
    round_no: Mapped[int] = mapped_column(Integer, default=0)  # 所属申诉轮次
    bundle: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketRoundModel(Base):
    """裁决轮次实体：每轮（含申诉重开）的裁决/履约结论独立成行，历史不覆盖。

    ticket.verdict_* 仍作为「当前轮」的冗余投影供查询/UI 直读，
    本表是逐轮真相源（申诉 = 新增一轮，天然无需手工擦字段）。
    """

    __tablename__ = "ticket_round"
    __table_args__ = (UniqueConstraint("ticket_id", "round_no", name="uq_ticket_round_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), ForeignKey("ticket.ticket_id"), index=True)
    round_no: Mapped[int] = mapped_column(Integer, default=0)
    verdict_solution: Mapped[str | None] = mapped_column(String(32))
    verdict_by: Mapped[str | None] = mapped_column(String(16))
    verdict_note: Mapped[str | None] = mapped_column(Text)
    verdict_at: Mapped[datetime | None] = mapped_column(DT)
    approve_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    fund_flow_id: Mapped[str | None] = mapped_column(String(64))
    freight_bear: Mapped[str | None] = mapped_column(String(16))
    final_result: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class RouteConfigModel(Base):
    """分诊路由配置（阈值/权重/高危词/开关，运行时调整无需发版）"""

    __tablename__ = "route_config"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)  # 固定 "route"
    params: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, onupdate=utcnow_naive)


@event.listens_for(Session, "before_flush")
def _audit_log_is_append_only(session: Session, _flush_context, _instances) -> None:
    """应用侧只追加约束：审计行一旦落库，任何 UPDATE/DELETE 都直接失败。

    数据库侧还有 BEFORE UPDATE/DELETE 触发器兜底（见迁移），
    两层都防是因为「有数据库写权限的人改审计」正是要防的威胁模型。
    """
    from app.domain.exceptions import AuditTamperException

    for obj in session.dirty:
        if isinstance(obj, AuditLogModel) and session.is_modified(obj, include_collections=False):
            raise AuditTamperException("审计日志只允许追加，禁止修改")
    for obj in session.deleted:
        if isinstance(obj, AuditLogModel):
            raise AuditTamperException("审计日志只允许追加，禁止删除")

class TicketAfterSaleRequestModel(Base):
    """售后申请（用户诉求）子实体：入口维度的结构化真相源。

    与 ticket 1:1。把「售后类型 / 是否收到货 / 退货原因 / 退货件数 /
    退款金额与退回渠道 / 寄件方案 / 协议签署」从工单的四十多个平铺字段里
    独立出来，下游（分诊、风控、资金护栏、履约）只读结构化信号，
    不再从自由文本猜责任归属。
    """

    __tablename__ = "ticket_after_sale_request"

    ticket_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("ticket.ticket_id"), primary_key=True
    )
    after_sale_type: Mapped[str] = mapped_column(String(16))       # REFUND / RETURN_REFUND
    goods_received: Mapped[bool] = mapped_column(Boolean, default=True)
    reason_code: Mapped[str] = mapped_column(String(32))
    reason_group: Mapped[str] = mapped_column(String(16), index=True)  # MERCHANT / USER
    return_quantity: Mapped[int] = mapped_column(Integer, default=1)
    refund_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    refund_channel: Mapped[str] = mapped_column(String(32), default="ORIGINAL")
    shipping: Mapped[dict | None] = mapped_column(JSON)  # 寄件方案（仅退货退款）
    agreement_accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    agreement_version: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)

class TicketReturnShipmentModel(Base):
    """退货履约（仅退货退款）：寄回 → 签收 → 核验，签收通过才允许打款。

    与 ticket 按「轮次」1:1（同一工单申诉重开会新增轮次，各自独立退货）。
    状态机：PENDING（待寄回）→ SHIPPED（已寄出）→ RECEIVED（签收通过）/ REJECTED（拒收）
    """

    __tablename__ = "ticket_return_shipment"
    __table_args__ = (UniqueConstraint("ticket_id", "round_no", name="uq_return_ticket_round"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), ForeignKey("ticket.ticket_id"), index=True)
    round_no: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    carrier: Mapped[str | None] = mapped_column(String(32))
    tracking_no: Mapped[str | None] = mapped_column(String(64))
    submitted_at: Mapped[datetime | None] = mapped_column(DT)
    received_at: Mapped[datetime | None] = mapped_column(DT)
    check_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)


class TicketLogisticsTaskModel(Base):
    """物流动作任务：未发货退款要「取消发货」，在途退款要「拦截」。

    与 ticket 按轮次 1:1（同一 action 一轮一条）。不变量：
    action 处于 REQUESTED/FAILED 时不得把工单关闭为「退款成功」——
    否则会出现「钱退了、货却照常发出/送到」的钱货两空。
    """

    __tablename__ = "ticket_logistics_task"
    __table_args__ = (
        UniqueConstraint("ticket_id", "round_no", "action", name="uq_logistics_ticket_round_action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(String(32), ForeignKey("ticket.ticket_id"), index=True)
    round_no: Mapped[int] = mapped_column(Integer, default=0)
    action: Mapped[str] = mapped_column(String(24))  # CANCEL_SHIPMENT / INTERCEPT
    status: Mapped[str] = mapped_column(String(16), default="REQUESTED", index=True)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive)
    updated_at: Mapped[datetime] = mapped_column(DT, default=utcnow_naive, onupdate=utcnow_naive)
