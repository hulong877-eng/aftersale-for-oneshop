"""买家端路由：创建工单/列表/详情/补充证据（docs/03 §7.1）"""
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_order_dedup,
    get_publisher,
    get_rate_limiter,
    require_circuit_closed,
    require_roles,
)
from app.api.schemas import (
    AfterSaleSubmitRequest,
    AppealRequest,
    EvidenceAddRequest,
    EvidenceOut,
    Ok,
    ReturnShipmentSubmitRequest,
    TicketCreateResponse,
    TicketListItem,
    TicketListResponse,
)
from app.application.ticket_service import TicketService
from app.domain.actor import Actor
from app.domain.enums import ClaimType, OperatorRole, RiskLevel, TicketStatus
from app.infrastructure.db import get_session
from app.infrastructure.events import EventPublisher
from app.infrastructure.repositories.aftersale_repo import AfterSaleRequestRepository
from app.modules.fulfillment.returns import ReturnService

router = APIRouter(prefix="/buyer")
_CLOSED_VIEW = {
    TicketStatus.SUCCESS_CLOSED,
    TicketStatus.REJECTED_CLOSED,
    TicketStatus.MANUAL_CLOSED,
}
_buyer_only = require_roles(OperatorRole.BUYER)


def _to_list_item(t) -> TicketListItem:
    return TicketListItem(
        ticket_id=t.ticket_id,
        order_id=t.order_id,
        claim_type=ClaimType(t.claim_type),
        claim_amount=t.claim_amount,
        status=TicketStatus(t.status),
        risk_level=RiskLevel(t.risk_level),
        created_at=t.created_at,
        updated_at=t.updated_at,
    )


@router.post("/tickets", status_code=201, response_model=Ok)
async def create_ticket(
    payload: AfterSaleSubmitRequest,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
    rate_limiter: Annotated[object, Depends(get_rate_limiter)],
    order_dedup: Annotated[object, Depends(get_order_dedup)],
    request: Request,
    _circuit: None = Depends(require_circuit_closed),
) -> Ok:
    svc = TicketService(session, publisher, rate_limiter=rate_limiter, order_dedup=order_dedup)
    ticket, duplicated = await svc.create(payload.to_command(), user, submit_ip=request.client.host if request.client else None)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(
        data=TicketCreateResponse(
            ticket_id=ticket.ticket_id,
            status=TicketStatus(ticket.status),
            trace_id=ticket.trace_id,
            created_at=ticket.created_at,
            duplicated=duplicated,
        ).model_dump(mode="json")
    )


