"""Asia / London / New York session tracking, DST-aware.

Defaults are the CORE-X-2.5 inputs: each session is defined in its own exchange time zone, so the
UTC window moves with daylight saving exactly as `time(timeframe.period, "HHMM-HHMM:1234567", tz)`
does in Pine. When sessions overlap the primary one is New York, then London, then Asia — the
same priority the indicator uses for `sessCvdNow` and for the `session` JSON field.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class SessionDef:
    key: str  # asia | london | ny (matches the JSON `session` values)
    tz: str
    start: time
    end: time

    def contains(self, ts: datetime) -> bool:
        local = ts.astimezone(ZoneInfo(self.tz)).time()
        if self.start <= self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end  # window crossing local midnight

    def window_for(self, day: datetime) -> tuple[datetime, datetime]:
        """UTC start/end of this session on the local calendar date of `day`."""
        zone = ZoneInfo(self.tz)
        d = day.astimezone(zone).date()
        start = datetime.combine(d, self.start, zone)
        end_date = d if self.start <= self.end else d + timedelta(days=1)
        end = datetime.combine(end_date, self.end, zone)
        return start.astimezone(UTC), end.astimezone(UTC)


ASIA = SessionDef("asia", "Asia/Tokyo", time(9, 0), time(15, 0))
LONDON = SessionDef("london", "Europe/London", time(8, 0), time(16, 30))
NEW_YORK = SessionDef("ny", "America/New_York", time(8, 0), time(17, 0))
PRIORITY = (NEW_YORK, LONDON, ASIA)


def active_sessions(ts: datetime) -> list[str]:
    if ts.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return [s.key for s in PRIORITY if s.contains(ts)]


def primary_session(ts: datetime) -> str:
    active = active_sessions(ts)
    return active[0] if active else "none"


def bar_session(bar_open: datetime) -> str:
    """Pine's time(timeframe.period, sess) tests the bar's open time; do the same."""
    return primary_session(bar_open)
