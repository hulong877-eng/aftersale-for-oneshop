"""证据仓储：只增不改 + 证据文件全局唯一引用（应用层不直接碰 ORM）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.exceptions import BusinessRuleViolation
from app.infrastructure.models import EvidenceFileRefModel, EvidenceModel


@dataclass(frozen=True)
class EvidenceRow:
    seq_no: int
    type: str
    content: str
    file_urls: list[str] | None
    created_by: str
    created_at: datetime


class EvidenceRepository:
    """工单证据的持久化边界：证据只增不改；文件 URL 全局唯一（防一图多赔）。"""

    async def max_seq_no(self, session: AsyncSession, ticket_id: str) -> int:
        value = await session.scalar(
            select(func.max(EvidenceModel.seq_no)).where(EvidenceModel.ticket_id == ticket_id)
        )
        return int(value or 0)

    async def claim_file_urls(
        self, session: AsyncSession, ticket_id: str, urls: set[str]
    ) -> None:
        """占用证据文件全局引用；任一 URL 已被别的工单使用 → 拒绝整批写入。"""
        for url in sorted(urls):
            async with session.begin_nested():
                session.add(EvidenceFileRefModel(url=url, ticket_id=ticket_id))
                try:
                    await session.flush()
                except IntegrityError as exc:
                    raise BusinessRuleViolation("证据文件已在其他工单使用，请上传新的凭证") from exc

    async def add_items(
        self,
        session: AsyncSession,
        ticket_id: str,
        items: list[dict],
        created_by: str,
        start_seq: int,
    ) -> int:
        for offset, item in enumerate(items, start=1):
            session.add(
                EvidenceModel(
                    ticket_id=ticket_id,
                    seq_no=start_seq + offset,
                    type=item["type"],
                    content=item["content"],
                    file_urls=item.get("file_urls") or None,
                    created_by=created_by,
                )
            )
        return len(items)

    async def list_by_ticket(self, session: AsyncSession, ticket_id: str) -> list[EvidenceRow]:
        rows = await session.scalars(
            select(EvidenceModel)
            .where(EvidenceModel.ticket_id == ticket_id)
            .order_by(EvidenceModel.seq_no)
        )
        return [
            EvidenceRow(r.seq_no, r.type, r.content, r.file_urls, r.created_by, r.created_at)
            for r in rows
        ]