"""core.time 单一时间源：aware/naive 转换与 UTC 一致性。"""
from datetime import UTC, datetime, timedelta, timezone

from app.core.time import to_aware, to_naive, utc_now, utc_now_naive


def test_utc_now_is_aware_utc() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_utc_now_naive_is_naive() -> None:
    assert utc_now_naive().tzinfo is None


def test_to_naive_strips_tz_to_utc() -> None:
    # 东八区 12:00 == UTC 04:00
    dt = datetime(2026, 1, 1, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    naive = to_naive(dt)
    assert naive.tzinfo is None
    assert naive.hour == 4


def test_to_aware_applies_utc() -> None:
    naive = datetime(2026, 1, 1, 4, 0)
    aware = to_aware(naive)
    assert aware.tzinfo == UTC
    assert aware.utcoffset() == timedelta(0)


def test_roundtrip_naive_aware() -> None:
    naive = datetime(2026, 6, 1, 10, 30, 0)
    assert to_naive(to_aware(naive)) == naive
