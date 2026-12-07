"""LLM 评估报告任务（docs 模块9「样本回流与评估」）：

滚动 24h 窗口统计：
- judged_total：窗口内被 LLM 裁决过的已关闭工单
- auto_closed_total：其中自动办结数（无人工作业审计）
- transfer_total：转人工数（存在 ASSIGNED 审计）
- agree_rate：LLM 推荐动作与最终结果一致率（REVIEW 推荐计为一致但不计入错判）
- misjudge_total：LLM 推荐同意但最终被驳回（人工拦截）的错判数
- payout_amount：窗口内赔付总额
结果落 eval_report 表 + 更新 Prometheus 评估指标。
"""
import logging
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utc_now
from app.domain.enums import CloseResult, LifecycleStatus
from app.infrastructure.metrics import eval_agree_rate, eval_misjudge_total, eval_transfer_rate
from app.infrastructure.models import AuditLogModel, EvalReportModel, TicketModel

log = logging.getLogger(__name__)


async def build_eval_report(session: AsyncSession, window_hours: int = 24) -> EvalReportModel | None:
    since = (utc_now() - timedelta(hours=window_hours)).replace(tzinfo=None)
    today = utc_now().strftime("%Y-%m-%d")

    tickets = list(
        await session.scalars(
            select(TicketModel).where(
                TicketModel.lifecycle == LifecycleStatus.CLOSED.value,
                TicketModel.updated_at >= since,
            )
        )
    )
    if not tickets:
        return None

    judged_total = 0
    auto_closed = 0
    transfer = 0
    mismatch = 0
    misjudge = 0
    payout = Decimal("0")

    for t in tickets:
        ai_audit = await session.scalar(
            select(AuditLogModel)
            .where(AuditLogModel.ticket_id == t.ticket_id, AuditLogModel.action == "AI_JUDGED")
            .order_by(AuditLogModel.id.desc())
        )
        if ai_audit is None or not ai_audit.llm_raw_json:
            continue
        judged_total += 1
        assigned = await session.scalar(
            select(func.count())
            .where(
                AuditLogModel.ticket_id == t.ticket_id,
                AuditLogModel.action == "ASSIGNED",
            )
        )
        if assigned:
            transfer += 1
        else:
            auto_closed += 1
        approved = t.close_result == CloseResult.APPROVED.value
        if approved:
            payout += Decimal(str(t.approve_amount or 0))

        recommend = ai_audit.llm_raw_json.get("recommend_action")
        final = "APPROVE" if approved else "REJECT"
        if recommend in ("APPROVE", "REJECT") and recommend != final:
            mismatch += 1
            if recommend == "APPROVE" and final == "REJECT":
                misjudge += 1  # LLM 推荐同意但最终驳回 = 人工拦截的错判

    agree_rate = round((judged_total - mismatch) / judged_total, 4) if judged_total else 0.0
    transfer_rate = round(transfer / judged_total, 4) if judged_total else 0.0

    row = await session.scalar(
        select(EvalReportModel).where(EvalReportModel.report_date == today)
    )
    if row is None:
        row = EvalReportModel(report_date=today)
        session.add(row)
    row.judged_total = judged_total
    row.auto_closed_total = auto_closed
    row.transfer_total = transfer
    row.agree_rate = agree_rate
    row.misjudge_total = misjudge
    row.payout_amount = payout
    await session.flush()

    # 指标供 Prometheus 抓取
    eval_agree_rate.set(agree_rate)
    eval_transfer_rate.set(transfer_rate)
    eval_misjudge_total.set(misjudge)
    return row
