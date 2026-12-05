"""打印 RabbitMQ 队列堆积与消费者数（e2e 断言用：q.ai_judge 应无消息 = 简单单不过 LLM）"""
import asyncio
import sys

sys.path.insert(0, ".")

import aio_pika  # noqa: E402

QUEUES = [
    "q.info_verify", "q.triage", "q.agent_complex", "q.ai_judge",
    "q.risk_eval", "q.fund_exec", "q.fund_callback", "q.notify", "q.dlx",
]


async def main() -> None:
    conn = await aio_pika.connect_robust("amqp://guest:guest@127.0.0.1:5672/")
    ch = await conn.channel()
    for name in QUEUES:
        try:
            q = await ch.declare_queue(name, durable=True, passive=True)
            print(f"QUEUE {name} messages={q.declaration_result.message_count}")
        except Exception as exc:
            print(f"QUEUE {name} missing ({exc})")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
