"""Keep a release out of the off-hours sleep window.

The off-hours sleep scales the services, the EKS deployments, and the node groups to zero. A
release that is still deploying when the sleep starts leaves its new workloads pending and its
deployment validation unchecked, so the release refuses to start, or to continue past the apply,
while an enabled sleep is due within WINDOW.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

WINDOW = timedelta(minutes=60)
_DAYS = {"SUN": 1, "MON": 2, "TUE": 3, "WED": 4, "THU": 5, "FRI": 6, "SAT": 7}
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"),
        start=1,
    )
}


@dataclass(frozen=True)
class SleepSchedule:
    name: str
    expression: str
    timezone: str
    enabled: bool


def _values(field: str, low: int, high: int, names: dict[str, int]) -> set[int] | None:
    """The values a cron field admits, or None for a form this check does not read, such as L."""
    if field in ("*", "?"):
        return set(range(low, high + 1))
    admitted: set[int] = set()
    for part in field.upper().split(","):
        for name, number in names.items():
            part = part.replace(name, str(number))
        match = re.fullmatch(r"(\*|\d+)(?:-(\d+))?(?:/(\d+))?", part)
        if match is None:
            return None
        start = low if match[1] == "*" else int(match[1])
        end = int(match[2]) if match[2] else (high if match[1] == "*" or match[3] else start)
        admitted.update(range(start, end + 1, int(match[3] or 1)))
    return admitted


def _fires(expression: str) -> Callable[[datetime], bool] | None:
    match = re.fullmatch(r"cron\((.+)\)", expression.strip())
    fields = match[1].split() if match else []
    if len(fields) != 6:
        return None
    minute, hour, day, month, weekday, year = fields
    parsed = (
        _values(minute, 0, 59, {}),
        _values(hour, 0, 23, {}),
        _values(day, 1, 31, {}),
        _values(month, 1, 12, _MONTHS),
        _values(weekday, 1, 7, _DAYS),
        _values(year, 1970, 2199, {}),
    )
    if any(values is None for values in parsed):
        return None
    minutes, hours, days, months, weekdays, years = (values or set() for values in parsed)

    def fires(moment: datetime) -> bool:
        return (
            moment.minute in minutes
            and moment.hour in hours
            and moment.day in days
            and moment.month in months
            and moment.isoweekday() % 7 + 1 in weekdays
            and moment.year in years
        )

    return fires


def _minutes(start: datetime, window: timedelta) -> Iterator[datetime]:
    moment = start.replace(second=0, microsecond=0)
    while moment <= start + window:
        yield moment
        moment += timedelta(minutes=1)


def next_sleep(
    schedule: SleepSchedule, now: datetime, window: timedelta = WINDOW
) -> datetime | None:
    """The time an enabled sleep runs within ``window`` of ``now``, in its time zone, or None.

    An expression this check cannot read is treated as due, so the release stops rather than
    runs into a sleep it could not rule out.
    """
    if not schedule.enabled:
        return None
    local = now.astimezone(ZoneInfo(schedule.timezone))
    fires = _fires(schedule.expression)
    if fires is None:
        return local
    return next((moment for moment in _minutes(local, window) if fires(moment)), None)


def read_sleep_schedule(off_hours: dict[str, Any] | None, client: Any) -> SleepSchedule | None:
    """The deployed sleep schedule the root's off_hours output names, or None without one."""
    off_hours = off_hours or {}
    name = off_hours.get("sleep_schedule_name") or (
        f"{off_hours['function_name']}-sleep" if off_hours.get("function_name") else ""
    )
    if not name:
        return None
    try:
        described = client.get_schedule(Name=name)
    except client.exceptions.ResourceNotFoundException:
        return None
    return SleepSchedule(
        name=name,
        expression=described["ScheduleExpression"],
        timezone=described.get("ScheduleExpressionTimezone") or "UTC",
        enabled=described.get("State") == "ENABLED",
    )


def sleep_window_refusal(schedule: SleepSchedule | None, now: datetime) -> str:
    """Why a release must not start or continue now, or an empty string."""
    if schedule is None:
        return ""
    due = next_sleep(schedule, now)
    if due is None:
        return ""
    minutes = int(WINDOW.total_seconds() // 60)
    return (
        f"the off-hours sleep {schedule.name} ({schedule.expression}, {schedule.timezone}) "
        f"runs at {due:%Y-%m-%d %H:%M %Z}, within {minutes} minutes, and would stop the workloads "
        "this release deploys before their validation. Release after the sleep and the next "
        "wake, or set off_hours_sleep_enabled = false, apply it with --allow-sleep-window, and "
        "release."
    )
