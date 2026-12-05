"""事件去重 + 核验快照仓储"""
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.models import EventDedupModel, OrderSnapshotModel


class DedupRepository:
    """消费幂等：**先查后标**，标记与业务写在同一事务里成功提交。

    为什么不用 SAVEPOINT 认领：pysqlite 的 SAVEPOINT/RELEASE 会把事务直接提交，
    于是「认领了但处理失败」的事件会被永久去重（静默丢事件、工单卡 INIT）。
    现在改成：
      - seen() 只读判断（重复投递 → 跳过）；
      - mark() 在处理**成功后**由 worker 写入，与业务改动同事务提交；
      - mark 用 dialect 的 INSERT ... IGNORE/ON CONFLICT DO NOTHING，不抛异常、不需要存档点。
    代价：并发重复投递可能各处理一次（队列内串行，业务侧另有幂等），换取「失败必可重试」。
    """

    async def seen(self, session: AsyncSession, event_id: str, consumer: str) -> bool:
        row = await session.scalar(
            select(EventDedupModel.event_id).where(
                EventDedupModel.event_id == event_id,
                EventDedupModel.consumer == consumer,
            )
        )
        return row is not None

    async def mark(self, session: AsyncSession, event_id: str, consumer: str) -> None:
        """幂等标记（insert-ignore）：已存在则无操作，不抛异常、不中毒事务"""
        values = {"event_id": event_id, "consumer": consumer}
        dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            await session.execute(mysql_insert(EventDedupModel).prefix_with("IGNORE").values(**values))
        else:
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(EventDedupModel).values(**values)
            await session.execute(
                stmt.on_conflict_do_nothing(index_elements=["event_id", "consumer"])
            )


class OrderSnapshotRepository:
    async def add(
        self,
        session: AsyncSession,
        ticket_id: str,
        order: dict | None,
        user: dict | None,
        verify_result: dict | None,
    ) -> None:
        session.add(
            OrderSnapshotModel(
                ticket_id=ticket_id,
                order_json=order,
                user_json=user,
                verify_result_json=verify_result,
            )
        )

    async def get(self, session: AsyncSession, ticket_id: str) -> OrderSnapshotModel | None:
        return await session.get(OrderSnapshotModel, ticket_id)
