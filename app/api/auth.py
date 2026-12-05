"""鉴权路由：内部员工登录 + dev 环境买家 token（生产由 Mock 用户中心认证替代）"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_app_settings
from app.api.schemas import (
    BuyerLoginRequest,
    BuyerPasswordLoginRequest,
    BuyerRegisterRequest,
    LoginRequest,
    Ok,
    StaffLoginRequest,
    TokenResponse,
)
from app.core.config import Settings
from app.domain.enums import OperatorRole
from app.infrastructure.db import get_session
from app.infrastructure.models import BuyerAccountModel, SysUserModel
from app.infrastructure.security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth")

# 服务端白名单：dev 快捷登录只能申领这些前缀对应的角色，客户端传什么 role 都不算数
_DEV_ROLE_PREFIXES: tuple[tuple[str, OperatorRole], ...] = (
    ("admin", OperatorRole.ADMIN),
    ("fin", OperatorRole.FINANCE),
    ("risk", OperatorRole.RISK),
    ("cs", OperatorRole.CS),
)


@router.post("/login", response_model=Ok)
async def login(
    payload: LoginRequest, session: Annotated[AsyncSession, Depends(get_session)]
) -> Ok:
    """内部员工登录（CS/RISK/FINANCE/ADMIN）：账号在 sys_user 表"""
    user = await session.scalar(
        select(SysUserModel).where(SysUserModel.username == payload.username)
    )
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.status != "ACTIVE":
        raise HTTPException(status_code=403, detail="账号已停用")
    token = create_access_token(user.username, OperatorRole(user.role))
    return Ok(data=TokenResponse(access_token=token, role=user.role).model_dump())


@router.post("/buyer/register", response_model=Ok)
async def buyer_register(
    payload: BuyerRegisterRequest, session: Annotated[AsyncSession, Depends(get_session)]
) -> Ok:
    """买家注册（演示期本地账号）：生产买家鉴权走用户中心，此接口仅支撑本机演示"""
    existing = await session.get(BuyerAccountModel, payload.buyer_id)
    if existing is not None:
        raise HTTPException(status_code=409, detail="该买家 ID 已注册，请直接登录")
    session.add(
        BuyerAccountModel(
            buyer_id=payload.buyer_id,
            password_hash=hash_password(payload.password),
            status="ACTIVE",
        )
    )
    await session.commit()  # 先落库再签发：注册后立刻用 token 请求不会 401 竞态
    token = create_access_token(payload.buyer_id, OperatorRole.BUYER)
    return Ok(data=TokenResponse(access_token=token, role=OperatorRole.BUYER.value).model_dump())


@router.post("/buyer/login", response_model=Ok)
async def buyer_login(
    payload: BuyerPasswordLoginRequest, session: Annotated[AsyncSession, Depends(get_session)]
) -> Ok:
    """买家登录（演示期本地账号）"""
    account = await session.get(BuyerAccountModel, payload.buyer_id)
    if account is None or account.password_hash is None:
        raise HTTPException(status_code=401, detail="买家 ID 或密码错误")
    if not verify_password(payload.password, account.password_hash):
        raise HTTPException(status_code=401, detail="买家 ID 或密码错误")
    if account.status != "ACTIVE":
        raise HTTPException(status_code=403, detail="买家账号已停用")
    token = create_access_token(payload.buyer_id, OperatorRole.BUYER)
    return Ok(data=TokenResponse(access_token=token, role=OperatorRole.BUYER.value).model_dump())


@router.post("/dev/buyer-token", response_model=Ok)
async def dev_buyer_token(
    payload: BuyerLoginRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Ok:
    """仅 dev/test 环境：直接签发买家 token（演示与联调用，生产 403）。

    幂等建本地账号：让 dev 登录的买家同样可被停用（吊销面统一）。
    """
    _ensure_dev_auth(settings)
    account = await session.get(BuyerAccountModel, payload.buyer_id)
    if account is None:
        session.add(BuyerAccountModel(buyer_id=payload.buyer_id, status="ACTIVE"))
        await session.commit()
    elif account.status != "ACTIVE":
        raise HTTPException(status_code=403, detail="买家账号已停用")
    token = create_access_token(payload.buyer_id, OperatorRole.BUYER)
    return Ok(data=TokenResponse(access_token=token, role=OperatorRole.BUYER.value).model_dump())


@router.post("/dev/staff-token", response_model=Ok)
async def dev_staff_token(
    payload: StaffLoginRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Ok:
    """仅 dev/test 环境：直接签发内部员工 token（演示与联调用，生产 403）

    同时幂等确保 sys_user 存在（账号状态校验依赖该表，停用后 token 立即失效）。
    """
    _ensure_dev_auth(settings)
    user = await session.scalar(
        select(SysUserModel).where(SysUserModel.username == payload.username)
    )
    # 角色不信任客户端：已有账号读 sys_user；新账号按服务端白名单前缀分配
    role = _dev_role_for(payload.username, user)
    if role is None:
        raise HTTPException(status_code=403, detail="该开发账号没有服务端登记的角色")
    if user is None:
        session.add(
            SysUserModel(
                username=payload.username,
                password_hash=hash_password("dev-only"),
                role=role.value,
                status="ACTIVE",
            )
        )
    else:
        user.status = "ACTIVE"
    # 显式提交：依赖出口的 commit 发生在响应发出之后，
    # 客户端紧接着用该 token 发下一次请求时可能还看不到账号 → 401 竞态。
    await session.commit()
    token = create_access_token(payload.username, role)
    return Ok(data=TokenResponse(access_token=token, role=role.value).model_dump())


def _dev_role_for(username: str, user: SysUserModel | None) -> OperatorRole | None:
    if user is not None:
        try:
            return OperatorRole(user.role)
        except ValueError:
            return None
    normalized = username.lower()
    for prefix, role in _DEV_ROLE_PREFIXES:
        if normalized.startswith(prefix):
            return role
    return None


def _ensure_dev_auth(settings: Settings) -> None:
    """dev 快捷登录闸门：显式开启 + 仅限 dev/test（非 dev/test 环境启动即 fail-fast）"""
    if not settings.dev_auth_enabled or settings.env not in ("dev", "test"):
        raise HTTPException(status_code=403, detail="生产环境禁用该接口")
