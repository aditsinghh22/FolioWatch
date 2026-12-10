"""IST timezone, NSE holiday calendar, market-hours, and Zerodha expiry helpers."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# Standard Indian equity segment weekday trading holidays for 2026 (NSE circular).
NSE_HOLIDAYS_2026: set[date] = {
    date(2026, 1, 26),   # Republic Day
    date(2026, 3, 3),    # Holi
    date(2026, 3, 26),   # Shri Ram Navami
    date(2026, 3, 31),   # Shri Mahavir Jayanti
    date(2026, 4, 3),    # Good Friday
    date(2026, 4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2026, 5, 1),    # Maharashtra Day
    date(2026, 5, 28),   # Bakri Id
    date(2026, 6, 26),   # Muharram
    date(2026, 9, 14),   # Ganesh Chaturthi
    date(2026, 10, 2),   # Mahatma Gandhi Jayanti
    date(2026, 10, 20),  # Dussehra
    date(2026, 11, 10),  # Diwali-Balipratipada
    date(2026, 11, 24),  # Prakash Gurpurb Sri Guru Nanak Dev
    date(2026, 12, 25),  # Christmas
}

MARKET_OPEN_TIME = time(9, 15)
MARKET_CLOSE_TIME = time(15, 30)
ZERODHA_EXPIRY_TIME_IST = time(6, 0)


def _to_ist(dt: datetime | None) -> datetime:
    """Convert an optional datetime to IST, treating naive datetimes as IST."""
    if dt is None:
        return now_ist()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def now_ist() -> datetime:
    """Return the current timezone-aware datetime in Asia/Kolkata (IST)."""
    return datetime.now(tz=IST)


def now_utc() -> datetime:
    """Return the current timezone-aware datetime in UTC."""
    return datetime.now(tz=UTC)


def today_ist_str() -> str:
    """Return today's date string (YYYY-MM-DD) in IST."""
    return now_ist().date().isoformat()


def next_zerodha_expiry_utc(ref: datetime | None = None) -> datetime:
    """Return the next 06:00:00 IST token expiry timestamp converted to UTC."""
    ref_ist = _to_ist(ref)
    today_expiry_ist = datetime.combine(ref_ist.date(), ZERODHA_EXPIRY_TIME_IST, tzinfo=IST)
    if ref_ist < today_expiry_ist:
        expiry_ist = today_expiry_ist
    else:
        expiry_ist = today_expiry_ist + timedelta(days=1)
    return expiry_ist.astimezone(UTC)


def is_nse_holiday(d: date) -> bool:
    """Return True if the given date is an NSE equity trading holiday."""
    target_date = d.date() if isinstance(d, datetime) else d
    return target_date in NSE_HOLIDAYS_2026


def is_market_open(dt: datetime | None = None) -> bool:
    """Return True iff the given (or current) IST time is within NSE trading hours."""
    ist_dt = _to_ist(dt)
    if ist_dt.weekday() > 4:
        return False
    if is_nse_holiday(ist_dt.date()):
        return False
    return MARKET_OPEN_TIME <= ist_dt.time() <= MARKET_CLOSE_TIME
