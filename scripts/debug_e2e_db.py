"""查询 e2e 数据库验证链路状态（UTF-8 输出，支持 SQLite 与 MySQL）

数据库由环境变量 E2E_DB_URL 指定：
  - sqlite 开头 → 本地 e2e_tmp.db
  - mysql 开头 → 解析为 host/port/user/password/db 连接
"""
import asyncio
import contextlib
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")

DB_URL = os.environ.get("E2E_DB_URL", "sqlite+aiosqlite:///./e2e_tmp.db")

SQLS = {
    "TICKETS": (
        "select ticket_id,order_id,lifecycle,queue,fund_state,close_result,risk_level,route,"
        "approve_amount,version from ticket order by ticket_id"
    ),
    "AUDIT": "select ticket_id,action,from_status,to_status,operator_role from ticket_audit_log order by id",
    "FUND": "select fund_id,ticket_id,status,retry_count,callback_id from fund_record order by fund_id",
    "USER_RISK": "select buyer_id,risk_level,today_payout,total_payout,last_payout_date from user_risk",
    "ROUTE_AUDIT": "select ticket_id, action, note from ticket_audit_log where action like 'ROUTE%' order by id",
    "AGENT_EVIDENCE": "select ticket_id, prompt_version from ticket_agent_evidence",
    "DEDUP_COUNT": "select count(*) from event_dedup",
    "SETTLEMENT": (
        "select ticket_id,round_no,amount,status,fund_id from settlement_reservation order by ticket_id,round_no"
    ),
}


async def main() -> None:
    if DB_URL.startswith("mysql"):
        import asyncmy

        conn = await asyncmy.connect(
            host="127.0.0.1", port=3306,
            user="aftersale", password="aftersale", db="aftersale", charset="utf8mb4",
        )
        cursor = await conn.cursor()

        async def query(sql: str):
            await cursor.execute(sql)
            return await cursor.fetchall()

    else:
        import aiosqlite

        conn = await aiosqlite.connect("e2e_tmp.db")
        cursor = await conn.cursor()

        async def query(sql: str):
            await cursor.execute(sql)
            return await cursor.fetchall()

    for name, sql in SQLS.items():
        print(f"{name}:", await query(sql))
    with contextlib.suppress(Exception):
        await conn.close()


asyncio.run(main())
