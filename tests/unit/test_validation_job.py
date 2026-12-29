from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from scripts import validation_job
from scripts.kube_api import Kube, KubeError

CRONJOB = {
    "metadata": {"name": "deployment-validate", "namespace": "agentic-dev-platform", "uid": "u-1"},
    "spec": {
        "jobTemplate": {
            "metadata": {"labels": {"app.kubernetes.io/name": "deployment-validate"}},
            "spec": {
                "backoffLimit": 0,
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "deployment-validate",
                                "args": ["python", "-m", "scripts.deployment_validate", "--x"],
                            }
                        ]
                    }
                },
            },
        }
    },
}

REPORT = "\n".join(
    [
        "Deployment validation of the platform",
        "Result: 0 failed, 2 passed, 0 skipped",
        "PASS Database schema",
        "",
        "Deployment validation of tenant adp",
        "Result: 1 failed, 1 passed, 0 skipped",
        "FAIL Slack auth",
        "  Cause: Slack refused auth.test with invalid_auth",
        "  Fix: Set the bot token.",
        "PASS Tenant bundle",
        "  Detail: bundle 1 is active",
    ]
)


class _Kube:
    """Answers the API calls of a Job run from a fixed sequence of Job states."""

    def __init__(
        self,
        job_states: list[dict[str, Any]],
        *,
        logs: str = REPORT,
        exit_code: int = 1,
        refuse_delete: bool = False,
    ) -> None:
        self.created: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str]] = []
        self._states = job_states
        self._logs = logs
        self._exit_code = exit_code
        self._refuse_delete = refuse_delete

    def delete(self, kind, name, namespace="", *, wait=0.0):
        if self._refuse_delete:
            raise KubeError(f"jobs {name} is forbidden", 403)
        self.deleted.append((kind, name))
        return True

    def get(self, kind, name, namespace=""):
        if kind == "cronjob":
            return CRONJOB
        return self._states.pop(0)

    def create(self, document, namespace=""):
        self.created.append(document)
        return document

    def list(self, kind, namespace="", *, selector=""):
        return [_finished_pod(self._exit_code)]

    def logs(self, pod, namespace, *, container="", tail=None):
        assert container == validation_job.CONTAINER
        return self._logs


def _finished_pod(exit_code: int) -> dict[str, Any]:
    return {
        "metadata": {
            "name": "deployment-validate-1-abcde",
            "creationTimestamp": "2026-12-13T00:00:00Z",
        },
        "status": {
            "containerStatuses": [
                {"name": "deployment-validate", "state": {"terminated": {"exitCode": exit_code}}}
            ]
        },
    }


def test_the_job_runs_the_cronjob_template_with_the_scope() -> None:
    job = validation_job.job_from_cronjob(CRONJOB, ["--tenant=adp", "--post"], "dv-1")

    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["args"] == [
        "python",
        "-m",
        "scripts.deployment_validate",
        "--tenant=adp",
        "--post",
    ]
    assert job["metadata"]["ownerReferences"][0]["uid"] == "u-1"


def test_a_job_with_another_entry_point_runs_that_module_from_the_template() -> None:
    job = validation_job.job_from_cronjob(
        CRONJOB, ["build-7"], "pe-1", entry="scripts.pinned_executions"
    )

    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["args"] == ["python", "-m", "scripts.pinned_executions", "build-7"]
    assert job["metadata"]["labels"] == {"app.kubernetes.io/name": "deployment-validate"}
    assert job["spec"]["backoffLimit"] == 0


def test_a_failed_job_returns_the_exit_code_of_its_container() -> None:
    kube = _Kube([{"status": {"failed": 1}}], logs="pinned", exit_code=3)

    result = validation_job.run_job(
        cast(Kube, kube), "ns", ["build-7"], entry="scripts.pinned_executions"
    )

    assert (result.passed, result.exit_code, result.report) == (False, 3, "pinned")
    assert kube.created[0]["metadata"]["name"].startswith("pinned-executions-")


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"platform": True}, ["--platform"]),
        ({"all_tenants": True}, ["--all-tenants"]),
        ({"tenant": "adp"}, ["--tenant=adp"]),
    ],
)
def test_exactly_one_scope_is_accepted(kwargs, expected) -> None:
    assert validation_job.scope_args(**kwargs) == expected


@pytest.mark.parametrize("kwargs", [{}, {"platform": True, "tenant": "adp"}])
def test_no_scope_or_two_scopes_are_refused(kwargs) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        validation_job.scope_args(**kwargs)


