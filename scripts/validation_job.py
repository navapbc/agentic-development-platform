"""The deployment-validate Job, rendered into both overlays and run from its CronJob template.

The eks-deployer image runs this module with the scripts it copies and the Kubernetes client it
installs, so it imports nothing beyond `scripts.kube_api`.

`run_job` creates a Job from the `deployment-validate` CronJob's template, which runs the
validation with the scope's arguments or another platform module given as its entry point, waits
for it, and returns whether it passed with its container's exit code and its log. It then deletes
the Job with its pod, and the template's `ttlSecondsAfterFinished` deletes a Job it could not.
`inv deployment-validate` runs it in the current kube context, and `inv k8s-reload`,
`inv k8s-deploy`, and the eks-deployer `deploy` command run `report_after_rollout`, which prints
the failures and never fails the deploy.
"""

from __future__ import annotations

import argparse
import copy
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from scripts.kube_api import Kube

CRONJOB = "deployment-validate"
CONTAINER = "deployment-validate"
PLATFORM_NAMESPACE = "agentic-dev-platform"
VALIDATE_ENTRY = "scripts.deployment_validate"
POLL_SECONDS = 5.0
WAIT_SECONDS = 960.0
LOG = "[deployment-validate]"
ALERT_PLATFORM = "--alert-platform"


@dataclass(frozen=True)
class JobResult:
    passed: bool
    exit_code: int | None
    report: str


def _containers(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    return document["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]


def validation_cronjob(documents: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (d for d in documents if d.get("kind") == "CronJob" and d["metadata"]["name"] == CRONJOB),
        None,
    )


def set_validation_image(documents: Iterable[dict[str, Any]], image: str) -> None:
    cronjob = validation_cronjob(documents)
    if cronjob is not None:
        for container in _containers(cronjob):
            container["image"] = image


def set_validation_tenants(documents: Iterable[dict[str, Any]], tenants: Sequence[str]) -> None:
    """Name the tenants `--all-tenants` validates, which the EKS settings do not carry."""
    cronjob = validation_cronjob(documents)
    if cronjob is not None:
        for container in _containers(cronjob):
            container.setdefault("env", []).append({"name": "TENANTS", "value": ",".join(tenants)})


def scope_args(*, platform: bool = False, all_tenants: bool = False, tenant: str = "") -> list[str]:
    """Return the scope argument of exactly one of platform, all tenants, or one tenant."""
    chosen = [flag for flag, on in (("--platform", platform), ("--all-tenants", all_tenants)) if on]
    if tenant:
        chosen.append(f"--tenant={tenant}")
    if len(chosen) != 1:
        raise ValueError("choose exactly one of --platform, --all-tenants, or --tenant")
    return chosen


def job_from_cronjob(
    cronjob: Mapping[str, Any],
    args: Sequence[str],
    name: str,
    *,
    entry: str = VALIDATE_ENTRY,
    image: str = "",
) -> dict[str, Any]:
    """Return a Job of the CronJob's template that runs the module ``entry`` with ``args``.

    The Job is owned by the CronJob, as `kubectl create job --from` makes it, so deleting the
    CronJob deletes it. An ``image`` runs the Job from that image in place of the CronJob's, such
    as a build not yet deployed.
    """
    template = copy.deepcopy(cronjob["spec"]["jobTemplate"])
    for container in template["spec"]["template"]["spec"]["containers"]:
        if container["name"] == CONTAINER:
            container["args"] = ["python", "-m", entry, *args]
            if image:
                container["image"] = image
    metadata = cronjob["metadata"]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": metadata["namespace"],
            "labels": dict(template.get("metadata", {}).get("labels") or {}),
            "annotations": {"cronjob.kubernetes.io/instantiate": "manual"},
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "CronJob",
                    "name": metadata["name"],
                    "uid": metadata["uid"],
                    "controller": False,
                }
            ],
        },
        "spec": template["spec"],
    }


def _outcome(job: Mapping[str, Any]) -> str:
    status = job.get("status") or {}
    if status.get("succeeded"):
        return "passed"
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Failed" and condition.get("status") == "True":
            return condition.get("message") or condition.get("reason") or "failed"
    if status.get("failed"):
        return "failed"
    return ""


def _job_pods(kube: Kube, namespace: str, job: str) -> list[dict[str, Any]]:
    pods = kube.list("pods", namespace, selector=f"job-name={job}")
    return sorted(pods, key=lambda pod: pod["metadata"].get("creationTimestamp", ""))


# A pod in one of these states waits for an image the kubelet will not pull, which a retry within
# the Job's deadline does not change.
PULL_FAILURES = frozenset({"ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"})


def _pull_failure(kube: Kube, namespace: str, job: str) -> str:
    """Return why the Job's container cannot start because of its image, or an empty string."""
    try:
        pods = _job_pods(kube, namespace, job)
    except RuntimeError:
        return ""
    for pod in pods:
        for status in (pod.get("status") or {}).get("containerStatuses") or []:
            waiting = (status.get("state") or {}).get("waiting") or {}
            if waiting.get("reason") in PULL_FAILURES:
                image, message = status.get("image", ""), waiting.get("message", "")
                return f"{waiting['reason']} for {image}: {message}"
    return ""


