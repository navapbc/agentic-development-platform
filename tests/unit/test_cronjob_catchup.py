from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from scripts import cronjob_catchup
from scripts.kube_api import KubeError

NOW = datetime(2026, 12, 16, 16, 20, tzinfo=UTC)


def _cronjob(
    schedule: str = "0 14 * * *", *, last: str = "2026-12-15T14:00:00Z", **spec: Any
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": "deployment-validate",
            "namespace": "agentic-dev-platform",
            "uid": "u-1",
            "creationTimestamp": "2026-12-01T00:00:00Z",
        },
        "spec": {
            "schedule": schedule,
            "timeZone": "Etc/UTC",
            "jobTemplate": {
                "metadata": {"labels": {"app.kubernetes.io/name": "deployment-validate"}},
                "spec": {"backoffLimit": 0, "template": {"spec": {"containers": []}}},
            },
            **spec,
        },
        "status": {"lastScheduleTime": last} if last else {},
    }


class _Kube:
    def __init__(self, cronjobs: list[dict[str, Any]], *, conflict: bool = False) -> None:
        self._cronjobs = cronjobs
        self._conflict = conflict
        self.created: list[dict[str, Any]] = []
        self.patches: list[tuple[str, str, dict[str, Any], str]] = []

    def list(self, kind: str, namespace: str = "") -> list[dict[str, Any]]:
        return self._cronjobs

    def create(self, document: dict[str, Any]) -> dict[str, Any]:
        if self._conflict:
            raise KubeError("exists", cronjob_catchup.CONFLICT)
        self.created.append(document)
        return {"metadata": {**document["metadata"], "uid": "job-uid", "resourceVersion": "7"}}

    def patch(
        self, kind: str, name: str, namespace: str, patch: dict[str, Any], *, sub: str = ""
    ) -> None:
        self.patches.append((name, namespace, patch, sub))


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ("0 14 * * *", datetime(2026, 12, 16, 14, 0, tzinfo=UTC)),
        ("*/15 * * * *", datetime(2026, 12, 16, 16, 15, tzinfo=UTC)),
        ("30 9 * * 1-5", datetime(2026, 12, 16, 9, 30, tzinfo=UTC)),
        ("0 0 1 * *", datetime(2026, 12, 1, 0, 0, tzinfo=UTC)),
        ("0 0 13 * 5", datetime(2026, 12, 13, 0, 0, tzinfo=UTC)),
        ("@weekly", datetime(2026, 12, 13, 0, 0, tzinfo=UTC)),
    ],
)
def test_latest_scheduled_follows_cron_rules(schedule: str, expected: datetime) -> None:
    parsed = cronjob_catchup.parse_schedule(schedule)
    assert cronjob_catchup.latest_scheduled(parsed, NOW) == expected


def test_latest_scheduled_uses_the_cronjob_time_zone() -> None:
    cronjob = _cronjob("0 8 * * *", last="2026-12-15T14:00:00Z", timeZone="America/Chicago")
    assert cronjob_catchup.overdue_time(cronjob, NOW) == datetime(2026, 12, 16, 14, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("cronjob", "overdue"),
    [
        (_cronjob(), True),
        (_cronjob(last="2026-12-16T14:00:00Z"), False),
        (_cronjob(suspend=True), False),
        (_cronjob(last=""), True),
    ],
)
def test_overdue_time_compares_the_last_scheduled_run(
    cronjob: dict[str, Any], overdue: bool
) -> None:
    assert (cronjob_catchup.overdue_time(cronjob, NOW) is not None) is overdue


def test_overdue_time_skips_a_cronjob_with_an_active_job() -> None:
    cronjob = _cronjob()
    cronjob["status"]["active"] = [{"name": "deployment-validate-1"}]
    assert cronjob_catchup.overdue_time(cronjob, NOW) is None


def test_catch_up_starts_the_run_the_controller_would_start() -> None:
    kube = _Kube([_cronjob(), _cronjob(last="2026-12-16T14:00:00Z")])

    started = cronjob_catchup.catch_up(kube, now=NOW)  # type: ignore[arg-type]

    name = f"deployment-validate-{int(datetime(2026, 12, 16, 14, tzinfo=UTC).timestamp()) // 60}"
    assert started == [f"agentic-dev-platform/{name}"]
    job = kube.created[0]
    assert job["metadata"]["name"] == name
    assert job["metadata"]["ownerReferences"][0]["controller"] is True
    assert job["metadata"]["annotations"][cronjob_catchup.SCHEDULED_TIMESTAMP] == (
        "2026-12-16T14:00:00Z"
    )
    cronjob_name, namespace, patch, sub = kube.patches[0]
    assert (cronjob_name, namespace, sub) == (
        "deployment-validate",
        "agentic-dev-platform",
        "status",
    )
    assert patch["status"]["lastScheduleTime"] == "2026-12-16T14:00:00Z"
    assert patch["status"]["active"][0]["uid"] == "job-uid"


def test_catch_up_dry_run_starts_nothing() -> None:
    kube = _Kube([_cronjob()])
    assert cronjob_catchup.catch_up(kube, now=NOW, dry_run=True)  # type: ignore[arg-type]
    assert kube.created == []
    assert kube.patches == []


def test_catch_up_leaves_a_run_the_controller_already_started() -> None:
    kube = _Kube([_cronjob()], conflict=True)
    assert cronjob_catchup.catch_up(kube, now=NOW) == []  # type: ignore[arg-type]
    assert kube.patches == []


def test_parse_schedule_rejects_an_out_of_range_field() -> None:
    with pytest.raises(ValueError, match="outside"):
        cronjob_catchup.parse_schedule("0 24 * * *")
