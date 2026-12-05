"""API 依赖：JWT 当前用户解析 + RBAC 角色校验 + 事件发布器注入（docs/03 §8.1）"""
import contextlib
from typing import Annotated

import jwt as pyjwt
from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.actor import Actor
from app.domain.enums import OperatorRole
from app.infrastructure.db import get_session
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import BuyerAccountModel, SysUserModel
from app.infrastructure.security import decode_token


def get_app_settings(request: Request) -> Settings:
    """应用级配置：由 create_app 注入 app.state，测试可整体替换"""
    return request.app.state.settings


def get_publisher(request: Request) -> EventPublisher:
    """事件发布器：随应用配置构建（测试环境自动降级为日志发布，不连真实 MQ）"""
    return request.app.state.publisher


def get_rate_limiter(request: Request):
    """令牌桶限流器（app.state 注入，测试可整体替换为 FakeRedis 版本）"""
    return request.app.state.rate_limiter


def get_order_dedup(request: Request):
    """工单短时防重器"""
    return request.app.state.order_dedup


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    authorization: Annotated[str | None, Header()] = None,
) -> Actor:
    """从 Authorization: Bearer <token> 解析当前用户；缺失/无效/过期 → 401

    内部员工（非 BUYER）校验 sys_user 状态。
    注意（运维边界）：JWT 本身无 jti 黑名单/无 iss·aud 校验，吊销依赖
    sys_user 状态 + Redis 30s 缓存 → 停用账号的旧 token **最多 30 秒内**仍可用。
    需要「立即失效」必须引入短 token + 刷新令牌或 jti 黑名单。
    账号状态走 Redis 30s 缓存（避免每请求一次 DB 往返）。
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少 Bearer Token")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = decode_token(token)
        role = OperatorRole(payload["role"])
        user = Actor(user_id=payload["sub"], role=role)
    except (pyjwt.PyJWTError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Token 无效或已过期") from exc

    # 买家：本地存在账号时校验状态（停用 ≤30s 内生效）；不存在视为外部用户中心身份放行
    if role == OperatorRole.BUYER:
        if not await _buyer_active(request, session, user.user_id):
            raise HTTPException(status_code=401, detail="买家账号已停用")
        return user

    # 内部员工：账号停用/删除/角色变更 → token 立即失效（Redis 30s 缓存，避免每请求查库）
    if not await _staff_active(request, session, user.user_id, role):
        raise HTTPException(status_code=401, detail="账号已停用或不存在")
    return user


async def _buyer_active(request: Request, session: AsyncSession, buyer_id: str) -> bool:
    """买家账号有效性：本地账号存在则校验 status（Redis 30s 缓存）。

    不存在 → 视为外部用户中心身份（生产由用户中心吊销），放行。
    """
    store = getattr(request.app.state, "redis_store", None)
    key = f"auth:buyer:{buyer_id}"
    if store is not None:
        try:
            cached = await store.get(key)
            if cached:
                return cached == "ACTIVE"
        except Exception:
            pass
    row = await session.get(BuyerAccountModel, buyer_id)
    ok = row is None or row.status == "ACTIVE"
    if store is not None:
        with contextlib.suppress(Exception):  # 缓存写失败不影响正确性（下次回源 DB）
            await store.put(key, "ACTIVE" if ok else "DISABLED", ex=30)
    return ok


async def _staff_active(
    request: Request, session: AsyncSession, username: str, role: OperatorRole
) -> bool:
    """账号有效性：Redis 缓存 30s（auth:staff:{username} = "ACTIVE:{role}"）"""
    store = getattr(request.app.state, "redis_store", None)
    key = f"auth:staff:{username}"
    if store is not None:
        try:
            cached = await store.get(key)
            if cached:
                status_val, cached_role = cached.split(":", 1)
                return status_val == "ACTIVE" and cached_role == role.value
        except Exception:
            pass  # Redis 不可用 → 回源 DB
    row = await session.scalar(select(SysUserModel).where(SysUserModel.username == username))
    ok = row is not None and row.status == "ACTIVE" and row.role == role.value
    if store is not None:
        try:
            value = f"{row.status}:{row.role}" if row is not None else "MISSING:-"
            await store.put(key, value, ex=30)
        except Exception:
            pass
    return ok


async def require_circuit_closed(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """接入层熔断拦截：等级 3 拒绝新工单创建（docs/03 §7 三级预案）。

    熔断是「接入层」职责，放在依赖里，应用层不再反向依赖运维模块。
    """
    from app.modules.ops.breaker import CircuitOpenException, current_level

    if await current_level(session) >= 3:
        raise CircuitOpenException(3)


def require_roles(*roles: OperatorRole):
    """RBAC 依赖工厂：接口层统一校验，不依赖前端隐藏按钮"""

    async def checker(user: Annotated[Actor, Depends(get_current_user)]) -> Actor:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail=f"需要角色: {[r.value for r in roles]}")
        return user

    return checker
