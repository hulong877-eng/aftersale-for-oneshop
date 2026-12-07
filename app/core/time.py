"""时间工具（唯一时间源）。

约定：数据库列统一存 **UTC naive**；业务比较/截止/事件时间用 **UTC aware**；
出库给外部系统（ISO 字符串）时再转 aware。禁止业务代码直接调 `datetime.now`，
一律经这里，避免 aware/naive 混用导致的时区雷。
"""
from __future__ import annotations

from datetime import UTC, datetime


def utc_now() -> datetime:
    """当前 UTC 时间（aware），用于比较、截止时间、领域事件时间戳。"""
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """当前 UTC 时间（naive），用于写数据库列。"""
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive(dt: datetime) -> datetime:
    """任意时间 → 入库用的 UTC naive。naive 输入按已是 UTC 处理。"""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def to_aware(dt: datetime) -> datetime:
    """任意时间 → UTC aware。naive 输入按已是 UTC 处理。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
