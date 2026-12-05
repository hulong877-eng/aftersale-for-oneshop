"""资金流水仓储"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.models import FundRecordModel


class FundRepository:
    async def get(self, session: AsyncSession, fund_id: str) -> FundRecordModel | None:
        return await session.get(FundRecordModel, fund_id)

    async def get_by_ticket(self, session: AsyncSession, ticket_id: str) -> FundRecordModel | None:
        return await session.scalar(
            select(FundRecordModel)
            .where(FundRecordModel.ticket_id == ticket_id)
            .order_by(FundRecordModel.created_at.desc())
        )

    async def get_by_ticket_attempt(
        self, session: AsyncSession, ticket_id: str, appeal_seq: int
    ) -> FundRecordModel | None:
        """按 (工单, 申诉轮次) 取流水：申诉重开后视为新一轮，可重新发起赔付"""
        return await session.scalar(
            select(FundRecordModel).where(
                FundRecordModel.ticket_id == ticket_id,
                FundRecordModel.appeal_seq == appeal_seq,
            )
        )

    async def add(self, session: AsyncSession, fund: FundRecordModel) -> None:
        session.add(fund)
        await session.flush()
