"""应用层命令对象：用例输入的类型化契约，独立于接入层（app.api.schemas）。

分层约定：接入层（FastAPI）负责把 HTTP 请求校验成 Pydantic schema，再映射为这里的命令；
应用层/领域层只依赖命令对象，不反向依赖接入层类型，保证依赖方向单向。
"""
from dataclasses import dataclass, field

from app.domain.aftersale.request import AfterSaleRequest
from app.domain.enums import EvidenceType, SourceChannel


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """补充/新增证据条目（领域层证据只增不改）"""

    type: EvidenceType
    content: str
    file_urls: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CreateTicketCommand:
    """创建工单命令 = 结构化售后申请（入口维度），与裁决区严格分离。

    入口不再让用户选「部分补偿/补发」这类裁决结果，只表达：
    退货还是仅退款、货收到没有、原因是什么、退多少、退货怎么寄。
    """

    apply_no: str
    order_id: str
    request: AfterSaleRequest
    user_contact: str | None = None
    source_channel: SourceChannel = SourceChannel.FORM
    evidence: list[EvidenceItem] = field(default_factory=list)
