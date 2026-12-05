"""管理端路由：熔断等级等运维开关（docs/03 §7.1）"""
import contextlib
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.api.schemas import Ok
from app.domain.actor import Actor
from app.domain.enums import OperatorRole
from app.infrastructure.db import get_session
from app.infrastructure.models import BuyerAccountModel
from app.modules.ops.breaker import current_level, set_level

router = APIRouter(prefix="/admin")
_admin_only = require_roles(OperatorRole.ADMIN)


class CircuitConfig(BaseModel):
    circuit_level: int = Field(ge=0, le=3, description="0正常/1预警/2关闭自动赔付/3紧急熔断")


@router.get("/config", response_model=Ok)
async def get_config(
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    return Ok(data={"circuit_level": await current_level(session)})


@router.put("/config", response_model=Ok)
async def put_config(
    payload: CircuitConfig,
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    level = await set_level(session, payload.circuit_level)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"circuit_level": level})


@router.get("/outbox/dead", response_model=Ok)
async def list_dead_events(
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: int = 50,
) -> Ok:
    """死事件清单（outbox 重试耗尽）：人工排查后可重投"""
    from sqlalchemy import select

    from app.infrastructure.models import TicketEventOutboxModel

    rows = list(
        await session.scalars(
            select(TicketEventOutboxModel)
            .where(TicketEventOutboxModel.dead_lettered_at.is_not(None))
            .order_by(TicketEventOutboxModel.id.desc())
            .limit(limit)
        )
    )
    return Ok(
        data=[
            {
                "event_id": r.event_id,
                "event_type": r.event_type,
                "ticket_id": r.ticket_id,
                "attempts": r.attempts,
                "dead_lettered_at": r.dead_lettered_at.isoformat() if r.dead_lettered_at else None,
            }
            for r in rows
        ]
    )


@router.post("/outbox/{event_id}/retry", response_model=Ok)
async def retry_dead_event(
    event_id: str,
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """死事件人工重投：重置 attempts/dead_lettered_at，由投递器下一轮发送"""
    from sqlalchemy import select

    from app.infrastructure.models import TicketEventOutboxModel

    row = await session.scalar(
        select(TicketEventOutboxModel).where(TicketEventOutboxModel.event_id == event_id)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="事件不存在")
    row.attempts = 0
    row.dead_lettered_at = None
    row.sent_at = None
    await session.flush()
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"event_id": event_id, "status": "queued_for_retry"})


class RouteConfigUpdate(BaseModel):
    mode: str | None = Field(default=None, pattern="^(enforce|shadow)$")
    thresholds: dict | None = None
    weights: dict | None = None
    hard_complex: dict | None = None
    faq_keywords: list[str] | None = None


@router.get("/audit/{ticket_id}/verify", response_model=Ok)
async def verify_ticket_audit(
    ticket_id: str,
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """重算某工单的审计哈希链：发现改行、插行、删尾行。"""
    from app.infrastructure.audit import verify_audit_chain

    return Ok(data=await verify_audit_chain(session, ticket_id))


@router.get("/route-config", response_model=Ok)
async def get_route_config(
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """分诊路由配置（阈值/权重/高危词/模式）"""
    from app.modules.triage.config_repo import RouteConfigRepository

    params = await RouteConfigRepository().get(session)
    return Ok(data=params)


@router.put("/route-config", response_model=Ok)
async def put_route_config(
    payload: RouteConfigUpdate,
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """更新路由配置（支持 shadow 灰度：mode=shadow 时只记录不生效）"""
    from app.modules.triage.config_repo import RouteConfigRepository

    params = {k: v for k, v in payload.model_dump().items() if v is not None}
    merged = await RouteConfigRepository().upsert(session, params)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data=merged)


class BuyerStatusIn(BaseModel):
    status: str = Field(pattern="^(ACTIVE|DISABLED)$", description="ACTIVE 启用 / DISABLED 停用")


@router.put("/buyers/{buyer_id}/status", response_model=Ok)
async def set_buyer_status(
    buyer_id: str,
    body: BuyerStatusIn,
    request: Request,
    user: Annotated[Actor, Depends(_admin_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """停用/启用买家账号：停用后该买家 token ≤30s 内失效（缓存显式清除则立即生效）"""
    account = await session.get(BuyerAccountModel, buyer_id)
    if account is None:
        session.add(BuyerAccountModel(buyer_id=buyer_id, status=body.status))
    else:
        account.status = body.status
    await session.commit()
    store = getattr(request.app.state, "redis_store", None)
    if store is not None:
        with contextlib.suppress(Exception):  # 删除失败也有 30s TTL 兜底
            await store.delete(f"auth:buyer:{buyer_id}")
    return Ok(data={"buyer_id": buyer_id, "status": body.status})