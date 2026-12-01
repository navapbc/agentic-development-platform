"""The off-hours sleep window that keeps a release from running into the sleep."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from scripts.sleep_window import (
    SleepSchedule,
    next_sleep,
    read_sleep_schedule,
    sleep_window_refusal,
)

NIGHTLY = SleepSchedule("p-off-hours-sleep", "cron(0 20 ? * * *)", "America/New_York", True)


@pytest.mark.parametrize(
    ("now", "due"),
    [
        (datetime(2026, 11, 30, 0, 45, tzinfo=UTC), "2026-11-29 20:00"),
        (datetime(2026, 11, 30, 0, 0, tzinfo=UTC), "2026-11-29 20:00"),
        (datetime(2026, 11, 29, 23, 59, tzinfo=UTC), None),
        (datetime(2026, 11, 30, 1, 1, tzinfo=UTC), None),
    ],
    ids=["15 minutes before", "an hour before", "just over an hour before", "after the sleep"],
)
def test_a_nightly_sleep_is_due_only_within_the_hour_before_it_runs(now, due):
    found = next_sleep(NIGHTLY, now)

    assert (found.strftime("%Y-%m-%d %H:%M") if found else None) == due


def test_a_weekday_wake_style_schedule_skips_the_weekend():
    weekdays = SleepSchedule("s", "cron(0 7 ? * MON-FRI *)", "America/New_York", True)

    assert next_sleep(weekdays, datetime(2026, 11, 29, 11, 30, tzinfo=UTC)) is None
    assert next_sleep(weekdays, datetime(2026, 11, 30, 11, 30, tzinfo=UTC)) is not None


def test_a_disabled_sleep_and_an_unreadable_expression():
    disabled = SleepSchedule("s", NIGHTLY.expression, NIGHTLY.timezone, False)
    unreadable = SleepSchedule("s", "cron(0 20 L * ? *)", "UTC", True)
    now = datetime(2026, 11, 30, 0, 45, tzinfo=UTC)

    assert next_sleep(disabled, now) is None
    assert next_sleep(unreadable, now) is not None


def test_the_refusal_names_the_sleep_and_the_remedies():
    refusal = sleep_window_refusal(NIGHTLY, datetime(2026, 11, 30, 0, 45, tzinfo=UTC))

    assert "runs at 2026-11-29 20:00 EST, within 60 minutes" in refusal
    assert "off_hours_sleep_enabled = false" in refusal and "--allow-sleep-window" in refusal
    assert sleep_window_refusal(None, datetime(2026, 11, 30, 0, 45, tzinfo=UTC)) == ""


def test_the_schedule_is_read_from_the_output_name_or_the_function_name():
    class _NotFound(Exception):
        pass

    class _Scheduler:
        exceptions = type("E", (), {"ResourceNotFoundException": _NotFound})
        names: list[str] = []

        def get_schedule(self, Name):
            self.names.append(Name)
            return {
                "ScheduleExpression": "cron(0 20 ? * * *)",
                "ScheduleExpressionTimezone": "America/New_York",
                "State": "DISABLED",
            }

    client = _Scheduler()
    named = read_sleep_schedule({"sleep_schedule_name": "x-sleep"}, client)
    derived = read_sleep_schedule({"function_name": "p-off-hours"}, client)

    assert client.names == ["x-sleep", "p-off-hours-sleep"]
    assert named is not None and not named.enabled
    assert derived is not None and derived.timezone == "America/New_York"
    assert read_sleep_schedule({}, client) is None
