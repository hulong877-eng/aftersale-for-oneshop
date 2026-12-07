"""Agent 工具注册表：工具的唯一声明处（schema + 只读标记 + 执行器 + 超时）。

设计红线（与 Agent 边界一致）：
1. **只读**：没有写工具；任何"动手"（补发/打款）只能产出建议，由人工/资金模块执行。
2. **不接受自由 ID**：执行器一律从 ToolContext（工单上下文）取 order_id/ticket_id，
   模型传入 order_id/buyer_id/ticket_id 直接判越权——防止「混淆代理」跨用户取数。
3. **可观测**：每次调用由调用方落 ticket_agent_step（step_no + args_hash + latency）。
"""
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now
from app.domain.ticket.ticket import Ticket


class ToolError(Exception):
    """工具执行失败：调用方降级为「该证据缺失」，不阻塞整条链路"""


class ToolViolation(Exception):
    """工具参数越权/非法：拒绝执行并记审计（防「混淆代理」跨用户取数）"""


# 身份参数一律由服务端从工单上下文注入，模型传入即视为越权
_IDENTITY_KEYS = ("order_id", "buyer_id", "ticket_id")


@dataclass
class ToolContext:
    """一次 Agent 运行的上下文：所有工具只能通过它取工单范围内的数据。"""

    session: AsyncSession
    ticket: Ticket
    order: dict | None
    description: str
    logistics: Any = None  # LogisticsClient
    knowledge: Any = None  # KnowledgeClient


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: dict  # JSON Schema（给模型看的参数说明）
    executor: Callable[[ToolContext, dict], Awaitable[Any]]
    read_only: bool = True
    timeout_seconds: float = 5.0


TOOLS: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> ToolSpec:
    TOOLS[spec.name] = spec
    return spec


