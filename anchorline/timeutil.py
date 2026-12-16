"""Time helpers. All trading logic runs in US Eastern time; storage is UTC ISO strings."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def now_et() -> datetime:
    return now_utc().astimezone(ET)


def iso(dt: datetime) -> str:
    """Canonical storage format: UTC, second precision, sortable as text."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    # Alpaca sometimes returns nanoseconds; trim fractional part to microseconds
    if "." in s:
        head, rest = s.split(".", 1)
        i = 0
        while i < len(rest) and rest[i].isdigit():
            i += 1
        frac, tz = rest[:i], rest[i:]
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def hhmm(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))


def at_et(d: date, hm: str) -> datetime:
    return datetime.combine(d, hhmm(hm), tzinfo=ET)


def et_day_start_utc_iso(d: date) -> str:
    return iso(datetime.combine(d, time(0, 0), tzinfo=ET))


# NYSE full-day closures that fall on weekdays near the pilot (the broker's clock is still the authority for trading)
MARKET_HOLIDAYS = {date(2026, 11, 26), date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18)}


def weekday_sessions(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 and d not in MARKET_HOLIDAYS:
            out.append(d)
        d += timedelta(days=1)
    return out


def nth_session(sessions: list[date], start: date, n: int) -> date:
    """The n-th trading session counting `start` (if it is a session) as session 1."""
    s = sorted(d for d in sessions if d >= start)
    if not s:
        return start
    return s[min(max(n, 1) - 1, len(s) - 1)]


def fmt_et(dt: datetime | None) -> str:
    if not dt:
        return "—"
    return dt.astimezone(ET).strftime("%a %d %b %H:%M ET")


def fmt_both(dt: datetime | None) -> str:
    if not dt:
        return "—"
    return f"{dt.astimezone(ET):%a %d %b %H:%M} ET / {dt.astimezone(IST):%H:%M} IST"
