"""优雅收尾：消费者在途任务必须被等待（ack/nack 闭环），不因异常中断。"""
import asyncio

from app.consumers.worker import drain_tasks


async def _ok() -> int:
    await asyncio.sleep(0)
    return 1


async def _boom() -> int:
    await asyncio.sleep(0)
    raise RuntimeError("boom")


async def test_drain_awaits_all_and_collects_exceptions() -> None:
    tasks: set[asyncio.Task] = set()
    tasks.add(asyncio.create_task(_ok()))
    tasks.add(asyncio.create_task(_boom()))

    results = await drain_tasks(tasks)

    assert len(results) == 2
    assert results.count(None) == 1  # 成功那个是 None
    assert sum(1 for r in results if isinstance(r, RuntimeError)) == 1


async def test_drain_empty() -> None:
    assert await drain_tasks(set()) == []
