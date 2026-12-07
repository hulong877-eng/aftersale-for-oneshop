"""API 请求/响应 Schema（Pydantic v2）—— docs/03 §7.2 契约的代码化"""
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.aftersale.reasons import AfterSaleReason
from app.domain.aftersale.request import (
    AfterSaleRequest,
    AfterSaleType,
    ReturnShipment,
    ShippingMode,
)
from app.domain.enums import (
    ClaimType,
    EvidenceType,
    FreightBear,
    OperatorRole,
    RiskLevel,
    SourceChannel,
    TicketStatus,
    VerdictSolution,
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class BuyerPasswordLoginRequest(BaseModel):
    """买家密码登录（演示期本地账号；生产走用户中心）"""

    buyer_id: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=6, max_length=128)


class BuyerRegisterRequest(BuyerPasswordLoginRequest):
    """买家注册：ID + 密码（注册成功即签发 token）"""


class BuyerOrderVerifyRequest(BaseModel):
    """买家身份验证：订单号 + 收货手机后四位（售后不建账号，用订单凭证证明身份）"""

    order_id: str = Field(min_length=3, max_length=32)
    phone_last4: str = Field(pattern="^\\d{4}$", description="收货手机号后四位")


class BuyerLoginRequest(BaseModel):
    """dev 环境专用：直接签发买家 token（生产由 Mock 用户中心认证替代）"""

    buyer_id: str = Field(min_length=1, max_length=32)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str


class EvidenceIn(BaseModel):
    type: EvidenceType
    content: str = Field(min_length=1, max_length=4000)
    file_urls: list[str] = Field(default_factory=list, max_length=9)

    @field_validator("file_urls")
    @classmethod
    def _urls_http_only(cls, v: list[str]) -> list[str]:
        """证据链接只允许 http/https 或本系统内部路径 /api/...：阻断 javascript:/data: 等 XSS scheme。

        上传图片返回的是内容寻址的内部路径（/api/v1/buyer/evidence/file/<hash>），
        与宿主无关，前端渲染时用自身 origin 拼接，避免公网/内网 host 不一致。
        """
        from urllib.parse import urlparse

        for u in v:
            scheme = urlparse(u).scheme.lower()
            if scheme in ("http", "https"):
                continue
            if u.startswith("/api/"):
                continue
            raise ValueError(f"证据链接仅支持 http/https 或内部 /api/ 路径，非法值: {u}")
        return v

    def to_item(self):
        """映射为应用层命令对象（应用层不反向依赖接入层 schema）"""
        from app.application.commands import EvidenceItem

        return EvidenceItem(type=self.type, content=self.content, file_urls=self.file_urls)


class ReturnShipmentIn(BaseModel):
    """退货寄件方案（仅退货退款）：方式 / 地址 / 预估运费 / 运费险 / 上门时间段 / 回填单号"""

    mode: ShippingMode
    address: str = Field(min_length=1, max_length=200)
    freight_estimate: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)
    freight_insurance: bool = False
    pickup_window: str | None = Field(default=None, max_length=64, description="仅上门取件需要")
    tracking_no: str | None = Field(default=None, max_length=64, description="自行寄回时回填")

    def to_value(self) -> ReturnShipment:
        return ReturnShipment(
            mode=self.mode,
            address=self.address,
            freight_estimate=self.freight_estimate,
            freight_insurance=self.freight_insurance,
            pickup_window=self.pickup_window,
            tracking_no=self.tracking_no,
        )


class AfterSaleSubmitRequest(BaseModel):
    """买家售后申请：类型 + 是否收到 + 原因 + 退款金额 + 退货方案 + 协议

    入口只表达「流程类型」，不表达裁决结果（部分退款/补发是裁决，不是诉求）。
    跨字段不变式（未收到不能退货、退货必填寄件方案与协议等）由领域对象统一校验。
    """

    apply_no: str = Field(min_length=8, max_length=64, description="业务幂等号（前端生成）")
    order_id: str = Field(min_length=1, max_length=32)
    after_sale_type: AfterSaleType
    goods_received: bool
    reason: AfterSaleReason
    refund_amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2, description="申请退款金额")
    return_quantity: int = Field(default=1, ge=1, le=99, description="退货件数（仅退货退款）")
    refund_channel: str = Field(default="ORIGINAL", max_length=32, description="退回方式=原支付渠道")
    shipment: ReturnShipmentIn | None = None
    agreement_accepted: bool = False
    description: str = Field(min_length=1, max_length=2000)
    user_contact: str | None = Field(default=None, max_length=32)
    source_channel: SourceChannel = SourceChannel.FORM
    evidence: list[EvidenceIn] = Field(default_factory=list, max_length=20)

    def to_request(self) -> AfterSaleRequest:
        return AfterSaleRequest(
            after_sale_type=self.after_sale_type,
            goods_received=self.goods_received,
            reason=self.reason,
            refund_amount=self.refund_amount,
            return_quantity=self.return_quantity,
            refund_channel=self.refund_channel,
            shipment=self.shipment.to_value() if self.shipment else None,
            agreement_accepted=self.agreement_accepted,
            description=self.description,
        )

    def to_command(self):
        from app.application.commands import CreateTicketCommand

        return CreateTicketCommand(
            apply_no=self.apply_no,
            order_id=self.order_id,
            request=self.to_request(),
            user_contact=self.user_contact,
            source_channel=self.source_channel,
            evidence=[e.to_item() for e in self.evidence],
        )


