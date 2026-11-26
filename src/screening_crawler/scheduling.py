"""When a source may be checked, on Ghana time.

docs/decisions/collectors-from-configuration.md and docs/scheduling.md. A source's `schedule`
is either one of the original names (`conditional_polling`, `every_2_hours`, `every_6_hours`,
`daily`, `weekly`) or a mapping:

    schedule:
      check_every: 2h          # how often it may be checked (m, h or d)
      ready_by: "07:00"        # must have been checked successfully in the hours before this
      window: "00:00-05:00"    # may only be fetched inside this window (may cross midnight)
      window_timezone: Africa/Accra   # default; a foreign site can use its own night

Times are Ghana time (`Africa/Accra`: UTC+0 all year, no daylight saving) unless
`window_timezone` says otherwise. The planner never runs a source outside its window, and a
`ready_by` deadline makes it due in the `ready_lead` hours before (default 3) if it has not
been checked successfully since that lead began.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

GHANA = "Africa/Accra"

LEGACY_INTERVALS: dict[str, timedelta] = {
    "conditional_polling": timedelta(hours=2),
    "every_2_hours": timedelta(hours=2),
    "every_6_hours": timedelta(hours=6),
    "daily": timedelta(hours=24),
    "weekly": timedelta(days=7),
    # Added 2026-11-01: gh_judicial declared `monthly` before it was a known name, which the
    # "unknown means always due" rule turned into an attempt every 15 minutes.
    "monthly": timedelta(days=30),
}
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([mhd])$")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_KEYS = {"check_every", "ready_by", "ready_lead", "window", "window_timezone"}


def parse_duration(value: str) -> timedelta:
    match = _DURATION.match(str(value).strip())
    if not match:
        raise ValueError(f"schedule: {value!r} is not a duration such as 30m, 2h or 7d")
    amount, unit = float(match.group(1)), match.group(2)
    return {"m": timedelta(minutes=amount), "h": timedelta(hours=amount), "d": timedelta(days=amount)}[unit]


def parse_clock(value: str) -> time:
    match = _CLOCK.match(str(value).strip())
    if not match:
        raise ValueError(f"schedule: {value!r} is not a 24-hour time such as 07:00")
    return time(int(match.group(1)), int(match.group(2)))


@dataclass(frozen=True, slots=True)
class Timing:
    label: str
    check_every: timedelta | None
    ready_by: time | None = None
    ready_lead: timedelta = timedelta(hours=3)
    window: tuple[time, time] | None = None
    window_timezone: str = GHANA

    def describe_window(self) -> str:
        if self.window is None:
            return "any time"
        start, end = self.window
        return f"{start:%H:%M}-{end:%H:%M} {self.window_timezone}"


def parse_timing(raw: Any) -> Timing:
    if isinstance(raw, str):
        # An unrecognised name keeps the original behaviour: always due, so a misconfigured
        # source is crawled rather than silently starved (docs/scheduling.md).
        return Timing(label=raw, check_every=LEGACY_INTERVALS.get(raw))
    if not isinstance(raw, Mapping):
        raise ValueError("schedule must be a name or a mapping")
    unknown = set(raw) - _KEYS
    if unknown:
        raise ValueError(f"schedule: unknown setting(s) {sorted(unknown)}")
    if "check_every" not in raw:
        raise ValueError("schedule: check_every is required")
    window = None
    if raw.get("window"):
        parts = str(raw["window"]).split("-")
        if len(parts) != 2:
            raise ValueError(f"schedule: window {raw['window']!r} must look like 00:00-05:00")
        window = (parse_clock(parts[0]), parse_clock(parts[1]))
        if window[0] == window[1]:
            raise ValueError("schedule: a window cannot start and end at the same time")
    zone = str(raw.get("window_timezone", GHANA))
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"schedule: unknown time zone {zone!r}") from exc
    timing = Timing(
        label=f"every {raw['check_every']}",
        check_every=parse_duration(raw["check_every"]),
        ready_by=parse_clock(raw["ready_by"]) if raw.get("ready_by") else None,
        ready_lead=parse_duration(raw.get("ready_lead", "3h")),
        window=window,
        window_timezone=zone,
    )
    if timing.ready_by is not None and timing.window is not None:
        # ready_by is Ghana time; it must fall inside the window to be reachable.
        probe = datetime.combine(datetime(2026, 1, 1).date(), timing.ready_by, ZoneInfo(GHANA))
        if not in_window(timing, probe - timedelta(minutes=1)):
            raise ValueError("schedule: ready_by must fall inside the window")
    return timing


def in_window(timing: Timing, now: datetime) -> bool:
    if timing.window is None:
        return True
    local = now.astimezone(ZoneInfo(timing.window_timezone)).time()
    start, end = timing.window
    return start <= local < end if start < end else local >= start or local < end


@dataclass(frozen=True, slots=True)
class Decision:
    due: bool
    reason: str


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def decide(
    timing: Timing,
    *,
    last_started: datetime | None,
    last_good: datetime | None,
    now: datetime,
) -> Decision:
    """Whether a source should run now. `last_started` is its most recent run of any outcome
    (so a failing website is not hammered every timer tick); `last_good` its most recent run that
    published or found nothing new."""
    if not in_window(timing, now):
        return Decision(False, f"outside its window ({timing.describe_window()})")
    if last_started is None:
        return Decision(True, "never run")
    if timing.ready_by is not None:
        ghana_now = now.astimezone(ZoneInfo(GHANA))
        deadline = datetime.combine(ghana_now.date(), timing.ready_by, ZoneInfo(GHANA))
        if deadline <= now:  # the next deadline (a lead can start the evening before)
            deadline += timedelta(days=1)
        lead_start = deadline - timing.ready_lead
        if lead_start <= now < deadline and (last_good is None or last_good < lead_start):
            return Decision(True, f"must be fresh by {timing.ready_by:%H:%M} Ghana time")
    if timing.check_every is None:
        return Decision(True, f"unrecognised schedule {timing.label!r}")
    elapsed = now - last_started
    if elapsed >= timing.check_every:
        return Decision(True, f"last checked {_ago(elapsed)} ago ({timing.label})")
    return Decision(False, f"last checked {_ago(elapsed)} ago ({timing.label})")
