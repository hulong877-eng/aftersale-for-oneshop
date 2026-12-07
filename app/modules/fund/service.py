"""资金执行与回调服务（docs/03 模块7，重中之重）：

原则：
- fund_id 全局唯一 = 幂等号：资金系统按它防重复扣款，售后侧同一工单不重复发起
- 回调必须验签 + 幂等：已处理过的回调直接返回成功，不重复变更
- 工单状态与资金状态两套解耦：审批 ≠ 钱到账
- 发起失败不自动重试给钱：留给对账任务按真实状态收敛
"""
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.time import utc_now_naive
from app.domain.actor import SYSTEM
from app.domain.enums import EventType, OperatorRole, TicketStatus
from app.domain.events import DomainEvent
from app.domain.exceptions import BusinessRuleViolation, TicketNotFoundException
from app.domain.ticket.ticket import Ticket
from app.infrastructure.audit import record_audit
from app.infrastructure.events import EventPublisher
from app.infrastructure.models import FundRecordModel
from app.infrastructure.outbox import stage_event
from app.infrastructure.repositories.ticket_repo import TicketRepository
from app.modules.fund.client import FundClient
from app.modules.fund.fund_repo import FundRepository
from app.modules.fund.signing import verify_callback_sign
from app.modules.risk.user_risk_repo import UserRiskRepository
from app.modules.settlement.repository import SettlementRepository

log = logging.getLogger(__name__)
_SYSTEM = "system_agent"

RETRY_BASE_SECONDS = 5  # 发起侧指数退避基数：5s → 10s → 20s → 40s


def backoff_delay(retry_count: int) -> timedelta:
    """发起侧指数退避：第 n 次失败后延迟 5·2^(n-1) 秒。"""
    seconds = RETRY_BASE_SECONDS * (2 ** max(0, retry_count - 1))
    return timedelta(seconds=seconds)


def gen_fund_id() -> str:
    return f"FD{datetime.now(UTC).strftime('%Y%m%d')}{uuid4().hex[:12].upper()}"


