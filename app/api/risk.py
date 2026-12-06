"""风控端路由：用户画像/风险标记/规则配置/风控大盘（docs/03 §7.1）"""
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_publisher, require_roles
from app.api.schemas import Ok, RiskMarkRequest
from app.core.config import get_settings
from app.domain.actor import Actor
from app.domain.enums import OperatorRole
from app.domain.exceptions import BusinessRuleViolation, ForbiddenException
from app.infrastructure.db import get_session
from app.infrastructure.events import EventPublisher
from app.modules.risk.user_risk_repo import UserRiskRepository

router = APIRouter(prefix="/risk")
_risk_roles = require_roles(OperatorRole.RISK, OperatorRole.ADMIN)


@router.get("/users/{buyer_id}", response_model=Ok)
async def user_profile(
    buyer_id: str,
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    repo = UserRiskRepository()
    # 画像走 Redis 缓存（Cache Aside），当日赔付随画像一并返回（DB 基准值）
    profile = await repo.get_profile(session, buyer_id)
    return Ok(
        data={
            **profile,
            "today_payout": profile.get("today_payout") or "0",
        }
    )


@router.post("/users/{buyer_id}/mark", response_model=Ok)
async def mark_user(
    buyer_id: str,
    payload: RiskMarkRequest,
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    publisher: Annotated[EventPublisher, Depends(get_publisher)],
) -> Ok:
    # 最小权限：黑名单/豁免只允许指定账号操作，且必须写理由（事后可审计）
    allowed = {s.strip() for s in get_settings().risk.blacklist_operators.split(",") if s.strip()}
    if user.user_id not in allowed:
        raise ForbiddenException("当前账号无黑名单操作权限（仅指定主管可操作）")
    if not (payload.note or "").strip():
        raise BusinessRuleViolation("黑名单变更必须填写原因，便于事后审计")

    repo = UserRiskRepository()
    if payload.action == "whitelist":
        # 豁免：清除黑名单/薅羊毛标记
        risk = await repo.get_or_create(session, buyer_id)
        tags = [t for t in (risk.tags or []) if t not in ("blacklist", "wool_attack")]
        risk.tags = tags
        risk.remark = payload.note or "风控豁免"
    else:
        tag = "blacklist" if payload.action == "blacklist" else "wool_attack"
        await repo.update_stats(session, buyer_id, tags=[tag], remark=payload.note or f"风控标记: {tag}")
    await session.commit()  # 先落库再响应：紧接着的读请求必须能看到标记
    return Ok(data={"action": payload.action, "buyer_id": buyer_id})


class RuleUpdateRequest(BaseModel):
    enabled: bool | None = None
    params: dict | None = None


@router.get("/rules", response_model=Ok)
async def list_rules(
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """风控规则运行时配置：默认值 + DB 覆盖（阈值/开关灰度，无需发版）"""
    from app.modules.risk.rule_config_repo import RiskRuleRepository

    rules = await RiskRuleRepository().get_effective(session)
    return Ok(data=rules)


@router.put("/rules/{rule_code}", response_model=Ok)
async def update_rule(
    rule_code: str,
    payload: RuleUpdateRequest,
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    from app.domain.exceptions import BusinessRuleViolation
    from app.modules.risk.rule_config_repo import RiskRuleRepository

    # 变更前快照：用于「谁把上限从 100 改成 10000」这类事后追溯
    before_rules = await RiskRuleRepository().get_effective(session)
    old = before_rules.get(rule_code) or {}
    try:
        row = await RiskRuleRepository().upsert(
            session, rule_code, enabled=payload.enabled, params=payload.params
        )
    except KeyError:
        raise BusinessRuleViolation(f"未知规则: {rule_code}") from None

    from app.infrastructure.models import RiskRuleChangeModel

    session.add(
        RiskRuleChangeModel(
            rule_code=rule_code,
            old_params=old.get("params"),
            new_params=row.params,
            old_enabled=int(bool(old.get("enabled", 1))) if old else None,
            new_enabled=int(bool(row.enabled)),
            changed_by=user.user_id,
            note=f"规则 {rule_code} 变更",
        )
    )
    await session.commit()  # 先落库再响应
    return Ok(
        data={"rule_code": row.rule_code, "enabled": bool(row.enabled), "params": row.params}
    )


@router.get("/dashboard", response_model=Ok)
async def risk_dashboard(
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Ok:
    """风控大盘：熔断等级/待办积压/悬单/评估报告 一次聚合（docs 模块9 大盘）"""
    from sqlalchemy import func, select

    from app.domain.enums import LifecycleStatus, QueueStatus, TicketFundStatus
    from app.infrastructure.models import EvalReportModel, TicketModel
    from app.modules.ops.breaker import current_level

    pending = await session.scalar(
        select(func.count()).where(
            TicketModel.lifecycle == LifecycleStatus.ADJUDICATING.value,
            TicketModel.queue.in_((QueueStatus.CS.value, QueueStatus.EXPERT.value)),
        )
    )
    suspend = await session.scalar(
        select(func.count()).where(
            TicketModel.lifecycle == LifecycleStatus.EXECUTING.value,
            TicketModel.fund_state == TicketFundStatus.FAILED.value,
        )
    )
    eval_row = await session.scalar(
        select(EvalReportModel).order_by(EvalReportModel.report_date.desc())
    )
    return Ok(
        data={
            "circuit_level": await current_level(session),
            "pending_review_backlog": int(pending or 0),
            "suspend_tickets": int(suspend or 0),
            "eval_report": {
                "report_date": eval_row.report_date,
                "judged_total": eval_row.judged_total,
                "auto_closed_total": eval_row.auto_closed_total,
                "transfer_total": eval_row.transfer_total,
                "agree_rate": float(eval_row.agree_rate or 0),
                "misjudge_total": eval_row.misjudge_total,
                "payout_amount": str(eval_row.payout_amount or 0),
            }
            if eval_row
            else None,
        }
    )


@router.get("/rules/{rule_code}/changes", response_model=Ok)
async def rule_changes(
    rule_code: str,
    user: Annotated[Actor, Depends(_risk_roles)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Ok:
    """规则变更历史：谁、何时、旧值→新值（审计追溯）"""
    from sqlalchemy import select as _select

    from app.infrastructure.models import RiskRuleChangeModel as _RC

    rows = list(
        await session.scalars(
            _select(_RC).where(_RC.rule_code == rule_code).order_by(_RC.id.desc()).limit(limit)
        )
    )
    return Ok(
        data={
            "items": [
                {
                    "changed_by": r.changed_by,
                    "changed_at": r.changed_at.isoformat() if r.changed_at else None,
                    "old_params": r.old_params,
                    "new_params": r.new_params,
                    "old_enabled": r.old_enabled,
                    "new_enabled": r.new_enabled,
                    "note": r.note,
                }
                for r in rows
            ]
        }
    )
