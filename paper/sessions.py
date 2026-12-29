"""NYSE trading sessions and the times the daily job works to (all New York time)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
SETTLE_AFTER = timedelta(hours=2)        # daily bars are taken as final from here
ORDER_CUTOFF = timedelta(minutes=20)     # orders must be on record this long before the close


@lru_cache(maxsize=8)
def _closes(year: int) -> dict[date, datetime]:
    import pandas_market_calendars as mcal
    s = mcal.get_calendar("NYSE").schedule(f"{year}-01-01", f"{year}-12-31")
    return {d.date(): c.to_pydatetime().astimezone(NY)
            for d, c in s["market_close"].items()}


def close_of(d: date) -> datetime | None:
    """The session's close (13:00 on half days), or None if the market is shut."""
    return _closes(d.year).get(d)


def sessions(start: date, end: date) -> list[date]:
    out = [d for y in range(start.year, end.year + 1) for d in _closes(y)]
    return sorted(d for d in out if start <= d <= end)


def prev_session(d: date) -> date:
    return sessions(d - timedelta(days=14), d - timedelta(days=1))[-1]


def next_session(d: date) -> date:
    return sessions(d + timedelta(days=1), d + timedelta(days=14))[0]


def cutoff(d: date) -> datetime:
    return close_of(d) - ORDER_CUTOFF


def last_settleable(now: datetime) -> date:
    """Latest session whose close is at least SETTLE_AFTER ago."""
    today = now.astimezone(NY).date()
    return [d for d in sessions(today - timedelta(days=14), today)
            if close_of(d) + SETTLE_AFTER <= now][-1]


def order_target(now: datetime) -> date | None:
    """The session orders may be recorded for right now: the one after the last
    settleable session, until its cutoff. None between cutoff and settling."""
    d = next_session(last_settleable(now))
    return d if now <= cutoff(d) else None