class FundService:
    def __init__(
        self,
        session: AsyncSession,
        publisher: EventPublisher,
        fund_client: FundClient | None = None,
    ) -> None:
        self.session = session
        self.publisher = publisher
        self.fund_client = fund_client
        self.repo = TicketRepository()
        self.fund_repo = FundRepository()
        self.settlement_repo = SettlementRepository()
        self.settings = get_settings().fund

    # ---------- 发起赔付（TICKET_APPROVED 消费） ----------

    async def exec_payout(self, event: DomainEvent) -> None:
        ticket = await self.repo.get(self.session, event.ticket_id)
        if ticket is None:
            raise TicketNotFoundException(f"工单不存在: {event.ticket_id}")
        if ticket.status != TicketStatus.FUNDING:
            return  # 晚到/重复事件
        if ticket.final_result is None or ticket.final_result.value != "APPROVE":
            return

        # 幂等：同一工单同一申诉轮次只发起一次赔付；新一轮也必须重新取得结算授权
        attempt = ticket.appeal_count or 0
        existing = await self.fund_repo.get_by_ticket_attempt(
            self.session, ticket.ticket_id, attempt
        )
        if existing is not None:
            return

        # 审批金额为 0 与「未设置」必须区分：0 是明确的不打款，绝不能回退成诉求全额
        amount = (
            ticket.approve_amount
            if ticket.approve_amount is not None
            else ticket.claim_amount
        )
        if amount is None or Decimal(str(amount)) <= 0:
            raise BusinessRuleViolation(f"审批金额非正数，拒绝发起打款：{amount}")
        reservation = await self.settlement_repo.active_reservation(
            self.session, ticket.ticket_id, attempt, amount
        )

        fund = FundRecordModel(
            fund_id=gen_fund_id(),
            ticket_id=ticket.ticket_id,
            order_id=ticket.order_id,
            appeal_seq=attempt,
            amount=amount,
            status="INIT",
        )
        await self.fund_repo.add(self.session, fund)
        reservation.fund_id = fund.fund_id
        await self.session.flush()

        # 资金流水号投影回工单：走聚合根 + 乐观锁，不再裸 SQL 绕过 version/审计
        ticket.fund_flow_id = fund.fund_id
        ticket.touch()
        await self.repo.persist(self.session, ticket)

        if self.fund_client is None:  # 不能依赖 assert（python -O 会失效）
            raise BusinessRuleViolation("资金客户端未注入，无法发起打款")
        notify_url = f"{self.settings.callback_base_url}/api/v1/callback/fund"
        try:
            await self.fund_client.payout(fund.fund_id, ticket.order_id, amount, notify_url)
            fund.status = "PROCESSING"
            fund.next_retry_at = None
        except Exception:
            # 发起失败：保留 INIT + 退避调度，由 retry_due_payouts 快速重试（不再等 300s 对账兜底）
            fund.retry_count += 1
            fund.next_retry_at = utc_now_naive() + backoff_delay(fund.retry_count)
            log.warning(
                "payout request failed, backoff retry=%d fund=%s",
                fund.retry_count, fund.fund_id,
            )

        await self._audit(
            ticket, "FUND_REQUESTED", None, note=f"fund_id={fund.fund_id} status={fund.status}"
        )
        await self.session.flush()

    # ---------- 回调签收（API 层，轻量化） ----------

    async def receive_callback(self, payload: dict) -> bool:
        """验签 + 幂等签收：只写流水 + 投递事件，重逻辑由消费者处理（docs/03 模块7）"""
        required = ("fund_id", "callback_id", "status", "timestamp", "sign")
        missing = [k for k in required if not payload.get(k)]
        if missing:
            raise BusinessRuleViolation(f"回调缺少必填字段：{','.join(missing)}")
        if not verify_callback_sign(
            payload["fund_id"],
            payload["callback_id"],
            payload["status"],
            payload["timestamp"],
            payload["sign"],
            self.settings.callback_sign_secret,
            self.settings.sign_tolerance_seconds,
        ):
            raise BusinessRuleViolation("回调验签失败")

        fund = await self.fund_repo.get(self.session, payload["fund_id"])
        if fund is None:
            raise TicketNotFoundException(f"资金流水不存在: {payload['fund_id']}")

        # SUCCESS 是不可逆终态：对账可能已先行收敛（只写 status 不写 callback_id），
        # 此时迟到的 FAILED 回调不得把「已到账」覆盖成「失败」
        if fund.status == "SUCCESS":
            return False

        if fund.callback_id == payload["callback_id"]:
            return False  # 同一回调重复推送：直接返回，不重复变更
        # 幂等维度是 callback_id（一次出款请求一次回调），不是 fund_id：
        # 打款失败后人工重试会**产生新的 callback_id**，若按 fund_id 一刀切拒绝，
        # 重试成功的回调永远进不来，工单会永久停在 FUNDING（钱已到账、系统不知道）。
        # 单调性由上面的 SUCCESS 终态保护兜底：已到账不会被迟到的 FAILED 覆盖。

        fund.callback_id = payload["callback_id"]
        fund.callback_raw = payload
        if payload["status"] == "SUCCESS":
            fund.status = "SUCCESS"
            fund.paid_at = (
                datetime.fromisoformat(payload["paid_at"])
                if payload.get("paid_at")
                else datetime.now(UTC)
            )
        else:
            fund.status = "FAILED"
        # 回调状态与到账事件同事务提交（stage 在 commit 之前）
        stage_event(
            self.session,
            DomainEvent(
                EventType.FUND_CALLBACK_RECEIVED,
                fund.ticket_id,
                payload={"fund_id": fund.fund_id, "status": fund.status, "amount": str(fund.amount)},
            ),
        )
        await self.session.flush()
        from app.infrastructure.metrics import fund_callback_total

        fund_callback_total.labels(status=fund.status).inc()
        return True

    # ---------- 回调收敛（q.fund_callback 消费 / 对账任务复用） ----------

    async def apply_callback(self, event: DomainEvent) -> None:
        # 只认 fund_id：工单从流水反查，结构上杜绝「流水↔工单」错配收敛错误工单
        await self.apply_callback_by_fund_id(event.payload["fund_id"], event.payload["status"])

    async def apply_callback_by_fund_id(self, fund_id: str, status: str) -> None:
        fund = await self.fund_repo.get(self.session, fund_id)
        if fund is None:
            raise TicketNotFoundException("回调对应的流水不存在")
        ticket = await self.repo.get(self.session, fund.ticket_id)
        if ticket is None:
            raise TicketNotFoundException("流水对应的工单不存在")
        # 契约：资金收敛作用于「在途/悬单」两类状态（FUND_FAILED 资金侧成功可直转终态）
        if ticket.status not in (TicketStatus.FUNDING, TicketStatus.FUND_FAILED):
            return  # 已收敛过（重复/晚到回调）

        if status == "SUCCESS":
            await self._apply_success(ticket, fund)
        elif ticket.status is TicketStatus.FUNDING:
            # 已 FAILED 再收 FAILED = 重复回调：幂等 no-op（不允许 self-transition）
            await self._apply_failed(ticket, fund)

    async def _apply_success(self, ticket: Ticket, fund: FundRecordModel) -> None:
        # 不变量：物流动作未完成（取消发货/拦截未成功）不得关闭为退款成功
        from app.modules.fulfillment.logistics import LogisticsTaskService

        await LogisticsTaskService(self.session).ensure_no_unfinished(
            ticket.ticket_id, ticket.appeal_count or 0
        )
        before = ticket.snapshot()
        ticket.transition(TicketStatus.SUCCESS_CLOSED, _SYSTEM, OperatorRole.SYSTEM_AGENT)
        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "FUND_SUCCESS", before, note=f"fund_id={fund.fund_id}")
        # 结算账本确认：预占转已结算；画像累计仅作展示，不再作为限额依据
        await self.settlement_repo.confirm(
            self.session, ticket.ticket_id, ticket.appeal_count or 0, fund.fund_id
        )
        await self._accumulate_payout(ticket.buyer_id, fund.amount)
        await self.session.flush()
        # 赔付成功通知：M5 notify 消费 FUND_CALLBACK_RECEIVED(status=SUCCESS) 推送买家

    async def _apply_failed(self, ticket: Ticket, fund: FundRecordModel) -> None:
        before = ticket.snapshot()
        ticket.transition(TicketStatus.FUND_FAILED, _SYSTEM, OperatorRole.SYSTEM_AGENT)
        await self.repo.persist(self.session, ticket)
        await self._audit(ticket, "FUND_FAILED", before, note=f"fund_id={fund.fund_id}")
        # 授权保持 RESERVED：悬单仍需按同一 fund_id 幂等重试；只有终态关闭才释放。
        await self.session.flush()
        from app.infrastructure.metrics import suspend_tickets

        suspend_tickets.inc()

    async def _accumulate_payout(self, buyer_id: str, amount: Decimal) -> None:
        """画像累计只用于展示，同样走数据库原子加法（跨日重置在 SQL 内完成）。"""
        from app.infrastructure.models import UserRiskModel

        today = datetime.now(UTC).strftime("%Y-%m-%d")
        repo = UserRiskRepository()
        risk = await repo.get_or_create(self.session, buyer_id)
        m = UserRiskModel
        await self.session.execute(
            update(m)
            .where(m.buyer_id == buyer_id)
            .values(
                today_payout=case(
                    (m.last_payout_date != today, amount),
                    else_=m.today_payout + amount,
                ),
                total_payout=m.total_payout + amount,
                last_payout_date=today,
            )
        )
        await self.session.flush()
        await self.session.refresh(risk)

    # ---------- 审计 ----------

    async def _audit(self, ticket: Ticket, action: str, before: dict | None, note: str) -> None:
        await record_audit(self.session, ticket, action, SYSTEM, before=before, note=note)
