"""资金回调路由：验签 + 幂等签收（轻量化，重逻辑丢 MQ）—— docs/03 §7.1"""
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_publisher
from app.api.schemas import Ok
from app.infrastructure.db import get_session
from app.infrastructure.events import EventPublisher
from app.modules.fund.service import FundService

router = APIRouter(prefix="/callback")


class FundCallbackRequest(BaseModel):
    fund_id: str = Field(min_length=1, max_length=32)
    callback_id: str = Field(min_length=1, max_length=40)
    status: str = Field(pattern="^(SUCCESS|FAILED)$")
    paid_at: str | None = None
    timestamp: int
    sign: str = Field(min_length=64, max_length=64)


@router.post("/fund", response_model=Ok)
async def fund_callback(
    payload: FundCallbackRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    """回调只做「签收 + 投递」：验签 → 幂等 → 写流水 → 发事件，重逻辑消费者处理"""
    svc = FundService(session, publisher)  # 签收不需要资金客户端
    received = await svc.receive_callback(payload.model_dump())
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"received": received, "fund_id": payload.fund_id})
