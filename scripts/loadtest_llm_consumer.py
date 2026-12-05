"""Agent 队列吞吐压测（复杂纠纷单）：N 张 PROCESSING 工单 + TICKET_AGENT_DISPATCHED 洪峰

前提：worker 已启动（同一 DB_URL，LLM mock），Mock 上游已启动（物流/知识库工具）。
用法：
    $env:DB_URL='mysql+asyncmy://aftersale:aftersale@127.0.0.1:3306/aftersale_loadtest?charset=utf8mb4'
    python scripts/loadtest_llm_consumer.py --count 500
输出：发布耗时、Agent 消化吞吐（judged/秒）。
"""
import argparse
import asyncio
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal

sys.path.insert(0, ".")

from sqlalchemy import func, select  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.domain.enums import EventType, TicketStatus  # noqa: E402
from app.domain.events import DomainEvent  # noqa: E402
from app.infrastructure.db import SessionLocal  # noqa: E402
from app.infrastructure.events import build_publisher  # noqa: E402
from app.infrastructure.models import EvidenceModel, TicketModel  # noqa: E402
from app.infrastructure.repositories.event_repo import OrderSnapshotRepository  # noqa: E402


async def seed_tickets(count: int) -> list[str]:
    ids: list[str] = []
    async with SessionLocal() as session:
        for i in range(count):
            tid = f"AS20261202{30000000 + i:08X}"
            ids.append(tid)
            session.add(
                TicketModel(
                    ticket_id=tid,
                    apply_no=f"AP_LTAGENT_{i}",
                    order_id=f"ORD-LTAGENT-{i}",
                    buyer_id=f"buyer_{i % 50}",
                    claim_type="REFUND",
                    claim_amount=Decimal("10.00"),
                    status=TicketStatus.PROCESSING.value,
                    risk_level="LOW",
                    route="COMPLEX",
                    approve_amount=Decimal("0"),
                    appeal_count=0,
                    trace_id=f"lt_{i}",
                    version=2,
                )
            )
            session.add(
                EvidenceModel(
                    ticket_id=tid, seq_no=1, type="TEXT",
                    content="商品有划痕，与描述不符", created_by=f"buyer_{i % 50}",
                )
            )
        await session.commit()
    async with SessionLocal() as session:
        for i, tid in enumerate(ids):
            await OrderSnapshotRepository().add(
                session, tid,
                {"order_id": tid[-8:], "paid_amount": 100.0, "status": "DELIVERED",
                 "created_at": datetime.now(UTC).isoformat()},
                {"buyer_id": f"buyer_{i % 50}"}, {"passed": True},
            )
        await session.commit()
    return ids


async def publish_events(ids: list[str]) -> None:
    publisher = build_publisher()
    t0 = time.monotonic()
    for tid in ids:
        await publisher.publish(
            DomainEvent(EventType.TICKET_AGENT_DISPATCHED, tid, payload={"route": "COMPLEX"})
        )
    print(f"published {len(ids)} agent events in {time.monotonic() - t0:.2f}s")


async def wait_judged(expected: int, max_wait: float = 180.0) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < max_wait:
        async with SessionLocal() as session:
            done = int(
                (
                    await session.scalar(
                        select(func.count()).where(TicketModel.recommend_result.is_not(None))
                    )
                )
                or 0
            )
        if done >= expected:
            elapsed = time.monotonic() - t0
            print(f"AGENT JUDGED {done}/{expected} in {elapsed:.2f}s -> {done / elapsed:.1f} tickets/s")
            return done / elapsed
        await asyncio.sleep(2)
    print("TIMEOUT waiting for agent judging")
    return 0.0


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=500)
    args = parser.parse_args()
    settings = get_settings()
    print(f"LLM mock={settings.llm.mock} concurrency={settings.llm.max_concurrency}")
    ids = await seed_tickets(args.count)
    await publish_events(ids)
    await wait_judged(args.count)


if __name__ == "__main__":
    asyncio.run(main())
