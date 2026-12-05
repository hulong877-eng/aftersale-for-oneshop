"""人工工作台仓储：客服分配 + 样本打标"""
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import BusinessRuleViolation
from app.infrastructure.models import CsAssignModel, SampleLabelModel


class CsAssignRepository:
    async def get_active(self, session: AsyncSession, ticket_id: str) -> CsAssignModel | None:
        return await session.scalar(
            select(CsAssignModel).where(
                CsAssignModel.ticket_id == ticket_id, CsAssignModel.status == "ACTIVE"
            )
        )

    async def assign(self, session: AsyncSession, ticket_id: str, cs_id: str) -> CsAssignModel:
        """唯一有效分配：ticket_id 唯一约束兜底并发抢单"""
        row = CsAssignModel(ticket_id=ticket_id, cs_id=cs_id, status="ACTIVE")
        # SAVEPOINT：抢单失败只回滚这条分配，不回滚请求事务里的其他工作
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            raise BusinessRuleViolation("该工单已被其他客服领取") from None
        return row

    async def release(self, session: AsyncSession, ticket_id: str) -> None:
        """释放当前分配：删除占用行，工单可重新领取（唯一键只约束在办工单）。"""
        row = await self.get_active(session, ticket_id)
        if row is not None:
            await session.delete(row)
            await session.flush()


class SampleLabelRepository:
    async def add(
        self,
        session: AsyncSession,
        ticket_id: str,
        label_type: str,
        labeled_by: str,
        note: str | None,
    ) -> SampleLabelModel:
        row = SampleLabelModel(
            ticket_id=ticket_id, label_type=label_type, labeled_by=labeled_by, note=note
        )
        session.add(row)
        await session.flush()
        return row
