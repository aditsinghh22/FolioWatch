"""Unit tests for app.time_utils (IST market hours, holidays, Zerodha expiry)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.time_utils import (
    IST,
    NSE_HOLIDAYS_2026,
    is_market_open,
    is_nse_holiday,
    next_zerodha_expiry_utc,
    now_ist,
    now_utc,
    today_ist_str,
)


def test_ist_constant_and_now_helpers() -> None:
    assert IST == ZoneInfo("Asia/Kolkata")
    ist_now = now_ist()
    utc_now = now_utc()
    assert ist_now.tzinfo == IST
    assert utc_now.tzinfo == UTC
    assert today_ist_str() == ist_now.date().isoformat()


@pytest.mark.parametrize(
    ("dt_ist", "expected"),
    [
        # Regular trading weekday (Wednesday, June 10, 2026) boundary checks
        (datetime(2026, 6, 10, 9, 14, tzinfo=IST), False),
        (datetime(2026, 6, 10, 9, 15, tzinfo=IST), True),
        (datetime(2026, 6, 10, 12, 0, tzinfo=IST), True),
        (datetime(2026, 6, 10, 15, 30, tzinfo=IST), True),
        (datetime(2026, 6, 10, 15, 31, tzinfo=IST), False),
        # Weekends (Saturday June 13 & Sunday June 14, 2026)
        (datetime(2026, 6, 13, 11, 0, tzinfo=IST), False),
        (datetime(2026, 6, 14, 11, 0, tzinfo=IST), False),
        # NSE holidays (Republic Day & Gandhi Jayanti 2026)
        (datetime(2026, 1, 26, 11, 0, tzinfo=IST), False),
        (datetime(2026, 10, 2, 11, 0, tzinfo=IST), False),
    ],
)
def test_is_market_open_boundaries_weekends_and_holidays(
    dt_ist: datetime,
    expected: bool,
) -> None:
    assert is_market_open(dt_ist) is expected


def test_is_market_open_converts_utc_to_ist() -> None:
    # 03:45 UTC == 09:15 IST on Wednesday June 10, 2026
    assert is_market_open(datetime(2026, 6, 10, 3, 45, tzinfo=UTC)) is True
    # 03:44 UTC == 09:14 IST
    assert is_market_open(datetime(2026, 6, 10, 3, 44, tzinfo=UTC)) is False
    # 10:00 UTC == 15:30 IST
    assert is_market_open(datetime(2026, 6, 10, 10, 0, tzinfo=UTC)) is True
    # 10:01 UTC == 15:31 IST
    assert is_market_open(datetime(2026, 6, 10, 10, 1, tzinfo=UTC)) is False


def test_is_nse_holiday() -> None:
    assert date(2026, 1, 26) in NSE_HOLIDAYS_2026
    assert is_nse_holiday(date(2026, 1, 26)) is True
    assert is_nse_holiday(date(2026, 12, 25)) is True
    assert is_nse_holiday(date(2026, 6, 10)) is False


def test_next_zerodha_expiry_utc() -> None:
    # Before 06:00 IST -> expires today 06:00 IST (00:30 UTC)
    before_six = datetime(2026, 6, 10, 5, 59, 59, tzinfo=IST)
    assert next_zerodha_expiry_utc(before_six) == datetime(2026, 6, 10, 0, 30, 0, tzinfo=UTC)

    # At exactly 06:00 IST -> expires tomorrow 06:00 IST (next day 00:30 UTC)
    at_six = datetime(2026, 6, 10, 6, 0, 0, tzinfo=IST)
    assert next_zerodha_expiry_utc(at_six) == datetime(2026, 6, 11, 0, 30, 0, tzinfo=UTC)

    # Midday IST -> expires tomorrow 06:00 IST
    midday = datetime(2026, 6, 10, 14, 15, 0, tzinfo=IST)
    assert next_zerodha_expiry_utc(midday) == datetime(2026, 6, 11, 0, 30, 0, tzinfo=UTC)

    # UTC input corresponding to 05:30 IST -> expires same day 00:30 UTC
    utc_early = datetime(2026, 6, 10, 0, 0, 0, tzinfo=UTC)
    expiry = next_zerodha_expiry_utc(utc_early)
    assert expiry.tzinfo == UTC
    assert expiry == datetime(2026, 6, 10, 0, 30, 0, tzinfo=UTC)