class TicketCreateResponse(BaseModel):
    ticket_id: str
    status: TicketStatus
    trace_id: str
    created_at: datetime
    duplicated: bool = False  # apply_no 幂等命中时为 True


class TicketListItem(BaseModel):
    ticket_id: str
    order_id: str
    claim_type: ClaimType
    claim_amount: Decimal
    status: TicketStatus
    risk_level: RiskLevel
    created_at: datetime
    updated_at: datetime


class TicketListResponse(BaseModel):
    items: list[TicketListItem]
    next_cursor: str | None = None


class EvidenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq_no: int
    type: EvidenceType
    content: str
    file_urls: list[str] | None
    created_by: str
    created_at: datetime


class TicketDetailResponse(BaseModel):
    ticket_id: str
    apply_no: str
    order_id: str
    claim_type: ClaimType
    claim_amount: Decimal
    approve_amount: Decimal
    status: TicketStatus
    risk_level: RiskLevel
    appeal_count: int
    created_at: datetime
    updated_at: datetime


class Ok(BaseModel):
    """成功响应统一信封（docs/03 §7.1：错误码格式 {code,message,detail}）"""

    code: int = 0
    data: object = None


class AppealRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class EvidenceAddRequest(BaseModel):
    evidence: list[EvidenceIn] = Field(min_length=1, max_length=20)


class StaffLoginRequest(BaseModel):
    """dev 环境专用：直接签发内部员工 token（生产由 sys_user 登录替代）

    role 仅为兼容旧脚本保留；服务端不信任该字段，角色一律从账号表 / 服务端白名单推导。
    """

    username: str = Field(min_length=1, max_length=64)
    role: OperatorRole | None = Field(default=None, description="已废弃，服务端忽略")


class ReviewRequest(BaseModel):
    action: Literal["approve", "reject", "upgrade"]
    amount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    note: str | None = Field(default=None, max_length=1000)
    labels: list[Literal["llm_misjudge", "wool_attack"]] = Field(default_factory=list, max_length=2)


class VerdictRequest(BaseModel):
    """裁决提交（客服工作台唯一交互入口）：写入 verdict_* + 生成裁决快照包"""

    verdict_solution: VerdictSolution
    verdict_note: str = Field(min_length=1, max_length=1000)
    freight_bear: FreightBear | None = Field(default=None)
    amount: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    labels: list[Literal["llm_misjudge", "wool_attack"]] = Field(default_factory=list, max_length=2)


class LabelRequest(BaseModel):
    label_type: Literal["llm_misjudge", "wool_attack"]
    note: str | None = Field(default=None, max_length=1000)


class RiskMarkRequest(BaseModel):
    action: Literal["blacklist", "whitelist", "mark_wool"]
    note: str | None = Field(default=None, max_length=1000)


class CcTodoItem(BaseModel):
    ticket_id: str
    order_id: str
    claim_type: ClaimType
    claim_amount: Decimal
    status: TicketStatus
    risk_level: RiskLevel
    assigned_cs_id: str | None
    expire_time: datetime | None
    created_at: datetime
    updated_at: datetime  # 最近更新（补证据会刷新，客服侧可见）


class CcTodoResponse(BaseModel):
    items: list[CcTodoItem]
    next_cursor: str | None = None


class ReturnShipmentSubmitRequest(BaseModel):
    """买家回填退货寄回单号（仅退货履约中的工单）"""

    carrier: str = Field(min_length=1, max_length=32, description="快递公司")
    tracking_no: str = Field(min_length=1, max_length=64, description="快递单号")


class ReturnCheckRequest(BaseModel):
    """仓库/客服签收核验（通过才打款；拒收回人工重判）"""

    accepted: bool
    note: str | None = Field(default=None, max_length=500)


class LogisticsWaiveRequest(BaseModel):
    """人工放行物流动作（拦截失败/包裹丢失等），必须填写原因"""

    note: str = Field(min_length=4, max_length=500)