def _exit_code(kube: Kube, namespace: str, job: str) -> int | None:
    try:
        pods = _job_pods(kube, namespace, job)
    except RuntimeError:
        return None
    for pod in pods:
        for status in (pod.get("status") or {}).get("containerStatuses") or []:
            terminated = (status.get("state") or {}).get("terminated") or {}
            if status.get("name") == CONTAINER and "exitCode" in terminated:
                return terminated["exitCode"]
    return None


def run_job(
    kube: Kube,
    namespace: str,
    args: Sequence[str],
    *,
    entry: str = VALIDATE_ENTRY,
    image: str = "",
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wait_seconds: float = WAIT_SECONDS,
    cronjob: Mapping[str, Any] | None = None,
) -> JobResult:
    """Run the Job, whose exit code is None when its container left no terminated state.

    The Job runs the template of `cronjob` when given, and otherwise of the CronJob the cluster
    holds, which owns the Job either way.
    """
    live = kube.get("cronjob", CRONJOB, namespace)
    if live is None:
        raise RuntimeError(f"the CronJob {namespace}/{CRONJOB} does not exist")
    cronjob = {**live, "spec": cronjob["spec"]} if cronjob else live
    name = f"{entry.rpartition('.')[2].replace('_', '-')}-{int(time.time())}"
    kube.create(job_from_cronjob(cronjob, args, name, entry=entry, image=image), namespace)
    deadline = clock() + wait_seconds
    outcome = ""
    while not outcome:
        job = kube.get("job", name, namespace)
        if job is None:
            raise RuntimeError(f"the Job {namespace}/{name} disappeared before it finished")
        outcome = _outcome(job)
        if outcome:
            break
        pull = _pull_failure(kube, namespace, name)
        if pull:
            _delete_job(kube, namespace, name)
            return JobResult(False, None, f"the Job {name} cannot start its container: {pull}")
        if clock() >= deadline:
            return JobResult(
                False, None, f"the Job {name} did not finish within {int(wait_seconds)} seconds"
            )
        sleep(POLL_SECONDS)
    try:
        pods = _job_pods(kube, namespace, name)
        report = (
            kube.logs(pods[0]["metadata"]["name"], namespace, container=CONTAINER).strip()
            if pods
            else ""
        )
    except RuntimeError:
        report = ""
    passed = outcome == "passed"
    if not passed and not report:
        report = f"the Job {name} printed no report and stopped with {outcome}"
    result = JobResult(passed, 0 if passed else _exit_code(kube, namespace, name), report)
    _delete_job(kube, namespace, name)
    return result


def _delete_job(kube: Kube, namespace: str, name: str) -> None:
    try:
        kube.delete("job", name, namespace)
    except RuntimeError as exc:
        print(f"{LOG} the Job {name} stays until its TTL deletes it, because {exc}", flush=True)


def failure_lines(report: str) -> list[str]:
    """Keep each section heading and each failing check with its cause, fix, and confirmation."""
    kept: list[str] = []
    in_failure = False
    for line in report.splitlines():
        if line.startswith("FAIL "):
            in_failure = True
            kept.append(line)
        elif line.startswith("  ") and in_failure:
            kept.append(line)
        else:
            in_failure = False
            if line.startswith("Deployment validation"):
                kept.append(line)
    return kept


def report_after_rollout(kube: Kube, namespace: str = PLATFORM_NAMESPACE) -> bool:
    """Validate every tenant after a rollout and print the failures, never failing the deploy.

    The failing platform checks also reach the administrator destination.
    """
    print(f"{LOG} validating the platform and every tenant", flush=True)
    try:
        args = [*scope_args(all_tenants=True), ALERT_PLATFORM]
        result = run_job(kube, namespace, args)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"{LOG} the validation did not run, because {exc}", flush=True)
        return False
    if result.passed:
        print(f"{LOG} every check passed", flush=True)
        return True
    for line in failure_lines(result.report) or result.report.splitlines():
        print(f"{LOG} {line}", flush=True)
    print(f"{LOG} the deploy continues. Run inv deployment-validate --all-tenants after the fix.")
    return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--platform", action="store_true")
    scope.add_argument("--all-tenants", action="store_true")
    scope.add_argument("--tenant", default="")
    parser.add_argument("--post", action="store_true")
    parser.add_argument("--context", default="")
    parser.add_argument("--namespace", default=PLATFORM_NAMESPACE)
    args = parser.parse_args(argv)
    kube = Kube.from_kubeconfig(args.context)
    validation = scope_args(
        platform=args.platform, all_tenants=args.all_tenants, tenant=args.tenant
    )
    if args.post:
        validation.append("--post")
    try:
        result = run_job(kube, args.namespace, validation)
    except RuntimeError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1
    print(result.report)
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