def args_fingerprint(args: dict) -> str:
    """参数指纹：同参数重复调用可去重，也用于审计比对"""
    raw = json.dumps(args, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def validate_args(spec: ToolSpec, args: dict, ctx: ToolContext) -> dict:
    """按 schema 白名单裁剪参数；未知字段/类型错误/越界/跨对象 ID 一律拒绝。

    这是从「提示词注入」到「越权取数」之间唯一的硬闸，不依赖模型自觉。
    """
    props: dict = spec.params.get("properties") or {}
    required: Sequence[str] = spec.params.get("required") or ()

    for key in required:
        if key not in args:
            raise ToolViolation(f"缺少必填参数 {key}")

    for key, value in args.items():
        if key in _IDENTITY_KEYS:
            raise ToolViolation(f"禁止由模型指定身份参数 {key}={value!r}")
        if key not in props:
            raise ToolViolation(f"未知参数 {key}（工具 {spec.name} 只接受 {sorted(props)}）")
        expect = (props[key] or {}).get("type")
        if expect == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            raise ToolViolation(f"参数 {key} 应为整数")
        if expect == "string" and not isinstance(value, str):
            raise ToolViolation(f"参数 {key} 应为字符串")
        if expect == "number" and (not isinstance(value, (int, float)) or isinstance(value, bool)):
            raise ToolViolation(f"参数 {key} 应为数值")
        if expect == "boolean" and not isinstance(value, bool):
            raise ToolViolation(f"参数 {key} 应为布尔")
        low = (props[key] or {}).get("minimum")
        high = (props[key] or {}).get("maximum")
        if isinstance(value, int) and not isinstance(value, bool):
            if low is not None and value < low:
                raise ToolViolation(f"参数 {key} 小于下限 {low}")
            if high is not None and value > high:
                raise ToolViolation(f"参数 {key} 大于上限 {high}")
    return {k: v for k, v in args.items() if k in props}


# ---------------- 工具实现 ----------------

async def _order_snapshot(ctx: ToolContext, args: dict) -> dict:
    if not ctx.order:
        raise ToolError("订单快照不存在")
    return ctx.order


async def _logistics_track(ctx: ToolContext, args: dict) -> dict:
    if ctx.logistics is None:
        raise ToolError("物流客户端未注入")
    try:
        return await ctx.logistics.get_logistics(ctx.ticket.order_id)  # 只用工单自己的订单号
    except Exception as exc:  # 上游异常统一转 ToolError，由调用方降级
        raise ToolError(f"物流查询失败: {exc}") from exc


async def _search_policy_kb(ctx: ToolContext, args: dict) -> list[dict]:
    if ctx.knowledge is None:
        raise ToolError("知识库客户端未注入")
    query = str(args.get("query") or ctx.description or ctx.ticket.order_id)[:200]
    try:
        return await ctx.knowledge.search(query, top_k=int(args.get("top_k") or 3))
    except Exception as exc:
        raise ToolError(f"知识库检索失败: {exc}") from exc


async def _buyer_history(ctx: ToolContext, args: dict) -> dict:
    """同买家近 N 天工单（跨订单取证）：只查本单买家，不含其他买家数据"""
    from datetime import timedelta

    from app.infrastructure.models import TicketModel

    days = min(int(args.get("days") or 7), 30)
    limit = min(int(args.get("limit") or 10), 20)
    since = utc_now() - timedelta(days=days)
    rows = list(
        await ctx.session.scalars(
            select(TicketModel)
            .where(
                TicketModel.buyer_id == ctx.ticket.buyer_id,
                TicketModel.created_at >= since.replace(tzinfo=None),
                TicketModel.ticket_id != ctx.ticket.ticket_id,
            )
            .order_by(TicketModel.created_at.desc())
            .limit(limit)
        )
    )
    return {
        "total_7d": len(rows),
        "items": [
            {"ticket_id": r.ticket_id, "order_id": r.order_id, "status": r.status} for r in rows
        ],
    }


async def _list_evidence(ctx: ToolContext, args: dict) -> list[dict]:
    from app.infrastructure.models import EvidenceModel

    rows = list(
        await ctx.session.scalars(
            select(EvidenceModel).where(EvidenceModel.ticket_id == ctx.ticket.ticket_id)
        )
    )
    return [{"type": r.type, "content": r.content, "file_urls": r.file_urls or []} for r in rows]


register(
    ToolSpec(
        name="get_order_snapshot",
        description="读取本工单对应订单的快照（商品、实付、状态、签收时间）",
        params={"type": "object", "properties": {}, "additionalProperties": False},
        executor=_order_snapshot,
    )
)
register(
    ToolSpec(
        name="get_logistics_track",
        description="读取本工单订单的物流轨迹与停滞时长",
        params={"type": "object", "properties": {}, "additionalProperties": False},
        executor=_logistics_track,
    )
)
register(
    ToolSpec(
        name="search_policy_kb",
        description="检索售后政策知识库（如时效、运费承担、破损赔付标准）",
        params={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        executor=_search_policy_kb,
    )
)
register(
    ToolSpec(
        name="get_buyer_history",
        description="读取本工单买家近 N 天的工单历史（判断是否高频索赔）",
        params={
            "type": "object",
            "properties": {
                "days": {"type": "integer", "minimum": 1, "maximum": 30},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "additionalProperties": False,
        },
        executor=_buyer_history,
    )
)
register(
    ToolSpec(
        name="list_evidence",
        description="读取买家已提交的举证材料（类型/内容/附件地址）",
        params={"type": "object", "properties": {}, "additionalProperties": False},
        executor=_list_evidence,
    )
)


@dataclass
class ToolOutcome:
    """一次工具调用的结果：violation=True 表示参数越权（与普通失败区分，需审计）"""

    result: Any
    ok: bool
    latency_ms: int
    error: str | None = None
    violation: bool = False


async def execute(ctx: ToolContext, name: str, args: dict | None = None) -> ToolOutcome:
    """执行工具：失败/越权都不抛，交由调用方降级并落步骤明细。"""
    spec = TOOLS.get(name)
    if spec is None:
        return ToolOutcome({"error": f"未知工具: {name}"}, False, 0, f"unknown tool {name}")
    started = time.monotonic()
    try:
        safe_args = validate_args(spec, args or {}, ctx)
    except ToolViolation as exc:
        return ToolOutcome({"error": str(exc)}, False, 0, str(exc), violation=True)
    try:
        result = await spec.executor(ctx, safe_args)
        return ToolOutcome(result, True, int((time.monotonic() - started) * 1000))
    except ToolError as exc:
        return ToolOutcome(
            {"error": str(exc)}, False, int((time.monotonic() - started) * 1000), str(exc)
        )
    except Exception as exc:  # 兜底：任何工具异常都不得炸掉消费端
        return ToolOutcome(
            {"error": str(exc)}, False, int((time.monotonic() - started) * 1000), str(exc)
        )
