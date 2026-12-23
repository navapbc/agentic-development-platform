"""Start the run a CronJob missed, as the CronJob controller would have started it.

The controller's schedule timers run on the node's monotonic clock, which stops while a Docker
Desktop VM is paused by host sleep. A timer then fires late, and a run whose
`startingDeadlineSeconds` has passed is skipped. A CronJob is overdue when its most recent
scheduled time is later than its `lastScheduleTime`, it is not suspended, and it has no active
Job. Its catch-up Job carries the controller's name, owner reference, and scheduled-timestamp
annotation, and the CronJob's status records it, so the history limits prune it and a late timer
finds the Job already created.
"""

from __future__ import annotations

import argparse
import copy
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from scripts.kube_api import Kube, KubeError

LOG = "[cronjob-catch-up]"
SCHEDULED_TIMESTAMP = "batch.kubernetes.io/cronjob-scheduled-timestamp"
CONFLICT = 409
LOOKBACK_DAYS = 366
MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
FIELD_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


@dataclass(frozen=True)
class Schedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    any_day: bool
    any_weekday: bool

    def matches_day(self, day: datetime) -> bool:
        if day.month not in self.months:
            return False
        in_days = day.day in self.days
        in_weekdays = day.isoweekday() % 7 in self.weekdays
        if self.any_day or self.any_weekday:
            return in_days and in_weekdays
        return in_days or in_weekdays


def _field(text: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        span, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if span in ("*", "?"):
            start, end = low, high
        elif "-" in span:
            start_text, end_text = span.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = int(span)
            end = high if step_text else start
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"the cron field {text!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_schedule(expression: str) -> Schedule:
    """Parse a five-field cron schedule with numeric fields, as the CronJob controller reads it."""
    fields = MACROS.get(expression.strip(), expression).split()
    if len(fields) != 5:
        raise ValueError(f"the schedule {expression!r} does not have five fields")
    minutes, hours, days, months, weekdays = (
        _field(text, low, high) for text, (low, high) in zip(fields, FIELD_BOUNDS, strict=True)
    )
    return Schedule(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=frozenset(day % 7 for day in weekdays),
        any_day=fields[2] in ("*", "?"),
        any_weekday=fields[4] in ("*", "?"),
    )


def latest_scheduled(schedule: Schedule, now: datetime) -> datetime | None:
    """Return the latest scheduled time at or before ``now``, in ``now``'s time zone."""
    for back in range(LOOKBACK_DAYS):
        day = (now - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        if not schedule.matches_day(day):
            continue
        for hour in sorted(schedule.hours, reverse=True):
            for minute in sorted(schedule.minutes, reverse=True):
                candidate = day.replace(hour=hour, minute=minute)
                if candidate <= now:
                    return candidate
    return None


def _timestamp(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def overdue_time(cronjob: Mapping[str, Any], now: datetime) -> datetime | None:
    """Return the scheduled time the CronJob missed, or None when it is not overdue."""
    spec, status = cronjob.get("spec") or {}, cronjob.get("status") or {}
    if spec.get("suspend") or status.get("active"):
        return None
    zone = ZoneInfo(spec.get("timeZone") or "UTC")
    scheduled = latest_scheduled(parse_schedule(spec["schedule"]), now.astimezone(zone))
    if scheduled is None:
        return None
    last = status.get("lastScheduleTime") or cronjob["metadata"].get("creationTimestamp")
    if last and _timestamp(last) >= scheduled:
        return None
    return scheduled


def catch_up_job(cronjob: Mapping[str, Any], scheduled: datetime) -> dict[str, Any]:
    """Return the Job the CronJob controller creates for ``scheduled``."""
    template = copy.deepcopy(cronjob["spec"]["jobTemplate"])
    metadata = cronjob["metadata"]
    template_metadata = template.get("metadata") or {}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": f"{metadata['name']}-{int(scheduled.timestamp()) // 60}",
            "namespace": metadata["namespace"],
            "labels": dict(template_metadata.get("labels") or {}),
            "annotations": {
                **(template_metadata.get("annotations") or {}),
                SCHEDULED_TIMESTAMP: _rfc3339(scheduled),
            },
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "CronJob",
                    "name": metadata["name"],
                    "uid": metadata["uid"],
                    "controller": True,
                    "blockOwnerDeletion": True,
                }
            ],
        },
        "spec": template["spec"],
    }


def catch_up(kube: Kube, namespace: str = "", *, now: datetime, dry_run: bool = False) -> list[str]:
    """Start each overdue CronJob's missed run and return the Jobs started, or due in a dry run."""
    started: list[str] = []
    for cronjob in kube.list("cronjob", namespace):
        scheduled = overdue_time(cronjob, now)
        if scheduled is None:
            continue
        job = catch_up_job(cronjob, scheduled)
        target = f"{job['metadata']['namespace']}/{job['metadata']['name']}"
        if dry_run:
            print(f"{LOG} {target} is due for {_rfc3339(scheduled)}", flush=True)
            started.append(target)
            continue
        try:
            created = kube.create(job)
        except KubeError as exc:
            if exc.status == CONFLICT:
                print(f"{LOG} {target} already exists", flush=True)
                continue
            raise
        reference = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "name": created["metadata"]["name"],
            "namespace": created["metadata"]["namespace"],
            "uid": created["metadata"]["uid"],
            "resourceVersion": created["metadata"].get("resourceVersion", ""),
        }
        status = {"status": {"lastScheduleTime": _rfc3339(scheduled), "active": [reference]}}
        name, owner_namespace = cronjob["metadata"]["name"], job["metadata"]["namespace"]
        kube.patch("cronjob", name, owner_namespace, status, sub="status")
        print(f"{LOG} started {target} for {_rfc3339(scheduled)}", flush=True)
        started.append(target)
    if not started:
        print(f"{LOG} no CronJob is overdue", flush=True)
    return started


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", default="")
    parser.add_argument("--namespace", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    kube = Kube.from_kubeconfig(args.context)
    try:
        catch_up(kube, args.namespace, now=datetime.now(UTC), dry_run=args.dry_run)
    except (KubeError, ValueError) as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