@router.get("/orders", response_model=Ok)
async def list_orders(
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    """订单列表（买家维度）+ 按订单聚合售后状态。

    售后入口按真实电商习惯挂在订单上，所以前端需要「订单 → 当前售后」的一跳。
    同一订单可能有多轮工单：优先展示未关闭的那张。
    """
    from app.domain.exceptions import ExternalDependencyException
    from app.modules.verify.clients import get_order_client

    try:
        orders = await get_order_client().list_orders(user.user_id)
    except Exception as exc:  # 上游不可用：明确告知，而不是 500
        raise ExternalDependencyException(
            "order", f"订单列表拉取失败：{exc}", retryable=True
        ) from exc

    tickets, _ = await TicketService(session, publisher).list_by_buyer(
        user.user_id, cursor=None, limit=100
    )
    by_order: dict[str, dict] = {}
    for t in tickets:
        if t.order_id not in by_order or t.status not in _CLOSED_VIEW:
            by_order[t.order_id] = {
                "ticket_id": t.ticket_id,
                "status": t.status.value,
                "updated_at": t.updated_at.isoformat(),
            }

    return Ok(
        data={
            "items": [
                {
                    "order_id": o.order_id,
                    "status": o.status,
                    "paid_amount": o.paid_amount,
                    "created_at": o.created_at,
                    "sign_time": o.sign_time,
                    "sku_id": o.sku_id,
                    "sku_name": o.sku_name,
                    "logistics_no": o.logistics_no,
                    "fulfillment_status": o.fulfillment_status,
                    "aftersale": by_order.get(o.order_id),
                }
                for o in orders
            ]
        }
    )


@router.get("/tickets", response_model=Ok)
async def list_tickets(
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
    cursor: str | None = Query(default=None, description="上一页返回的 next_cursor"),
    limit: int = Query(default=20, ge=1, le=100),
    include_archived: bool = Query(default=False, description="冷热分离：默认只查未归档热数据"),
) -> Ok:
    svc = TicketService(session, publisher)
    items, has_more = await svc.list_by_buyer(
        user.user_id, cursor, limit, include_archived=include_archived
    )
    resp = TicketListResponse(
        items=[_to_list_item(t) for t in items],
        next_cursor=items[-1].ticket_id if has_more and items else None,
    )
    return Ok(data=resp.model_dump(mode="json"))


@router.get("/tickets/{ticket_id}", response_model=Ok)
async def get_ticket(
    ticket_id: str,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    # 读缓存（Cache Aside + 穿透/击穿/雪崩三防）：命中直接返回，miss 回库回填
    import asyncio

    from app.domain.exceptions import TicketNotFoundException
    from app.infrastructure.cache import TicketDetailCache, get_ticket_cache

    cache = get_ticket_cache()
    cached = await cache.get(user.user_id, ticket_id)  # key 带主体：越权结构上不可能
    if cached is not None:
        if TicketDetailCache.is_missing(cached):
            raise TicketNotFoundException("工单不存在")
        return Ok(data=cached)

    # 击穿防护：miss 时抢重建锁，只有抢到的请求回源，其余短暂等待后重读缓存
    lock_token = await cache.acquire_rebuild_lock(user.user_id, ticket_id)
    if lock_token is None:
        for _ in range(10):
            await asyncio.sleep(0.05)
            cached = await cache.get(user.user_id, ticket_id)
            if cached is not None:
                if TicketDetailCache.is_missing(cached):
                    raise TicketNotFoundException("工单不存在")
                return Ok(data=cached)

    try:
        svc = TicketService(session, publisher)
        try:
            ticket = await svc.get_for_buyer(ticket_id, user)
        except TicketNotFoundException:
            # 穿透防护：查无此单写入短 TTL 负缓存
            await cache.put_missing(user.user_id, ticket_id)
            raise
        evidences = [
            {
                "seq_no": e.seq_no,
                "type": e.type,
                "content": e.content,
                "file_urls": e.file_urls or [],
                "created_by": e.created_by,
                "created_at": e.created_at.isoformat(),
            }
            for e in await svc.list_evidence(ticket_id)
        ]
        req = await AfterSaleRequestRepository().get(session, ticket_id)
        payload = {
            "ticket_id": ticket.ticket_id,
            "buyer_id": ticket.buyer_id,
            "apply_no": ticket.apply_no,
            "order_id": ticket.order_id,
            "claim_type": ClaimType(ticket.claim_type),
            "claim_amount": Decimal(str(ticket.claim_amount)),
            "approve_amount": Decimal(str(ticket.approve_amount)),
            "status": TicketStatus(ticket.status),
            "risk_level": RiskLevel(ticket.risk_level),
            "appeal_count": ticket.appeal_count,
            # 用户诉求区
            "subject": ticket.subject,
            "user_description": ticket.user_description,
            "expect_solution": ticket.expect_solution.value if ticket.expect_solution else None,
            "user_want_amount": (
                Decimal(str(ticket.user_want_amount)) if ticket.user_want_amount is not None else None
            ),
            # 商品&物流（系统快照采信）
            "sku_id": ticket.sku_id,
            "sku_name": ticket.sku_name,
            "sign_time": ticket.sign_time.isoformat() if ticket.sign_time else None,
            "logistics_no": ticket.logistics_no,
            "is_manual_logistics": ticket.is_manual_logistics,
            # 裁决方案区（对用户展示）
            "verdict_solution": ticket.verdict_solution.value if ticket.verdict_solution else None,
            "verdict_note": ticket.verdict_note,
            "freight_bear": ticket.freight_bear,
            # 分诊 + 履约执行区（用户可见的进度依据，避免详情只有状态没有原因）
            "route": ticket.route,
            "route_reason": ticket.route_reason,
            "fund_flow_id": ticket.fund_flow_id,
            "final_close_reason": ticket.final_close_reason,
            "closed_at": ticket.closed_at.isoformat() if ticket.closed_at else None,
            # 售后申请区（结构化入口：类型/收货状态/原因分组/退货方案）
            "after_sale": (
                {
                    "type": req.after_sale_type.value,
                    "goods_received": req.goods_received,
                    "reason": req.reason.value,
                    "reason_label": req.reason_label,
                    "fault_party": req.fault_party.value,
                    "refund_amount": str(req.refund_amount),
                    "return_quantity": req.return_quantity,
                    "refund_channel": req.refund_channel,
                    "shipping": req.shipment_payload(),
                }
                if req is not None
                else None
            ),
            # 退货履约（仅退货退款）：寄回单号 / 签收核验结果
            "return_shipment": (
                {
                    "status": ret.status,
                    "carrier": ret.carrier,
                    "tracking_no": ret.tracking_no,
                    "submitted_at": ret.submitted_at.isoformat() if ret.submitted_at else None,
                    "received_at": ret.received_at.isoformat() if ret.received_at else None,
                    "check_note": ret.check_note,
                }
                if (ret := await ReturnService(session).get(ticket_id, ticket.appeal_count or 0))
                else None
            ),
            "created_at": ticket.created_at.isoformat(),
            "updated_at": ticket.updated_at.isoformat(),
            "evidences": evidences,
        }
        await cache.put(user.user_id, ticket_id, payload)
        return Ok(data=payload)
    finally:
        if lock_token is not None:
            await cache.release_rebuild_lock(user.user_id, ticket_id, lock_token)


@router.get("/tickets/{ticket_id}/evidences", response_model=Ok)
async def list_evidences(
    ticket_id: str,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = TicketService(session, publisher)
    await svc.get_for_buyer(ticket_id, user)  # 归属校验
    rows = await svc.list_evidence(ticket_id)
    return Ok(data=[EvidenceOut.model_validate(r).model_dump(mode="json") for r in rows])


@router.post("/tickets/{ticket_id}/evidences", response_model=Ok)
async def add_evidences(
    ticket_id: str,
    payload: EvidenceAddRequest,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = TicketService(session, publisher)
    added = await svc.add_evidence(ticket_id, user, [e.to_item() for e in payload.evidence])
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(data={"added": added})


@router.post("/tickets/{ticket_id}/appeals", response_model=Ok)
async def appeal(
    ticket_id: str,
    payload: AppealRequest,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    svc = TicketService(session, publisher)
    ticket = await svc.appeal(ticket_id, user, payload.reason)
    await session.commit()  # 先落库再响应：客户端随后立即读取必须可见
    return Ok(
        data={
            "ticket_id": ticket.ticket_id,
            "status": ticket.status.value,
            "appeal_count": ticket.appeal_count,
        }
    )


@router.post("/tickets/{ticket_id}/return-shipment", response_model=Ok)
async def submit_return_shipment(
    ticket_id: str,
    payload: ReturnShipmentSubmitRequest,
    user: Annotated[Actor, Depends(_buyer_only)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    """退货退款：买家回填寄回单号（签收通过后才打款）"""
    from app.modules.fulfillment.returns import ReturnService

    ticket = await TicketService(session, publisher).get_for_buyer(ticket_id, user)
    await ReturnService(session).submit_tracking(
        ticket.ticket_id, user, payload.carrier, payload.tracking_no
    )
    await session.commit()
    return Ok(data={"ticket_id": ticket.ticket_id, "status": ticket.status.value})


@router.post("/evidence/upload", response_model=Ok)
async def upload_evidence(
    request: Request,
    user: Annotated[Actor, Depends(_buyer_only)],
) -> Ok:
    """买家上传证据图片（原始字节体，Content-Type=图片类型）：落盘 + 内容哈希去重。

    前端用 fetch(body: File) 直接发原始字节，不依赖 python-multipart。
    """
    from app.modules.evidence.upload import save_image

    content = await request.body()
    content_type = request.headers.get("content-type", "")
    meta = save_image(content, content_type)
    # 内容寻址内部路径（与宿主无关），前端渲染时用自身 origin 拼接
    url = f"/api/v1/buyer/evidence/file/{meta['content_hash']}"
    return Ok(data={"url": url, "content_hash": meta["content_hash"], "bytes": len(content)})


@router.get("/evidence/file/{content_hash}")
async def get_evidence_file(
    content_hash: str,
    user: Annotated[Actor, Depends(_buyer_only)],
) -> FileResponse:
    """读取证据图片（鉴权访问，不公开静态目录）。"""
    from app.domain.exceptions import BusinessRuleViolation
    from app.modules.evidence.upload import resolve_path

    path = resolve_path(content_hash)
    if path is None or not path.exists():
        raise BusinessRuleViolation("图片不存在")
    return FileResponse(path)