def test_a_failed_job_returns_its_report_after_waiting() -> None:
    kube = _Kube([{"status": {}}, {"status": {"failed": 1}}])
    sleeps: list[float] = []

    result = validation_job.run_job(cast(Kube, kube), "ns", ["--all-tenants"], sleep=sleeps.append)

    assert not result.passed and result.report == REPORT
    assert kube.created[0]["metadata"]["name"].startswith("deployment-validate-")
    assert kube.created[0]["spec"]["template"]["spec"]["containers"][0]["args"][-1] == (
        "--all-tenants"
    )
    assert sleeps == [validation_job.POLL_SECONDS]


@pytest.mark.parametrize("state", [{"succeeded": 1}, {"failed": 1}])
def test_a_finished_job_is_deleted_once_its_report_is_read(state) -> None:
    kube = _Kube([{"status": state}])

    result = validation_job.run_job(cast(Kube, kube), "ns", ["--platform"], sleep=lambda _: None)

    assert result.report == REPORT
    assert kube.deleted == [("job", kube.created[0]["metadata"]["name"])]


def test_a_refused_delete_leaves_the_job_to_its_ttl_and_keeps_the_result(capsys) -> None:
    kube = _Kube([{"status": {"succeeded": 1}}], refuse_delete=True)

    result = validation_job.run_job(cast(Kube, kube), "ns", ["--platform"], sleep=lambda _: None)

    assert result.passed
    assert "stays until its TTL deletes it" in capsys.readouterr().out


def test_the_poll_outlasts_the_job_deadline() -> None:
    manifest = Path(__file__).resolve().parents[2] / "deploy/kubernetes/deployment-validate.yaml"
    cronjob = next(
        document
        for document in yaml.safe_load_all(manifest.read_text(encoding="utf-8"))
        if document["kind"] == "CronJob"
    )

    job_deadline = cronjob["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"]

    assert job_deadline < validation_job.WAIT_SECONDS


def test_a_job_that_never_finishes_fails_at_the_deadline() -> None:
    kube = _Kube([{"status": {}}] * 3)
    ticks = iter([0.0, 5.0, 11.0])

    result = validation_job.run_job(
        cast(Kube, kube),
        "ns",
        ["--platform"],
        sleep=lambda _: None,
        clock=lambda: next(ticks),
        wait_seconds=10,
    )

    assert not result.passed and result.exit_code is None
    assert "did not finish within 10 seconds" in result.report


def test_a_rollout_prints_only_the_failures_and_does_not_fail(capsys) -> None:
    kube = _Kube([{"status": {"failed": 1}}])

    ok = validation_job.report_after_rollout(cast(Kube, kube))

    out = capsys.readouterr().out
    assert not ok
    assert "FAIL Slack auth" in out and "invalid_auth" in out
    assert "PASS" not in out and "bundle 1 is active" not in out


def test_a_rollout_whose_validation_cannot_start_continues(capsys) -> None:
    class _Refusing:
        def get(self, kind, name, namespace=""):
            raise KubeError('cronjobs "deployment-validate" not found', 404)

    assert validation_job.report_after_rollout(cast(Kube, _Refusing())) is False
    assert "the validation did not run" in capsys.readouterr().out


def test_a_job_of_a_given_template_runs_that_template_owned_by_the_live_cronjob() -> None:
    kube = _Kube([{"status": {"succeeded": 1}}], logs="", exit_code=0)
    rendered = copy.deepcopy(CRONJOB)
    del rendered["metadata"]["uid"]
    rendered["spec"]["jobTemplate"]["spec"]["template"]["spec"]["serviceAccountName"] = "rendered"

    validation_job.run_job(
        cast(Kube, kube), "ns", ["build-7"], cronjob=rendered, sleep=lambda _: None
    )

    job = kube.created[0]
    assert job["spec"]["template"]["spec"]["serviceAccountName"] == "rendered"
    assert job["metadata"]["ownerReferences"][0]["uid"] == "u-1"


def test_a_job_whose_image_cannot_be_pulled_fails_without_waiting_for_the_deadline() -> None:
    kube = _Kube([{"status": {}}])
    waiting = {"reason": "ImagePullBackOff", "message": "403 Forbidden"}
    kube.list = lambda kind, namespace="", *, selector="": [
        {
            "metadata": {"name": "pod-1"},
            "status": {
                "containerStatuses": [
                    {
                        "name": "deployment-validate",
                        "image": "registry/platform@sha256:a",
                        "state": {"waiting": waiting},
                    }
                ]
            },
        }
    ]

    result = validation_job.run_job(cast(Kube, kube), "ns", ["--platform"], sleep=lambda _: None)

    assert (result.passed, result.exit_code) == (False, None)
    assert "ImagePullBackOff for registry/platform@sha256:a: 403 Forbidden" in result.report
    assert kube.deleted
