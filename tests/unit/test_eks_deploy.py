"""inv eks-deploy runs the eks-deployer task, and the task deploys from inside the VPC."""

from __future__ import annotations

import copy
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts import eks_deploy, eks_deploy_task, eks_token
from scripts.kube_api import ALIASES
from scripts.tenant_registry import RegistryStore
from scripts.validation_job import JobResult


def _kind(name: str) -> str:
    return ALIASES.get(name.lower(), name.lower())


def _merge(target: dict, patch: dict) -> None:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            _merge(target.setdefault(key, {}), value)
        else:
            target[key] = copy.deepcopy(value)


def _parse_path(path: str) -> tuple[str, str, str]:
    """Return the kind, namespace, and name an API path addresses."""
    parts = path.strip("/").split("/")
    rest = parts[2:] if parts[0] == "api" else parts[3:]
    namespace = ""
    if rest[0] == "namespaces" and len(rest) > 2:
        namespace, rest = rest[1], rest[2:]
    return _kind(rest[0]), namespace, rest[1] if len(rest) > 1 else ""


class _FakeKube:
    """Objects keyed by kind, namespace, and name, served to the API calls the task makes.

    Each call is recorded in `calls`, and `events` answers the Warning event list.
    """

    def __init__(self, *objects: dict) -> None:
        self.objects: dict[tuple[str, str, str], dict] = {}
        self.calls: list[tuple[Any, ...]] = []
        self.events: list[dict] = []
        for document in objects:
            self.add(document)

    def add(self, document: dict) -> None:
        metadata = document["metadata"]
        key = (_kind(document["kind"]), metadata.get("namespace", ""), metadata["name"])
        self.objects[key] = document

    def get(self, kind: str, name: str, namespace: str = "") -> dict | None:
        self.calls.append(("get", _kind(kind), namespace, name))
        return self.objects.get((_kind(kind), namespace, name))

    def list(self, kind: str, namespace: str = "", *, selector: str = "") -> list[dict]:
        self.calls.append(("list", _kind(kind), namespace, selector))
        pairs = [pair.partition("=") for pair in selector.split(",") if pair]
        return [
            document
            for (each, scope, _), document in self.objects.items()
            if each == _kind(kind)
            and (not namespace or scope == namespace)
            and all(
                key in (labels := document["metadata"].get("labels") or {})
                and (not equals or labels[key] == value)
                for key, equals, value in pairs
            )
        ]

    def delete(self, kind: str, name: str, namespace: str = "", *, wait: float = 0.0) -> bool:
        self.calls.append(("delete", _kind(kind), namespace, name, wait))
        return self.objects.pop((_kind(kind), namespace, name), None) is not None

    def patch(self, kind: str, name: str, namespace: str, patch: dict, *, sub: str = "") -> None:
        self.calls.append(("patch", _kind(kind), namespace, name, patch))
        _merge(self.objects[(_kind(kind), namespace, name)], patch)

    def scale(self, kind: str, name: str, namespace: str, replicas: int) -> None:
        self.calls.append(("scale", _kind(kind), namespace, name, replicas))
        self.objects[(_kind(kind), namespace, name)]["spec"]["replicas"] = replicas

    def restart(self, name: str, namespace: str) -> None:
        self.calls.append(("restart", f"{namespace}/{name}"))

    def wait_rollout(self, name: str, namespace: str, timeout: float) -> str:
        self.calls.append(("wait_rollout", f"{namespace}/{name}", timeout))
        return ""

    def logs(self, pod: str, namespace: str, *, container: str = "", tail: int | None = None):
        self.calls.append(("logs", pod, container, tail))
        return ""

    def request(self, method: str, path: str, *, query=None, body: Any = None, raw=False, **_):
        self.calls.append(("request", method, path, dict(query or {}), body))
        kind, namespace, name = _parse_path(path)
        if method == "DELETE":
            self.objects.pop((kind, namespace, name), None)
            return None
        if kind == "event":
            return {"items": self.events}
        if raw:
            return ""
        if method in ("POST", "PUT"):
            document = copy.deepcopy(body)
            document["metadata"]["resourceVersion"] = str(len(self.calls))
            self.objects[(kind, namespace, document["metadata"]["name"])] = document
            return copy.deepcopy(document)
        if method == "PATCH":
            _merge(self.objects[(kind, namespace, name)], body)
            return None
        if not name:
            items = [
                d for (k, scope, _), d in self.objects.items() if (k, scope) == (kind, namespace)
            ]
            return {"items": items}
        return copy.deepcopy(self.objects.get((kind, namespace, name)))

    def made(self, verb: str) -> list[tuple[Any, ...]]:
        return [call[1:] for call in self.calls if call[0] == verb]


@pytest.fixture(autouse=True)
def kube(monkeypatch) -> _FakeKube:
    fake = _FakeKube()
    monkeypatch.setattr(eks_deploy_task, "kube", lambda: fake)
    return fake


REGISTRY_BUCKET = "agentic-tenant-config"


class _RegistryS3:
    """The tenant records of a registry bucket, read as the deployer reads them."""

    def __init__(self, *records: dict) -> None:
        self.bodies = {
            f"platform/tenants/{record['name']}.json": json.dumps(record).encode()
            for record in records
        }

    def get_paginator(self, operation: str):
        assert operation == "list_objects_v2"
        return SimpleNamespace(paginate=self._pages)

    def _pages(self, *, Bucket, Prefix):  # noqa: N803 - the boto3 parameter names
        return [
            {"Contents": [{"Key": key} for key in sorted(self.bodies) if key.startswith(Prefix)]}
        ]

    def get_object(self, *, Bucket, Key):  # noqa: N803 - the boto3 parameter names
        if Key not in self.bodies:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": Key}}, "GetObject")
        return {"Body": io.BytesIO(self.bodies[Key]), "ETag": '"1"', "VersionId": "v1"}


def _record(name: str, state: str = "active", **deploy: Any) -> dict:
    return {
        "name": name,
        "description": f"{name} tenant",
        "desired_state": state,
        "observed_state": state,
        "mcp_gateway_host": f"mcp-{name}.mcp.example.internal",
        "settings": {"TICKET_BACKEND": "rebar"},
        "resources": {"deploy": deploy or {"workspace_volume_handle": f"fs-1::fsap-{name}"}},
    }


def _registry(monkeypatch, *records: dict) -> None:
    monkeypatch.setattr(
        eks_deploy_task,
        "registry_store",
        lambda inputs: RegistryStore(_RegistryS3(*records), REGISTRY_BUCKET),
    )


@pytest.fixture(autouse=True)
def _empty_registry(monkeypatch) -> None:
    _registry(monkeypatch)


def _release_jobs(monkeypatch, results: dict[tuple[str, str], tuple[int, str]]):
    """Answer each release Job by its entry and whether it runs the new image."""
    jobs: list[tuple[str, list[str], str]] = []

    def release_job(args, *, entry, image="", cronjob=None):
        assert (cronjob == RENDERED_VALIDATION) == bool(image), "the new image runs as rendered"
        jobs.append((entry, list(args), image))
        default = (0, "[release-floor] floor none" if entry == eks_deploy_task.FLOOR_ENTRY else "")
        code, report = results.get((entry, "new" if image else "old"), default)
        return JobResult(code == 0, code, report)

    monkeypatch.setattr(eks_deploy_task, "release_job", release_job)
    monkeypatch.setattr(eks_deploy_task, "prepare_release_checks", lambda docs: RENDERED_VALIDATION)
    monkeypatch.setattr(eks_deploy_task, "release_documents", lambda inputs: [])
    return jobs


RENDERED_VALIDATION = {"kind": "CronJob", "metadata": {"name": "deployment-validate"}}
PREPARE_RELEASE_CHECKS = eks_deploy_task.prepare_release_checks


@pytest.fixture(autouse=True)
def _release_passes(monkeypatch):
    """Every parked run replays and the floors agree, unless a test says otherwise."""
    _release_jobs(monkeypatch, {})
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(eks_deploy_task, "recorded_release_floor", lambda: None)
    monkeypatch.setattr(
        eks_deploy_task, "record_release", lambda build, floor: recorded.append((build, floor))
    )
    return recorded


def _pod(namespace: str, name: str, labels: dict, host: bool = False, phase: str = "Running"):
    return {
        "metadata": {"namespace": namespace, "name": name, "labels": labels},
        "spec": {"hostNetwork": host},
        "status": {"phase": phase},
    }


def _policy(namespace: str, selector: dict) -> dict:
    return {"metadata": {"namespace": namespace}, "spec": {"podSelector": selector}}


def test_unselected_pods_skip_host_network_and_finished_pods() -> None:
    pods = [
        _pod("kube-system", "coredns", {"k8s-app": "kube-dns"}),
        _pod("kube-system", "aws-node", {"k8s-app": "aws-node"}, host=True),
        _pod("kube-system", "efs", {"app": "efs-csi-controller"}),
        _pod("agent-sandbox", "gate", {"app": "gate-engine"}),
        _pod("agent-sandbox", "done", {"app": "x"}, phase="Succeeded"),
        _pod("default", "stray", {"app": "x"}),
    ]
    policies = [
        _policy("kube-system", {"matchLabels": {"k8s-app": "kube-dns"}}),
        _policy(
            "agent-sandbox",
            {"matchExpressions": [{"key": "app", "operator": "In", "values": ["gate-engine"]}]},
        ),
    ]

    assert eks_deploy_task.unselected_pods(pods, policies) == [
        "kube-system/efs",
        "default/stray",
    ]


def test_an_empty_selector_selects_every_pod_in_its_namespace() -> None:
    pods = [_pod("aws-secrets-manager", "provider", {"app": "provider"})]

    assert eks_deploy_task.unselected_pods(pods, [_policy("aws-secrets-manager", {})]) == []


@pytest.mark.parametrize(
    ("operator", "values", "labels", "matches"),
    [
        ("NotIn", ["a"], {"k": "b"}, True),
        ("NotIn", ["a"], {"k": "a"}, False),
        ("Exists", [], {"k": "a"}, True),
        ("DoesNotExist", [], {"k": "a"}, False),
    ],
)
def test_selector_expressions(operator, values, labels, matches) -> None:
    selector = {"matchExpressions": [{"key": "k", "operator": operator, "values": values}]}

    assert eks_deploy_task._matches(selector, labels) is matches


def test_the_kubeconfig_mints_a_token_from_the_task_role(tmp_path) -> None:
    cluster = {
        "name": "agentic-platform-eks",
        "endpoint": "https://example.gr7.us-east-1.eks.amazonaws.com",
        "certificate_authority": "Q0E=",
        "region": "us-east-1",
    }
    eks_deploy_task.write_kubeconfig(cluster, tmp_path / "kubeconfig")

    config = json.loads((tmp_path / "kubeconfig").read_text())
    user = config["users"][0]["user"]["exec"]
    assert config["clusters"][0]["cluster"]["server"] == cluster["endpoint"]
    assert user["command"] == sys.executable
    assert user["args"] == [str(eks_deploy_task.TOKEN_MINTER), "--cluster", "agentic-platform-eks"]
    assert {"name": "AWS_REGION", "value": "us-east-1"} in user["env"]
    assert "token" not in config["users"][0]["user"]


def test_the_api_token_is_minted_again_only_once_it_nears_its_expiry(monkeypatch) -> None:
    minted: list[datetime] = []
    monkeypatch.setattr(eks_token, "credentials", lambda: eks_token.Credentials("a", "s"))
    monkeypatch.setattr(
        eks_token,
        "token",
        lambda cluster, region, creds, now: minted.append(now) or f"{cluster}-{len(minted)}",
    )
    clock = [datetime(2026, 12, 1, tzinfo=UTC)]
    token = eks_deploy_task.CachedToken(
        {"name": "platform-eks", "region": "us-east-1"}, now=lambda: clock[0]
    )

    assert token() == "platform-eks-1"
    clock[0] += eks_token.TOKEN_LIFETIME - timedelta(minutes=1)
    assert token() == "platform-eks-1"
    clock[0] += timedelta(seconds=1)
    assert token() == "platform-eks-2"
    assert minted == [datetime(2026, 12, 1, tzinfo=UTC), clock[0]]


def test_restart_rolls_each_named_deployment(kube) -> None:
    eks_deploy_task.restart(["tenant-workers", "inbound-webhook"], {"tenants": [{"name": "adp"}]})

    assert kube.made("restart") == [
        ("tenant-adp/activity-worker",),
        ("agentic-dev-platform/inbound-webhook",),
    ]
    assert [target for target, _ in kube.made("wait_rollout")] == [
        "tenant-adp/activity-worker",
        "agentic-dev-platform/inbound-webhook",
    ]
    assert [call[0] for call in kube.calls if call[0] != "get"] == [
        "restart",
        "restart",
        "wait_rollout",
        "wait_rollout",
    ]


def _graced(namespace: str, name: str, seconds: int) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"template": {"spec": {"terminationGracePeriodSeconds": seconds}}},
    }


def test_a_rollout_waits_through_the_termination_grace_of_the_pods_it_replaces(kube) -> None:
    kube.add(_graced("tenant-adp", "activity-worker", 2460))

    eks_deploy_task.restart(["tenant-workers", "inbound-webhook"], {"tenants": [{"name": "adp"}]})

    assert dict(kube.made("wait_rollout")) == {
        "tenant-adp/activity-worker": 3060,
        "agentic-dev-platform/inbound-webhook": 630,
    }


def _review_claim(access_modes: list[str]) -> dict:
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "workspaces", "namespace": "tenant-adp-review"},
        "spec": {"accessModes": access_modes, "volumeName": "tenant-adp-review-workspace"},
    }


def _live_claim(kube: _FakeKube, access_modes: list[str]) -> None:
    kube.add(_review_claim(access_modes))
    kube.add(
        {
            "kind": "Deployment",
            "metadata": {"name": "review-worker", "namespace": "tenant-adp-review"},
            "spec": {"replicas": 1},
        }
    )


def test_a_claim_whose_access_modes_changed_is_deleted_with_its_volume(kube) -> None:
    _live_claim(kube, ["ReadOnlyMany"])

    eks_deploy_task.replace_changed_claims([_review_claim(["ReadWriteMany"])])

    assert [call for call in kube.calls if call[0] in ("scale", "delete")] == [
        ("scale", "deployment", "tenant-adp-review", "review-worker", 0),
        ("delete", "persistentvolumeclaim", "tenant-adp-review", "workspaces", 300),
        ("delete", "persistentvolume", "", "tenant-adp-review-workspace", 300),
    ]


def test_a_claim_waits_for_its_pods_to_finish_their_activities_before_it_is_deleted(
    kube,
) -> None:
    _live_claim(kube, ["ReadOnlyMany"])

    eks_deploy_task.replace_changed_claims(
        [_review_claim(["ReadWriteMany"]), _graced("tenant-adp-review", "review-worker", 2460)]
    )

    assert [call[-1] for call in kube.made("delete")] == [2760, 2760]


def test_a_claim_with_unchanged_access_modes_is_kept(kube) -> None:
    _live_claim(kube, ["ReadWriteMany"])

    eks_deploy_task.replace_changed_claims([_review_claim(["ReadWriteMany"])])

    assert kube.calls == [("get", "persistentvolumeclaim", "tenant-adp-review", "workspaces")]


def _unready_pod(name: str, ready: bool, restarts: int) -> dict:
    return {
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": "tenant-beta",
            "labels": {"app.kubernetes.io/name": "activity-worker"},
        },
        "spec": {"containers": [{"name": "activity-worker"}], "nodeName": "node-a"},
        "status": {
            "phase": "Running",
            "containerStatuses": [
                {"name": "activity-worker", "ready": ready, "restartCount": restarts}
            ],
        },
    }


def test_diagnose_prints_the_logs_of_each_pod_that_is_not_ready(kube, capsys) -> None:
    kube.add(_unready_pod("worker-old", True, 0))
    kube.add(_unready_pod("worker-new", False, 6))
    kube.events = [
        {
            "lastTimestamp": f"2026-12-01T10:0{minute}:00Z",
            "involvedObject": {"kind": "Pod", "name": "worker-new"},
            "reason": reason,
            "message": "probe failed",
        }
        for minute, reason in ((5, "BackOff"), (1, "Unhealthy"))
    ]

    eks_deploy_task.diagnose("activity-worker", "tenant-beta")

    assert kube.made("logs") == [("worker-new", "activity-worker", 60)]
    previous = [call for call in kube.made("request") if call[1].endswith("/log")]
    assert previous == [
        (
            "GET",
            "/api/v1/namespaces/tenant-beta/pods/worker-new/log",
            {"container": "activity-worker", "tailLines": "60", "previous": "true"},
            None,
        )
    ]
    out = capsys.readouterr().out
    assert "worker-new   Running   0/1     6          node-a" in out
    assert out.index("Unhealthy") < out.index("BackOff")


def test_restarting_the_gateway_rolls_every_tenant_gateway(kube) -> None:
    eks_deploy_task.restart(["mcp-gateway"], {"tenants": [{"name": "adp"}, {"name": "beta"}]})

    assert kube.made("restart") == [("tenant-adp/mcp-gateway",), ("tenant-beta/mcp-gateway",)]
    assert not [c for c in kube.calls if "agentic-dev-platform" in str(c)]


def test_restarting_the_review_workers_rolls_each_tenants_review_worker(kube) -> None:
    eks_deploy_task.restart(
        ["tenant-review-workers"], {"tenants": [{"name": "adp"}, {"name": "beta"}]}
    )

    assert kube.made("restart") == [
        ("tenant-adp-review/review-worker",),
        ("tenant-beta-review/review-worker",),
    ]
    assert not [c for c in kube.calls if "agentic-dev-platform" in str(c)]


def test_the_platform_gateway_is_retired(kube) -> None:
    eks_deploy_task.delete_retired()

    deleted = kube.made("delete")
    for kind in ("deployment", "service", "ingress", "secretproviderclass", "serviceaccount"):
        assert (kind, "agentic-dev-platform", "mcp-gateway", 0) in deleted


def _gateway_ingress(tenant: str) -> dict:
    return {
        "kind": "Ingress",
        "metadata": {"name": "mcp-gateway", "namespace": f"tenant-{tenant}"},
        "spec": {"rules": [{"host": f"mcp-{tenant}.mcp.example.internal"}]},
    }


def _deploy_without_a_cluster(
    monkeypatch, balancers: dict[str, str], validate=lambda: None
) -> list[list[str]]:
    rendered: list[dict] = []
    rolled: list[list[str]] = []

    def render(_overlay, inputs, _root, **_):
        rendered.append(inputs)
        return [_gateway_ingress(entry["name"]) for entry in inputs["tenants"]], []

    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: "")
    monkeypatch.setattr(eks_deploy_task, "install_controller", lambda inputs, documents: None)
    monkeypatch.setattr(eks_deploy_task, "install_agent_sandbox", lambda inputs, documents: None)
    monkeypatch.setattr(eks_deploy_task, "overlay_documents", list)
    monkeypatch.setattr(eks_deploy_task, "render", render)
    monkeypatch.setattr(eks_deploy_task, "apply", lambda documents: None)
    monkeypatch.setattr(eks_deploy_task, "delete_retired", lambda: None)
    monkeypatch.setattr(eks_deploy_task, "rollout", lambda targets: rolled.append(list(targets)))
    monkeypatch.setattr(eks_deploy_task, "report_unselected", lambda: [])
    monkeypatch.setattr(eks_deploy_task, "validate", validate)
    monkeypatch.setattr(
        eks_deploy_task, "wait_for_hostname", lambda name, namespace: balancers[namespace]
    )
    eks_deploy_task.deploy(
        {"tenants": [{"name": "adp"}, {"name": "beta"}], "images": {"platform": _image("b1")}}, []
    )
    assert len(rendered) == 1
    return rolled


def test_each_tenant_gateway_is_rendered_once_and_its_load_balancer_awaited(
    monkeypatch, capsys
) -> None:
    rolled = _deploy_without_a_cluster(
        monkeypatch, {"tenant-adp": "adp.elb.example", "tenant-beta": "beta.elb.example"}
    )

    assert "tenant-adp/mcp-gateway" in rolled[0] and "tenant-beta/mcp-gateway" in rolled[0]
    assert "tenant-adp-review/review-worker" in rolled[0]
    assert "tenant-beta-review/review-worker" in rolled[0]
    assert "mcp-gateway" not in rolled[0]
    assert len(rolled) == 1
    out = capsys.readouterr().out
    assert "https://mcp-adp.mcp.example.internal/mcp from adp.elb.example" in out
    assert "https://mcp-beta.mcp.example.internal/mcp from beta.elb.example" in out


def test_the_deploy_ends_with_the_validation_of_every_tenant(monkeypatch, kube) -> None:
    steps: list[tuple[object, str]] = []
    monkeypatch.setattr(
        "scripts.validation_job.report_after_rollout",
        lambda client, namespace: steps.append((client, namespace)) or False,
    )

    rolled = _deploy_without_a_cluster(
        monkeypatch,
        {"tenant-adp": "adp.elb.example", "tenant-beta": "beta.elb.example"},
        validate=eks_deploy_task.validate,
    )

    assert rolled and steps == [(kube, "agentic-dev-platform")]


def test_a_gateway_load_balancer_that_never_appears_fails_the_deploy(monkeypatch) -> None:
    with pytest.raises(eks_deploy_task.DeployError, match="beta mcp-gateway load balancer"):
        _deploy_without_a_cluster(monkeypatch, {"tenant-adp": "adp.elb.example", "tenant-beta": ""})


def test_the_retired_objects_are_deleted_when_present(kube, capsys) -> None:
    kube.add({"kind": "Namespace", "metadata": {"name": "agent-sandbox"}})

    eks_deploy_task.delete_retired()

    deleted = kube.made("delete")
    assert ("namespace", "", "agent-sandbox", 0) in deleted
    assert ("deployment", "agentic-dev-platform", "activity-worker", 0) in deleted
    assert all(wait == 0 for *_, wait in deleted)
    assert capsys.readouterr().out == '[eks-deployer] namespace "agent-sandbox" deleted\n'


def test_the_mounted_secrets_cover_every_provider_object() -> None:
    keys = eks_deploy_task.mounted_secret_keys(Path(__file__).parents[2] / "deploy/kubernetes/aws")

    assert "database_platform_app" in keys
    assert "temporal_ca" in keys
    assert "mcp_gateway_token" in keys
    assert {"registry_token", "tenant_broker_tls", "coordination_tls"} <= set(keys)


def test_a_tenant_secret_key_needs_no_platform_secret_before_any_tenant_is_onboarded() -> None:
    mounted = ["github_token", "database_platform_app", "mcp_gateway_token"]

    keys = eks_deploy_task.platform_mounted_keys(mounted, {"github_token": "arn:gh"})

    assert keys == ["github_token", "database_platform_app"]


class _FakeSecrets:
    def __init__(self, staged: dict[str, bool]) -> None:
        self._staged = staged

    def describe_secret(self, SecretId):  # noqa: N803 - the boto3 parameter name
        if self._staged[SecretId]:
            return {"VersionIdsToStages": {"v1": ["AWSCURRENT"]}}
        return {}


def test_secrets_without_a_current_value_are_left_out() -> None:
    arns = {"github_token": "arn:gh", "mcp_gateway_token": "arn:mcp"}
    secrets = _FakeSecrets({"arn:gh": False, "arn:mcp": True})

    assert eks_deploy_task.unset_secrets(list(arns), arns, secrets) == ["github_token"]


def test_tenant_secrets_without_a_current_value_are_named_by_tenant() -> None:
    tenants = [{"name": "adp", "secrets": {"github_token": "arn:gh", "jira_pat": "arn:pat"}}]
    secrets = _FakeSecrets({"arn:gh": True, "arn:pat": False})

    assert eks_deploy_task.unset_tenant_secrets(tenants, secrets) == ["adp:jira_pat"]


def test_a_secret_without_an_arn_is_an_error() -> None:
    with pytest.raises(eks_deploy_task.DeployError, match="no secret for github_token"):
        eks_deploy_task.unset_secrets(["github_token"], {}, _FakeSecrets({}))


def test_a_root_without_the_deployer_skips_the_deploy(capsys) -> None:
    assert eks_deploy.deploy(session=None, eks=None, command=["deploy"]) == 0
    assert "skipping" in capsys.readouterr().out


class _Waiter:
    def wait(self, **_):
        return None


class _FakeEcs:
    def __init__(self, exit_code: int) -> None:
        self.exit_code = exit_code
        self.started: dict = {}

    def run_task(self, **request):
        self.started = request
        return {"tasks": [{"taskArn": "arn:aws:ecs:us-east-1:1:task/cluster/abc123"}]}

    def get_waiter(self, name):
        assert name == "tasks_stopped"
        return _Waiter()

    def describe_tasks(self, cluster, tasks):
        return {"tasks": [{"containers": [{"name": "eks-deployer", "exitCode": self.exit_code}]}]}


class _FakeLogs:
    class exceptions:
        ResourceNotFoundException = KeyError

    def __init__(self) -> None:
        self.streams: list[str] = []

    def get_log_events(self, logGroupName, logStreamName, startFromHead, nextToken=""):  # noqa: N803
        if nextToken:
            return {"events": [], "nextForwardToken": nextToken}
        self.streams.append(logStreamName)
        message = "[eks-deployer] deployment/litellm is rolled out"
        return {"events": [{"message": message}], "nextForwardToken": "end"}


DEPLOYER = {
    "cluster": "arn:aws:ecs:us-east-1:1:cluster/platform",
    "task_subnets": ["subnet-m"],
    "log_group": "/aws/ecs/agentic-platform-eks-deployer",
    "tasks": {
        "eks-deployer": {
            "task_definition": "arn:td",
            "container": "eks-deployer",
            "security_groups": ["sg-d"],
        }
    },
}


def test_the_deployer_runs_in_the_management_tier_and_prints_its_log(capsys) -> None:
    ecs, logs = _FakeEcs(0), _FakeLogs()

    eks_deploy.run_deployer(ecs, logs, DEPLOYER, ["deploy", "--omit-secret", "github_token"])

    network = ecs.started["networkConfiguration"]["awsvpcConfiguration"]
    assert network == {
        "subnets": ["subnet-m"],
        "securityGroups": ["sg-d"],
        "assignPublicIp": "DISABLED",
    }
    override = ecs.started["overrides"]["containerOverrides"][0]
    assert override["command"] == ["deploy", "--omit-secret", "github_token"]
    assert logs.streams == ["eks-deployer/eks-deployer/abc123"]
    assert "rolled out" in capsys.readouterr().out


def test_a_failed_deployer_is_an_error() -> None:
    with pytest.raises(eks_deploy.DeployError, match="exited with 1"):
        eks_deploy.run_deployer(_FakeEcs(1), _FakeLogs(), DEPLOYER, ["deploy"])


def test_the_image_carries_everything_the_task_reads() -> None:
    dockerfile = (
        Path(__file__).resolve().parents[2] / "docker/eks-deployer.Dockerfile"
    ).read_text()

    for path in ("scripts/eks_render.py", "scripts/eks_deploy_task.py", "deploy/kubernetes"):
        assert path in dockerfile
    assert "/opt/eks-deployer/charts/aws-load-balancer-controller.tgz" in dockerfile
    assert str(eks_deploy_task.CHART).endswith("charts/aws-load-balancer-controller.tgz")


def test_a_manifest_reads_each_document_and_expands_each_list() -> None:
    text = (
        "---\n"
        "kind: Namespace\n"
        "metadata: {name: a}\n"
        "---\n"
        "---\n"
        "kind: List\n"
        "items:\n"
        "- kind: ConfigMap\n"
        "  data: {since: 2026-12-01}\n"
    )

    objects = eks_deploy_task.manifest_objects(text)

    assert [o["kind"] for o in objects] == ["Namespace", "ConfigMap"]
    assert objects[1]["data"] == {"since": "2026-12-01"}


def test_apply_sends_each_workload_after_the_secret_providers_its_pods_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    def run(args: list[str], *, stdin: str | None = None, timeout: int = 0) -> str:
        sent.append(stdin or "")
        return ""

    monkeypatch.setattr(eks_deploy_task, "run", run)

    eks_deploy_task.apply(
        [
            {"kind": "Deployment", "metadata": {"name": "inbound-webhook"}},
            {"kind": "SecretProviderClass", "metadata": {"name": "inbound-webhook"}},
            {"kind": "ConfigMap", "metadata": {"name": "inbound-webhook-tenant-config"}},
        ]
    )

    kinds = [item["kind"] for item in json.loads(sent[0])["items"]]
    assert kinds == ["SecretProviderClass", "ConfigMap", "Deployment"]


@pytest.mark.parametrize(
    ("names", "host", "covered"),
    [
        (["*.mcp.example.internal"], "mcp-adp.mcp.example.internal", True),
        (["mcp-adp.mcp.example.internal"], "mcp-adp.mcp.example.internal", True),
        (["*.MCP.example.internal."], "mcp-adp.mcp.example.internal", True),
        (["*.example.internal"], "mcp-adp.mcp.example.internal", False),
        (["*.us-east-1.elb.amazonaws.com"], "mcp-adp.mcp.example.internal", False),
        (["mcp-beta.mcp.example.internal"], "mcp-adp.mcp.example.internal", False),
    ],
)
def test_a_wildcard_certificate_covers_one_label(names, host, covered) -> None:
    assert eks_deploy.certificate_covers(names, host) is covered


class _FakeAcm:
    def __init__(self, domain: str, alternatives: list[str]) -> None:
        self.certificate = {"DomainName": domain, "SubjectAlternativeNames": alternatives}

    def describe_certificate(self, CertificateArn):  # noqa: N803 - the boto3 parameter name
        return {"Certificate": self.certificate}


HOSTS = {"adp": "mcp-adp.mcp.example.internal", "beta": "mcp-beta.mcp.example.internal"}


def test_a_certificate_that_misses_a_gateway_host_is_refused() -> None:
    acm = _FakeAcm("mcp-adp.mcp.example.internal", ["mcp-adp.mcp.example.internal"])

    with pytest.raises(eks_deploy.DeployError, match="not mcp-beta.mcp.example.internal"):
        eks_deploy.check_gateway_certificate(acm, "arn:cert", HOSTS)


def test_a_wildcard_certificate_for_the_domain_is_accepted() -> None:
    acm = _FakeAcm("*.mcp.example.internal", ["*.mcp.example.internal"])

    eks_deploy.check_gateway_certificate(acm, "arn:cert", HOSTS)


def _balancer(name: str, vpc: str = "vpc-1") -> dict:
    return {
        "LoadBalancerArn": f"arn:lb/{name}",
        "DNSName": f"internal-{name}.us-east-1.elb.amazonaws.com",
        "CanonicalHostedZoneId": "Z35SXDOTRQ7X7K",
        "VpcId": vpc,
    }


class _FakeElb:
    def __init__(self, balancers: list[dict], tags: dict[str, dict[str, str]]) -> None:
        self.balancers = balancers
        self.tags = tags

    def get_paginator(self, name):
        assert name == "describe_load_balancers"
        balancers = self.balancers

        class _Pages:
            def paginate(self):
                yield {"LoadBalancers": balancers}

        return _Pages()

    def describe_tags(self, ResourceArns):  # noqa: N803 - the boto3 parameter name
        assert len(ResourceArns) <= 20
        return {
            "TagDescriptions": [
                {
                    "ResourceArn": arn,
                    "Tags": [{"Key": k, "Value": v} for k, v in self.tags.get(arn, {}).items()],
                }
                for arn in ResourceArns
            ]
        }


def _stack(stack: str, cluster: str = "platform-eks") -> dict[str, str]:
    return {"elbv2.k8s.aws/cluster": cluster, "ingress.k8s.aws/stack": stack}


def test_every_tenant_gateway_maps_to_the_load_balancer_of_the_gateway_group() -> None:
    elb = _FakeElb(
        [
            _balancer("group"),
            _balancer("other-cluster"),
            _balancer("webhook"),
            _balancer("other-vpc", vpc="vpc-2"),
        ],
        {
            "arn:lb/group": _stack("agentic-dev-platform-mcp-gateway"),
            "arn:lb/other-cluster": _stack("agentic-dev-platform-mcp-gateway", cluster="other"),
            "arn:lb/webhook": _stack("agentic-dev-platform/inbound-webhook"),
            "arn:lb/other-vpc": _stack("agentic-dev-platform-mcp-gateway"),
        },
    )

    found = eks_deploy.gateway_load_balancers(elb, "platform-eks", "vpc-1", ["adp", "beta"])

    assert {tenant: b["LoadBalancerArn"] for tenant, b in found.items()} == {
        "adp": "arn:lb/group",
        "beta": "arn:lb/group",
    }


def test_no_gateway_group_load_balancer_maps_no_tenant() -> None:
    elb = _FakeElb([_balancer("webhook")], {"arn:lb/webhook": _stack("tenant-adp/mcp-gateway")})

    assert eks_deploy.gateway_load_balancers(elb, "platform-eks", "vpc-1", ["adp"]) == {}


class _FakeRoute53:
    def __init__(self) -> None:
        self.changes: list[dict] = []

    def change_resource_record_sets(self, HostedZoneId, ChangeBatch):  # noqa: N803
        self.changes.append({"zone": HostedZoneId, **ChangeBatch})
        return {"ChangeInfo": {"Id": "/change/1", "Status": "PENDING"}}


def test_each_gateway_host_is_an_alias_of_its_tenants_load_balancer() -> None:
    route53 = _FakeRoute53()
    balancers = {"adp": _balancer("adp"), "beta": _balancer("beta")}

    eks_deploy.publish_gateway_hosts(route53, "Z0MCP", HOSTS, balancers)

    assert len(route53.changes) == 1
    assert route53.changes[0]["zone"] == "Z0MCP"
    records = [change["ResourceRecordSet"] for change in route53.changes[0]["Changes"]]
    assert {change["Action"] for change in route53.changes[0]["Changes"]} == {"UPSERT"}
    assert records == [
        {
            "Name": f"mcp-{tenant}.mcp.example.internal",
            "Type": "A",
            "AliasTarget": {
                "HostedZoneId": "Z35SXDOTRQ7X7K",
                "DNSName": f"internal-{tenant}.us-east-1.elb.amazonaws.com",
                "EvaluateTargetHealth": False,
            },
        }
        for tenant in ("adp", "beta")
    ]


def test_a_gateway_without_a_load_balancer_writes_no_record() -> None:
    route53 = _FakeRoute53()

    with pytest.raises(eks_deploy.DeployError, match="MCP gateway of beta"):
        eks_deploy.publish_gateway_hosts(route53, "Z0MCP", HOSTS, {"adp": _balancer("adp")})
    assert route53.changes == []


class _FakeSession:
    def __init__(self, clients: dict) -> None:
        self.clients = clients
        self.order: list[str] = []

    def client(self, name):
        self.order.append(name)
        return self.clients.get(name)


def _eks() -> dict:
    return {
        "deployer": DEPLOYER,
        "cluster_name": "platform-eks",
        "vpc_id": "vpc-1",
        "secret_arns": {},
        "tenant_config_bucket": REGISTRY_BUCKET,
        "mcp_gateway_certificate_arn": "arn:cert",
        "mcp_gateway_zone_id": "Z0MCP",
        "environment_config": {"platform-escalation.yaml": "config_version: 1\n"},
    }


def _hosts_registry() -> _RegistryS3:
    return _RegistryS3(*(_record(name) for name in HOSTS))


@pytest.fixture(autouse=True)
def _deployed_tags(monkeypatch) -> list[str]:
    """Record the images a deploy tags as deployed, from the task definitions it names."""
    tagged: list[str] = []
    monkeypatch.setattr(
        "scripts.deployed_images.task_definition_images",
        lambda ecs, definitions: [f"image-of:{definition}" for definition in definitions],
    )
    monkeypatch.setattr(
        "scripts.deployed_images.protect",
        lambda ecr, images, log: tagged.extend(images) or list(images),
    )
    return tagged


def test_a_completed_deploy_tags_the_images_its_deployer_ran(monkeypatch, _deployed_tags) -> None:
    session = _FakeSession(
        {
            "secretsmanager": _FakeSecrets({}),
            "s3": _RegistryS3(),
            "ecs": _FakeEcs(0),
            "logs": _FakeLogs(),
        }
    )

    assert eks_deploy.deploy(session, {**_eks(), "mcp_gateway_zone_id": ""}, ["deploy"]) == 0

    definition = DEPLOYER["tasks"][eks_deploy.TASK]["task_definition"]
    assert _deployed_tags == [f"image-of:{definition}"]


def test_the_deploy_checks_the_certificate_then_names_each_gateway(monkeypatch) -> None:
    route53 = _FakeRoute53()
    session = _FakeSession(
        {
            "acm": _FakeAcm("*.mcp.example.internal", []),
            "secretsmanager": _FakeSecrets({}),
            "s3": _hosts_registry(),
            "ecs": _FakeEcs(0),
            "logs": _FakeLogs(),
            "elbv2": _FakeElb(
                [_balancer("group")],
                {"arn:lb/group": _stack("agentic-dev-platform-mcp-gateway")},
            ),
            "route53": route53,
        }
    )

    assert eks_deploy.deploy(session, _eks(), ["deploy"]) == 0

    assert session.order.index("acm") < session.order.index("ecs")
    assert session.order.index("ecs") < session.order.index("route53")
    names = [change["ResourceRecordSet"]["Name"] for change in route53.changes[0]["Changes"]]
    assert names == list(HOSTS.values())


def test_an_uncovered_gateway_host_stops_the_deploy_before_the_task(monkeypatch) -> None:
    ecs = _FakeEcs(0)
    session = _FakeSession(
        {"acm": _FakeAcm("*.us-east-1.elb.amazonaws.com", []), "s3": _hosts_registry(), "ecs": ecs}
    )

    with pytest.raises(eks_deploy.DeployError, match="MCP gateway certificate"):
        eks_deploy.deploy(session, _eks(), ["deploy"])
    assert ecs.started == {}


def test_an_environment_config_without_platform_escalation_stops_the_deploy_before_the_task():
    ecs = _FakeEcs(0)
    session = _FakeSession(
        {"acm": _FakeAcm("*.mcp.example.internal", []), "s3": _hosts_registry(), "ecs": ecs}
    )
    eks = {**_eks(), "environment_config": {}}

    with pytest.raises(eks_deploy.DeployError, match="platform-escalation.yaml.example"):
        eks_deploy.deploy(session, eks, ["deploy"])
    assert ecs.started == {}


def test_a_restart_leaves_the_gateway_names_alone() -> None:
    session = _FakeSession({"ecs": _FakeEcs(0), "logs": _FakeLogs()})

    assert eks_deploy.deploy(session, _eks(), ["restart", "mcp-gateway"]) == 0
    assert session.order == ["ecs", "logs"]


def _deployments(replicas: dict[str, int], pods: dict[str, list[str]] | None = None) -> _FakeKube:
    """Deployments and their running pods keyed by `namespace/name`."""
    fake = _FakeKube()
    for target, count in replicas.items():
        namespace, name = target.split("/")
        fake.add(
            {
                "kind": "Deployment",
                "metadata": {"name": name, "namespace": namespace, "annotations": {}},
                "spec": {"replicas": count, "selector": {"matchLabels": {"app": name}}},
            }
        )
    for target, names in (pods or {}).items():
        namespace, name = target.split("/")
        for pod in names:
            fake.add(
                {
                    "kind": "Pod",
                    "metadata": {"name": pod, "namespace": namespace, "labels": {"app": name}},
                    "status": {"phase": "Running"},
                }
            )
    return fake


def _replicas(fake: _FakeKube) -> dict[str, int]:
    return {
        f"{namespace}/{name}": d["spec"]["replicas"]
        for (kind, namespace, name), d in fake.objects.items()
        if kind == "deployment"
    }


def _recorded(fake: _FakeKube) -> dict[str, str]:
    annotation = eks_deploy_task.REPLICAS_ANNOTATION
    return {
        f"{namespace}/{name}": d["metadata"]["annotations"][annotation]
        for (kind, namespace, name), d in fake.objects.items()
        if kind == "deployment" and annotation in d["metadata"]["annotations"]
    }


def _use(monkeypatch, fake: _FakeKube) -> None:
    monkeypatch.setattr(eks_deploy_task, "kube", lambda: fake)


TENANT = {"tenants": [{"name": "adp"}]}


def test_scale_down_records_each_running_deployment_and_keeps_an_earlier_record(
    monkeypatch,
) -> None:
    fake = _deployments({"tenant-adp/activity-worker": 2, "agentic-dev-platform/litellm": 0})
    fake.objects[("deployment", "agentic-dev-platform", "litellm")]["metadata"]["annotations"][
        eks_deploy_task.REPLICAS_ANNOTATION
    ] = "1"
    _use(monkeypatch, fake)

    running = eks_deploy_task.scale_down(["tenant-workers", "litellm", "inbound-webhook"], TENANT)

    assert running == []
    assert _replicas(fake) == {
        "tenant-adp/activity-worker": 0,
        "agentic-dev-platform/litellm": 0,
    }
    assert _recorded(fake) == {
        "tenant-adp/activity-worker": "2",
        "agentic-dev-platform/litellm": "1",
    }


def test_scale_up_restores_only_the_recorded_deployments_and_forgets_the_record(
    monkeypatch,
) -> None:
    fake = _deployments({"tenant-adp/activity-worker": 0, "agentic-dev-platform/litellm": 0})
    fake.objects[("deployment", "tenant-adp", "activity-worker")]["metadata"]["annotations"][
        eks_deploy_task.REPLICAS_ANNOTATION
    ] = "2"
    _use(monkeypatch, fake)

    eks_deploy_task.scale_up(["tenant-workers", "litellm"], TENANT)

    assert _replicas(fake) == {
        "tenant-adp/activity-worker": 2,
        "agentic-dev-platform/litellm": 0,
    }
    assert _recorded(fake) == {}
    assert fake.made("wait_rollout") == [
        ("tenant-adp/activity-worker", eks_deploy_task.SCALE_UP_SECONDS)
    ]


def test_check_stopped_names_each_running_pod_and_fails(monkeypatch, capsys) -> None:
    fake = _deployments(
        {"tenant-adp/activity-worker": 0, "agentic-dev-platform/inbound-webhook": 0},
        pods={"agentic-dev-platform/inbound-webhook": ["inbound-webhook-7d9-abc"]},
    )
    _use(monkeypatch, fake)
    monkeypatch.setattr(eks_deploy_task, "write_kubeconfig", lambda cluster, path: None)
    monkeypatch.setenv("DEPLOY_INPUTS", json.dumps({"cluster": {}, **TENANT}))
    monkeypatch.setenv("KUBECONFIG", "")

    exit_code = eks_deploy_task.main(["check-stopped", "tenant-workers", "inbound-webhook"])

    assert exit_code == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{eks_deploy_task.RUNNING_POD}agentic-dev-platform/inbound-webhook-7d9-abc"
    ]


def _pinned_check(monkeypatch, capsys, pinned: list[str]) -> tuple[int, str]:
    """Return the exit code and log of the pinned execution check finding ``pinned``."""
    from scripts import pinned_executions

    async def found(build_id: str) -> list[str]:
        return pinned

    monkeypatch.setattr(pinned_executions, "_pinned", found)
    exit_code = pinned_executions.main(["build-7"])
    return exit_code, capsys.readouterr().out


def _job_outcome(monkeypatch, exit_code: int, log: str) -> list[tuple[str, list[str]]]:
    from scripts import validation_job

    jobs: list[tuple[str, list[str]]] = []

    def run_job(client, namespace, args, *, entry):
        jobs.append((entry, list(args)))
        return validation_job.JobResult(exit_code == 0, exit_code, log)

    monkeypatch.setattr(validation_job, "run_job", run_job)
    return jobs


def test_a_build_without_pinned_runs_returns_no_workflow_ids(monkeypatch, capsys) -> None:
    jobs = _job_outcome(monkeypatch, *_pinned_check(monkeypatch, capsys, []))

    assert eks_deploy_task.pinned_workflow_ids("build-7") == []
    assert jobs == [("scripts.pinned_executions", ["build-7"])]


def test_a_build_with_pinned_runs_returns_the_listed_workflow_ids(monkeypatch, capsys) -> None:
    _job_outcome(monkeypatch, *_pinned_check(monkeypatch, capsys, ["run-adp-1", "run-beta-2"]))

    assert eks_deploy_task.pinned_workflow_ids("build-7") == ["run-adp-1", "run-beta-2"]


def test_a_pinned_exit_whose_log_lists_no_workflow_id_fails_the_deploy(monkeypatch, capsys) -> None:
    exit_code, _ = _pinned_check(monkeypatch, capsys, ["run-adp-1"])
    _job_outcome(monkeypatch, exit_code, "")

    with pytest.raises(eks_deploy_task.DeployError, match="listed no workflow id"):
        eks_deploy_task.pinned_workflow_ids("build-7")


def test_a_pinned_check_that_crashes_fails_the_deploy_with_its_log_tail(monkeypatch) -> None:
    log = "\n".join([*(f"line {n}" for n in range(40)), "RuntimeError: Temporal refused"])
    _job_outcome(monkeypatch, 1, log)

    with pytest.raises(eks_deploy_task.DeployError) as raised:
        eks_deploy_task.pinned_workflow_ids("build-7")

    assert "exited 1" in str(raised.value) and "RuntimeError: Temporal refused" in str(raised.value)
    assert "line 0\n" not in str(raised.value)


SLOT_LABEL = "agentic-dev-platform/slot"
NAME_LABEL = "app.kubernetes.io/name"


def _image(build: str) -> str:
    registry = "999999999999.dkr.ecr.us-west-2.amazonaws.com/x"
    return f"{registry}/platform:{build}-abc1234-arm64@sha256:{'a' * 64}"


def _worker(namespace: str, name: str, build: str, slot: str | None = "current") -> dict:
    """A live worker Deployment, without the slot label when ``slot`` is None."""
    labels = {NAME_LABEL: name, **({SLOT_LABEL: slot} if slot else {})}
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": f"{name}-drain" if slot == "drain" else name,
            "namespace": namespace,
            "uid": "4f1c",
            "resourceVersion": "812",
            "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"},
        },
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": dict(labels)},
            "template": {
                "metadata": {"labels": dict(labels)},
                "spec": {
                    "serviceAccountName": name,
                    "containers": [
                        {
                            "name": name,
                            "image": _image(build),
                            "env": [{"name": "TENANT", "value": "adp"}],
                        }
                    ],
                },
            },
        },
        "status": {"readyReplicas": 1},
    }


def _build(deployment: dict) -> str:
    image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
    return image.split("@")[0].rsplit(":", 1)[1].rsplit("-", 2)[0]


class _Cluster(_FakeKube):
    """Live Deployments and pods, which records each change in order.

    Called as `run`, it serves the kubectl apply of the task.
    """

    def __init__(self, *deployments: dict, pods: list[dict] | None = None) -> None:
        super().__init__(*deployments, *({"kind": "Pod", **pod} for pod in pods or []))
        self.changes: list[tuple[str, ...]] = []

    @property
    def deployments(self) -> dict[str, dict]:
        return {
            f"{namespace}/{name}": d
            for (kind, namespace, name), d in self.objects.items()
            if kind == "deployment"
        }

    def __call__(self, args: list[str], *, stdin: str | None = None, **_: object) -> str:
        if args[1] != "apply":
            raise AssertionError(args)
        for item in json.loads(stdin or "")["items"]:
            if item["kind"] == "ConfigMap":
                target = f"{item['metadata']['namespace']}/{item['metadata']['name']}"
                self.changes.append(("apply", target, "configmap"))
            if item["kind"] != "Deployment":
                continue
            self.add(item)
            target = f"{item['metadata']['namespace']}/{item['metadata']['name']}"
            self.changes.append(("apply", target, _build(item)))
        return ""

    def wait_rollout(self, name: str, namespace: str, timeout: float) -> str:
        self.changes.append(("rollout status", f"{namespace}/{name}"))
        return super().wait_rollout(name, namespace, timeout)

    def restart(self, name: str, namespace: str) -> None:
        self.changes.append(("rollout restart", f"{namespace}/{name}"))
        super().restart(name, namespace)

    def scale(self, kind: str, name: str, namespace: str, replicas: int) -> None:
        self.changes.append(("scale to zero", namespace))
        super().scale(kind, name, namespace, replicas)

    def delete(self, kind: str, name: str, namespace: str = "", *, wait: float = 0.0) -> bool:
        if _kind(kind) == "deployment" and (_kind(kind), namespace, name) in self.objects:
            self.changes.append(("delete", f"{namespace}/{name}"))
        return super().delete(kind, name, namespace, wait=wait)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        kind, namespace, name = _parse_path(path)
        if method == "DELETE" and kind == "deployment":
            self.changes.append(("delete", f"{namespace}/{name}"))
        return super().request(method, path, **kwargs)


def _pinned(monkeypatch, pinned: dict[str, list[str]]) -> list[str]:
    checked: list[str] = []

    def check(build: str) -> list[str]:
        checked.append(build)
        return pinned.get(build, [])

    monkeypatch.setattr(eks_deploy_task, "pinned_workflow_ids", check)
    return checked


def _slot_inputs(build: str, tenants: tuple[str, ...] = ("adp",)) -> dict:
    return {"tenants": [{"name": name} for name in tenants], "images": {"platform": _image(build)}}


def _deploy_slots(
    monkeypatch,
    cluster: _Cluster,
    build: str,
    rendered: list[dict],
    tenants: tuple[str, ...] = ("adp",),
    *,
    inputs: dict | None = None,
    run: Any = None,
) -> None:
    monkeypatch.setattr(eks_deploy_task, "run", run or cluster)
    _use(monkeypatch, cluster)
    monkeypatch.setattr(eks_deploy_task, "install_controller", lambda inputs, documents: None)
    monkeypatch.setattr(eks_deploy_task, "install_agent_sandbox", lambda inputs, documents: None)
    monkeypatch.setattr(eks_deploy_task, "overlay_documents", list)
    monkeypatch.setattr(eks_deploy_task, "render", lambda *_, **__: (rendered, []))
    monkeypatch.setattr(eks_deploy_task, "delete_retired", lambda: None)
    monkeypatch.setattr(eks_deploy_task, "report_unselected", lambda: [])
    monkeypatch.setattr(eks_deploy_task, "validate", lambda: None)
    eks_deploy_task.deploy(inputs or _slot_inputs(build, tenants), [])


def _changes(cluster: _Cluster) -> list[tuple[str, ...]]:
    return [event for event in cluster.changes if event[0] != "rollout status"]


def test_a_deploy_keeps_the_pinned_build_in_a_drain_slot_before_the_current_slot_moves(
    monkeypatch,
) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert cluster.changes[:3] == [
        ("apply", "tenant-adp/activity-worker-drain", "b1"),
        ("rollout status", "tenant-adp/activity-worker-drain"),
        ("apply", "tenant-adp/activity-worker", "b2"),
    ]
    drain = cluster.deployments["tenant-adp/activity-worker-drain"]
    template = drain["spec"]["template"]
    assert drain["spec"]["selector"]["matchLabels"] == {
        NAME_LABEL: "activity-worker",
        SLOT_LABEL: "drain",
    }
    assert template["metadata"]["labels"][SLOT_LABEL] == "drain"
    assert template["spec"]["serviceAccountName"] == "activity-worker"
    env = template["spec"]["containers"][0]["env"]
    assert {"name": "WORKER_SLOT", "value": "drain"} in env
    assert {"name": "TENANT", "value": "adp"} in env
    assert "uid" not in drain["metadata"] and "status" not in drain
    assert "kubectl.kubernetes.io/last-applied-configuration" not in drain["metadata"].get(
        "annotations", {}
    )
    assert ("rollout status", "tenant-adp/activity-worker-drain") in cluster.changes[3:]


def test_a_deploy_applies_the_config_before_the_drain_slot_it_waits_for(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp-review", "review-worker", "b1"))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})
    config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "platform-config", "namespace": "tenant-adp-review"},
        "data": {"review-trust-root.yaml": "keys: []"},
    }

    _deploy_slots(
        monkeypatch, cluster, "b2", [config, _worker("tenant-adp-review", "review-worker", "b2")]
    )

    assert cluster.changes[:3] == [
        ("apply", "tenant-adp-review/platform-config", "configmap"),
        ("apply", "tenant-adp-review/review-worker-drain", "b1"),
        ("rollout status", "tenant-adp-review/review-worker-drain"),
    ]


def test_the_first_drain_of_a_worker_without_the_slot_label_recreates_the_current_slot(
    monkeypatch,
) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1", slot=None))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert _changes(cluster)[:3] == [
        ("apply", "tenant-adp/activity-worker-drain", "b1"),
        ("delete", "tenant-adp/activity-worker"),
        ("apply", "tenant-adp/activity-worker", "b2"),
    ]
    drain = cluster.deployments["tenant-adp/activity-worker-drain"]
    assert drain["spec"]["template"]["metadata"]["labels"][SLOT_LABEL] == "drain"
    assert {"name": "WORKER_SLOT", "value": "drain"} in drain["spec"]["template"]["spec"][
        "containers"
    ][0]["env"]


def test_a_run_pinned_to_the_old_build_drains_only_its_own_tenants_worker(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b1"),
        _worker("tenant-beta", "activity-worker", "b1"),
    )
    _pinned(monkeypatch, {"b1": ["run-adp-1 agent-platform-adp"]})

    _deploy_slots(
        monkeypatch,
        cluster,
        "b2",
        [
            _worker("tenant-adp", "activity-worker", "b2"),
            _worker("tenant-beta", "activity-worker", "b2"),
        ],
        tenants=("adp", "beta"),
    )

    assert "tenant-adp/activity-worker-drain" in cluster.deployments
    assert "tenant-beta/activity-worker-drain" not in cluster.deployments


def test_a_deploy_with_no_runs_pinned_to_the_old_build_starts_no_drain(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned(monkeypatch, {})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert _changes(cluster) == [("apply", "tenant-adp/activity-worker", "b2")]
    assert "tenant-adp/activity-worker-drain" not in cluster.deployments


def test_a_later_deploy_removes_the_drain_once_its_build_has_no_pinned_runs(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _pinned(monkeypatch, {})

    _deploy_slots(monkeypatch, cluster, "b3", [_worker("tenant-adp", "activity-worker", "b3")])

    assert _changes(cluster) == [
        ("apply", "tenant-adp/activity-worker", "b3"),
        ("delete", "tenant-adp/activity-worker-drain"),
    ]


def _pinned_after_rollout(
    monkeypatch,
    cluster: _Cluster,
    late: dict[str, list[str]],
    before: dict[str, list[str]] | None = None,
) -> None:
    """Report ``late`` as well once the apply has moved a worker, as intake does mid-rollout."""

    def check(build: str) -> list[str]:
        applied = any(event[0] == "apply" for event in cluster.changes)
        return (before or {}).get(build, []) + (late.get(build, []) if applied else [])

    monkeypatch.setattr(eks_deploy_task, "pinned_workflow_ids", check)


def test_a_run_pinned_to_the_replaced_build_during_the_rollout_gets_a_drain(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned_after_rollout(monkeypatch, cluster, {"b1": ["run-adp-7"]})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert _changes(cluster) == [
        ("apply", "tenant-adp/activity-worker", "b2"),
        ("apply", "tenant-adp/activity-worker-drain", "b1"),
    ]
    drain = cluster.deployments["tenant-adp/activity-worker-drain"]
    assert drain["spec"]["template"]["metadata"]["labels"][SLOT_LABEL] == "drain"


def test_a_late_pinned_run_with_the_drain_slot_taken_fails_the_deploy_naming_it(
    monkeypatch,
) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _pinned_after_rollout(monkeypatch, cluster, {"b2": ["run-adp-7"]}, {"b1": ["run-adp-1"]})

    with pytest.raises(eks_deploy_task.DeployError, match="run-adp-7 pinned to build b2") as raised:
        _deploy_slots(monkeypatch, cluster, "b3", [_worker("tenant-adp", "activity-worker", "b3")])

    assert "activity-worker-drain still serves build b1" in str(raised.value)


def test_a_late_run_of_another_tenant_leaves_this_tenants_worker_alone(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _pinned_after_rollout(
        monkeypatch,
        cluster,
        {"b2": ["run-beta-7 agent-platform-beta"]},
        {"b1": ["run-adp-1 agent-platform-adp"]},
    )

    _deploy_slots(monkeypatch, cluster, "b3", [_worker("tenant-adp", "activity-worker", "b3")])

    assert ("apply", "tenant-adp/activity-worker-drain", "b2") not in cluster.changes


def test_a_failed_late_pin_check_names_the_replaced_build_and_the_worker(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    calls: list[str] = []

    def check(build: str) -> list[str]:
        calls.append(build)
        if any(event[0] == "apply" for event in cluster.changes):
            raise eks_deploy_task.DeployError("the pinned execution check of b1 exited 1")
        return []

    monkeypatch.setattr(eks_deploy_task, "pinned_workflow_ids", check)

    with pytest.raises(
        eks_deploy_task.DeployError, match="pinned to build b1 during the"
    ) as raised:
        _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert "tenant-adp/activity-worker" in str(raised.value)
    assert "python -m scripts.pinned_executions b1" in str(raised.value)


def _preflight(monkeypatch, cluster: _Cluster, build: str, capsys) -> tuple[int, str]:
    _registry(monkeypatch, *(_record(entry["name"]) for entry in _slot_inputs(build)["tenants"]))
    monkeypatch.setattr(eks_deploy_task, "run", cluster)
    _use(monkeypatch, cluster)
    monkeypatch.setattr(eks_deploy_task, "write_kubeconfig", lambda cluster, path: None)
    inputs = {key: value for key, value in _slot_inputs(build).items() if key != "tenants"}
    monkeypatch.setenv("DEPLOY_INPUTS", json.dumps({"cluster": {}, **inputs}))
    monkeypatch.setenv("KUBECONFIG", "")
    exit_code = eks_deploy_task.main(["preflight"])
    captured = capsys.readouterr()
    return exit_code, captured.out + captured.err


def test_a_preflight_refuses_a_third_pinned_build_and_names_both_builds_and_their_runs(
    monkeypatch, capsys
) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _pinned(monkeypatch, {"b1": ["run-adp-1"], "b2": ["run-adp-2", "run-adp-3"]})

    exit_code, log = _preflight(monkeypatch, cluster, "b3", capsys)

    assert exit_code == 1
    assert "tenant-adp/activity-worker" in log
    assert "build b2 pinned by run-adp-2, run-adp-3" in log
    assert "build b1 pinned by run-adp-1" in log
    assert cluster.changes == []


def test_a_preflight_reads_a_drain_scaled_to_zero_as_holding_its_build(monkeypatch, capsys) -> None:
    asleep = _worker("tenant-adp", "activity-worker", "b1", slot="drain")
    asleep["spec"]["replicas"] = 0
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b2"), asleep)
    _pinned(monkeypatch, {"b1": ["run-adp-1"], "b2": ["run-adp-2"]})

    exit_code, log = _preflight(monkeypatch, cluster, "b3", capsys)

    assert exit_code == 1
    assert "build b1 pinned by run-adp-1" in log


def test_a_preflight_that_finds_a_slot_changes_nothing(monkeypatch, capsys) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    exit_code, log = _preflight(monkeypatch, cluster, "b2", capsys)

    assert exit_code == 0
    assert "activity-worker-drain keeps build b1" in log
    assert cluster.changes == []
    assert "tenant-adp/activity-worker-drain" not in cluster.deployments


def test_a_claim_replacement_restores_the_drain_replicas(monkeypatch) -> None:
    claim = _review_claim(["ReadWriteMany"])
    cluster = _Cluster(
        _worker("tenant-adp-review", "review-worker", "b2"),
        _worker("tenant-adp-review", "review-worker", "b1", slot="drain"),
    )
    cluster.deployments["tenant-adp-review/review-worker-drain"]["spec"]["replicas"] = 2
    cluster.add(_review_claim(["ReadOnlyMany"]))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(
        monkeypatch, cluster, "b2", [claim, _worker("tenant-adp-review", "review-worker", "b2")]
    )

    assert ("scale to zero", "tenant-adp-review") in cluster.changes
    assert cluster.deployments["tenant-adp-review/review-worker-drain"]["spec"]["replicas"] == 2


def test_restarting_the_tenant_workers_rolls_both_slots_when_a_drain_exists(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _use(monkeypatch, cluster)

    eks_deploy_task.restart(["tenant-workers"], TENANT)

    assert [event for event in cluster.changes if event[0] == "rollout restart"] == [
        ("rollout restart", "tenant-adp/activity-worker"),
        ("rollout restart", "tenant-adp/activity-worker-drain"),
    ]


def test_the_current_slot_resolves_only_its_own_pods_while_a_drain_runs(monkeypatch) -> None:
    pods = [
        {
            "metadata": {
                "namespace": "tenant-adp",
                "name": f"activity-worker-{slot}-7d9",
                "labels": {NAME_LABEL: "activity-worker", SLOT_LABEL: slot},
            },
            "status": {"phase": "Running"},
        }
        for slot in ("current", "drain")
    ]
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
        pods=pods,
    )
    _use(monkeypatch, cluster)

    assert eks_deploy_task.running_pods(["tenant-adp/activity-worker"]) == [
        "tenant-adp/activity-worker-current-7d9"
    ]
    assert eks_deploy_task.running_pods(eks_deploy_task.expand(["tenant-workers"], TENANT)) == [
        "tenant-adp/activity-worker-current-7d9",
        "tenant-adp/activity-worker-drain-7d9",
    ]


def _check(**accept) -> None:
    eks_deploy_task.check_release(
        _slot_inputs("b3"),
        accept_unreplayable=accept.get("unreplayable", False),
        accept_lower_floor=accept.get("lower_floor", False),
    )


UNREPLAYABLE = (
    eks_deploy_task.UNREPLAYABLE_EXIT_CODE,
    "[replay-parked] 1 parked run(s) do not replay on build b3:\n"
    "  draft-pr-ADSER-37-intake-1 b2 Nondeterminism at event 40",
)


def test_a_release_that_cannot_replay_a_parked_run_is_refused_and_names_it(monkeypatch) -> None:
    jobs = _release_jobs(monkeypatch, {(eks_deploy_task.REPLAY_ENTRY, "new"): UNREPLAYABLE})

    with pytest.raises(eks_deploy_task.DeployError) as raised:
        _check()

    assert "draft-pr-ADSER-37-intake-1 b2 Nondeterminism at event 40" in str(raised.value)
    assert "--accept-unreplayable" in str(raised.value)
    assert jobs[0] == (eks_deploy_task.REPLAY_ENTRY, ["--build-id", "b3"], _image("b3"))


def test_an_accepted_unreplayable_release_proceeds_and_lists_the_held_runs(
    monkeypatch, capsys
) -> None:
    _release_jobs(monkeypatch, {(eks_deploy_task.REPLAY_ENTRY, "new"): UNREPLAYABLE})

    _check(unreplayable=True)

    assert "draft-pr-ADSER-37-intake-1" in capsys.readouterr().out


def test_a_replay_check_that_cannot_reach_temporal_refuses_the_release(monkeypatch) -> None:
    _release_jobs(monkeypatch, {(eks_deploy_task.REPLAY_ENTRY, "new"): (4, "connection refused")})

    with pytest.raises(eks_deploy_task.DeployError, match="connection refused"):
        _check(unreplayable=True)


def test_a_build_below_the_floor_it_carries_is_refused(monkeypatch) -> None:
    _release_jobs(
        monkeypatch,
        {(eks_deploy_task.FLOOR_ENTRY, "new"): (eks_deploy_task.BELOW_OWN_FLOOR_EXIT, "below")},
    )

    with pytest.raises(eks_deploy_task.DeployError, match="below the release floor it carries"):
        _check(lower_floor=True)


def test_a_floor_lower_than_the_outgoing_image_is_refused_unless_accepted(monkeypatch) -> None:
    jobs = _release_jobs(
        monkeypatch,
        {
            (eks_deploy_task.FLOOR_ENTRY, "new"): (0, "[release-floor] floor 0.3.0.20261130160000"),
            (eks_deploy_task.FLOOR_ENTRY, "old"): (eks_deploy_task.LOWER_FLOOR_EXIT, "higher"),
        },
    )

    with pytest.raises(eks_deploy_task.DeployError, match="--accept-lower-floor"):
        _check()
    _check(lower_floor=True)

    assert (eks_deploy_task.FLOOR_ENTRY, ["--not-above", "0.3.0.20261130160000"], "") in jobs


def test_an_outgoing_image_without_the_floor_check_counts_as_no_floor(monkeypatch) -> None:
    _release_jobs(
        monkeypatch,
        {(eks_deploy_task.FLOOR_ENTRY, "old"): (1, "No module named scripts.release_floor_check")},
    )

    _check()


@pytest.mark.parametrize("failure", [(None, "the Job did not finish"), (1, "KeyError: 'floors'")])
def test_an_outgoing_floor_check_that_fails_refuses_the_release_unless_accepted(
    monkeypatch, failure
) -> None:
    _release_jobs(monkeypatch, {(eks_deploy_task.FLOOR_ENTRY, "old"): failure})

    with pytest.raises(eks_deploy_task.DeployError, match="--accept-lower-floor"):
        _check()
    _check(lower_floor=True)


def _runner_config(semgrep: str) -> dict:
    return {
        "kind": "ConfigMap",
        "metadata": {"name": eks_deploy_task.RUNNER_CONFIG},
        "data": {"SEMGREP_IMAGE": semgrep},
    }


@pytest.mark.parametrize(
    ("live", "restarted"), [("semgrep@sha256:old", True), ("semgrep@sha256:new", False)]
)
def test_a_changed_scanner_image_restarts_the_kept_drain_slot(kube, live, restarted) -> None:
    kube.add(
        {
            "kind": "ConfigMap",
            "metadata": {
                "name": eks_deploy_task.RUNNER_CONFIG,
                "namespace": "agentic-dev-platform",
            },
            "data": {"SEMGREP_IMAGE": live},
        }
    )
    changed = eks_deploy_task.runner_images_changed([_runner_config("semgrep@sha256:new")])
    move = eks_deploy_task.SlotMove(
        "tenant-adp/activity-worker", None, "b3", "b2", False, True, None, "adp"
    )
    eks_deploy_task.restart_drains([move], changed)

    assert kube.made("restart") == ([("tenant-adp/activity-worker-drain",)] if restarted else [])


def test_a_release_refused_for_slots_says_to_decide_the_named_runs(monkeypatch, capsys) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    _pinned(monkeypatch, {"b1": ["run-adp-1"], "b2": ["run-adp-2"]})

    exit_code, log = _preflight(monkeypatch, cluster, "b3", capsys)

    assert exit_code == 1
    assert "Decide each named run with Redo or Reject" in log


def test_a_floor_lower_than_the_last_completed_deploy_is_refused_unless_accepted(
    monkeypatch,
) -> None:
    jobs = _release_jobs(
        monkeypatch,
        {(eks_deploy_task.FLOOR_ENTRY, "new"): (0, "[release-floor] floor 0.3.0.20261130160000")},
    )
    monkeypatch.setattr(eks_deploy_task, "recorded_release_floor", lambda: "0.3.0.20261201090000")

    with pytest.raises(eks_deploy_task.DeployError, match="last completed deploy"):
        _check()
    assert _check_floor(lower_floor=True) == "0.3.0.20261130160000"
    assert all(image for entry, _, image in jobs if entry == eks_deploy_task.FLOOR_ENTRY)


def test_a_floor_at_or_above_the_last_completed_deploy_passes_without_the_outgoing_job(
    monkeypatch,
) -> None:
    jobs = _release_jobs(
        monkeypatch,
        {(eks_deploy_task.FLOOR_ENTRY, "new"): (0, "[release-floor] floor 0.3.0.20261201090000")},
    )
    monkeypatch.setattr(eks_deploy_task, "recorded_release_floor", lambda: "0.3.0.20261201090000")

    assert _check_floor() == "0.3.0.20261201090000"
    assert [args for entry, args, _ in jobs if "--not-above" in args] == []


def test_a_completed_deploy_records_its_build_and_floor(monkeypatch, _release_passes) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned(monkeypatch, {})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert _release_passes == [("b2", "none")]


def _check_floor(**accept) -> str:
    return eks_deploy_task.check_release(
        _slot_inputs("b3"),
        accept_unreplayable=False,
        accept_lower_floor=accept.get("lower_floor", False),
    )


def test_the_controller_starts_after_its_policies_and_replaces_a_release_left_elsewhere(
    monkeypatch, kube
) -> None:
    calls: list[list[str]] = []
    applied: list[list[str]] = []

    def run(args, **_):
        calls.append(list(args))
        if args[:2] == [eks_deploy_task.HELM, "list"]:
            return json.dumps(
                [{"name": "aws-load-balancer-controller", "namespace": "kube-system"}]
            )
        return ""

    monkeypatch.setattr(eks_deploy_task, "run", run)
    monkeypatch.setattr(
        eks_deploy_task,
        "apply",
        lambda documents: applied.append([d["metadata"]["name"] for d in documents]),
    )
    namespace = "aws-load-balancer-controller"
    documents = [
        {"kind": "Namespace", "metadata": {"name": namespace}},
        {"kind": "NetworkPolicy", "metadata": {"name": "baseline", "namespace": namespace}},
        {
            "kind": "Deployment",
            "metadata": {"name": "litellm", "namespace": "agentic-dev-platform"},
        },
    ]
    inputs = {
        "load_balancer_controller": {
            "namespace": namespace,
            "service_account": "aws-load-balancer-controller",
            "image_repository": "registry/controller",
            "app_version": "v2.99.0",
        },
        "cluster": {"name": "c", "region": "us-east-1", "vpc_id": "vpc-1"},
        "node_pool_label": "pool",
    }

    eks_deploy_task.install_controller(inputs, documents)

    assert applied == [[namespace, "baseline"]]
    helm = [call[1:4] for call in calls if call[0] == eks_deploy_task.HELM]
    assert helm[1:] == [
        ["uninstall", "aws-load-balancer-controller", "--namespace"],
        ["upgrade", "--install", "aws-load-balancer-controller"],
    ]
    install = next(call for call in calls if call[1:3] == ["upgrade", "--install"])
    assert install[install.index("--namespace") + 1] == namespace
    assert [call for call in kube.calls if call[0] != "get"] == [
        ("restart", f"{namespace}/aws-load-balancer-controller"),
        (
            "wait_rollout",
            f"{namespace}/aws-load-balancer-controller",
            eks_deploy_task.ROLLOUT_SECONDS,
        ),
    ]


RELEASE_YAML = """\
apiVersion: v1
kind: Namespace
metadata:
  name: agent-sandbox-system
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agent-sandbox-controller
  namespace: agent-sandbox-system
spec:
  template:
    spec:
      containers:
      - name: c
        image: registry.k8s.io/x
"""


def test_the_agent_sandbox_controller_runs_the_mirror_after_its_policies(
    monkeypatch, kube, tmp_path
) -> None:
    events: list[tuple[str, Any]] = []

    def run(args, stdin=None, **_):
        assert stdin is not None
        events.append((args[1], json.loads(stdin)))
        return ""

    manifest = tmp_path / "agent-sandbox.yaml"
    manifest.write_text(RELEASE_YAML, encoding="utf-8")
    monkeypatch.setattr(eks_deploy_task, "AGENT_SANDBOX_MANIFEST", manifest)
    monkeypatch.setattr(eks_deploy_task, "run", run)
    monkeypatch.setattr(
        kube,
        "wait_rollout",
        lambda name, namespace, timeout: events.append(("wait_rollout", f"{namespace}/{name}")),
    )
    monkeypatch.setattr(
        eks_deploy_task,
        "apply",
        lambda documents: events.append(("policies", [d["metadata"]["name"] for d in documents])),
    )
    documents = [
        {"kind": "Namespace", "metadata": {"name": "agent-sandbox-system"}},
        {
            "kind": "NetworkPolicy",
            "metadata": {"name": "baseline", "namespace": "agent-sandbox-system"},
        },
        {
            "kind": "Deployment",
            "metadata": {"name": "litellm", "namespace": "agentic-dev-platform"},
        },
    ]
    inputs = {
        "agent_sandbox": {"image": "ecr/agent-sandbox-controller@sha256:1"},
        "node_pool_label": "pool",
    }

    eks_deploy_task.install_agent_sandbox(inputs, documents)

    assert [step for step, _ in events] == ["policies", "apply", "wait_rollout"]
    assert events[2][1] == "agent-sandbox-system/agent-sandbox-controller"
    assert events[0][1] == ["agent-sandbox-system", "baseline"]
    deployment = events[1][1]["items"][1]["spec"]["template"]["spec"]
    assert deployment["containers"][0]["image"] == "ecr/agent-sandbox-controller@sha256:1"
    assert deployment["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True
    assert deployment["securityContext"]["runAsNonRoot"] is True
    assert deployment["nodeSelector"] == {"pool": "platform"}


def test_a_deploy_without_the_mirrored_controller_image_names_the_variable() -> None:
    with pytest.raises(eks_deploy_task.DeployError, match="eks_agent_sandbox_controller_image"):
        eks_deploy_task.install_agent_sandbox({"agent_sandbox": {"image": ""}}, [])


def _main(monkeypatch, cluster: _FakeKube, inputs: dict, argv: list[str]) -> int:
    _use(monkeypatch, cluster)
    monkeypatch.setattr(eks_deploy_task, "write_kubeconfig", lambda cluster, path: None)
    monkeypatch.setenv("DEPLOY_INPUTS", json.dumps({"cluster": {"region": "us-east-1"}, **inputs}))
    monkeypatch.setenv("KUBECONFIG", "")
    return eks_deploy_task.main(argv)


def test_the_deploy_inputs_name_no_tenant_the_registry_lacks() -> None:
    adp = {"name": "adp", "secrets": {"github_token": "arn:gh"}, "settings": {}}

    resolved = eks_deploy_task.with_registry_tenants({"tenants": [adp]}, "deploy")

    assert resolved["tenants"] == []


def test_the_registry_lists_each_tenant_that_is_not_removed(monkeypatch) -> None:
    deploy = {"workspace_volume_handle": "fs-1::fsap-adp", "secrets": {"github_token": "arn:gh"}}
    _registry(
        monkeypatch,
        _record("adp", "disabled", **deploy),
        _record("gamma"),
        _record("beta", "removed"),
    )

    resolved = eks_deploy_task.with_registry_tenants({}, "deploy")

    assert resolved["tenants"] == [
        {
            **deploy,
            "name": "adp",
            "settings": {"TICKET_BACKEND": "rebar"},
            "mcp_gateway_host": "mcp-adp.mcp.example.internal",
            "config_bucket": REGISTRY_BUCKET,
            "signing_profile": "",
            "kms_key_arn": "",
            "alert_topic_arn": "",
            "state": "disabled",
        },
        {
            "workspace_volume_handle": "fs-1::fsap-gamma",
            "name": "gamma",
            "settings": {"TICKET_BACKEND": "rebar"},
            "mcp_gateway_host": "mcp-gamma.mcp.example.internal",
            "config_bucket": REGISTRY_BUCKET,
            "signing_profile": "",
            "kms_key_arn": "",
            "alert_topic_arn": "",
            "state": "active",
        },
    ]


@pytest.mark.parametrize(
    ("command", "listed"), [("deploy", ["gamma"]), ("scale-up", ["adp", "gamma"])]
)
def test_a_rendering_command_leaves_out_a_tenant_without_a_deploy_entry(
    monkeypatch, capsys, command, listed
) -> None:
    provisioning = {**_record("adp"), "observed_state": "provisioning", "resources": {}}
    _registry(monkeypatch, provisioning, _record("gamma"))

    resolved = eks_deploy_task.with_registry_tenants({}, command)

    assert [entry["name"] for entry in resolved["tenants"]] == listed
    assert ("tenant adp has no deploy entry" in capsys.readouterr().out) == (command == "deploy")


def _asleep(*tenants: str) -> _FakeKube:
    """Each tenant's worker asleep at zero replicas with two recorded, labeled by its tenant."""
    fake = _deployments({f"tenant-{tenant}/activity-worker": 0 for tenant in tenants})
    for tenant in tenants:
        deployment = fake.objects[("deployment", f"tenant-{tenant}", "activity-worker")]
        deployment["metadata"]["annotations"][eks_deploy_task.REPLICAS_ANNOTATION] = "2"
        deployment["metadata"]["labels"] = {"agentic-dev-platform/tenant": tenant}
    return fake


def test_the_wake_after_a_disable_leaves_the_tenant_at_zero(monkeypatch) -> None:
    fake = _asleep("adp", "beta")
    _registry(monkeypatch, _record("adp", "disabled"), _record("beta"))

    exit_code = _main(
        monkeypatch, fake, {}, ["scale-up", "tenant-workers", "tenant-adp/activity-worker"]
    )

    assert exit_code == 0
    assert _replicas(fake) == {"tenant-adp/activity-worker": 0, "tenant-beta/activity-worker": 2}


def _unreadable_registry(monkeypatch) -> None:
    def refuse(inputs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "ListObjectsV2")

    monkeypatch.setattr(eks_deploy_task, "registry_store", refuse)


def test_a_wake_without_the_registry_restores_the_recorded_deployments_and_alerts(
    monkeypatch, capsys
) -> None:
    fake = _asleep("adp", "gamma")
    fake.objects[("deployment", "tenant-gamma", "activity-worker")]["metadata"]["annotations"] = {}
    _unreadable_registry(monkeypatch)

    exit_code = _main(monkeypatch, fake, {}, ["scale-up", "tenant-workers"])

    assert exit_code == 0
    assert _replicas(fake) == {"tenant-adp/activity-worker": 2, "tenant-gamma/activity-worker": 0}
    alert = capsys.readouterr().err
    assert "ALERT the tenant registry could not be read" in alert
    assert "(adp, gamma)" in alert and "AccessDenied" in alert


def test_a_sleep_without_the_registry_sleeps_the_cluster_tenants_and_alerts(
    monkeypatch, capsys
) -> None:
    fake = _deployments({"tenant-gamma/activity-worker": 2})
    deployment = fake.objects[("deployment", "tenant-gamma", "activity-worker")]
    deployment["metadata"]["labels"] = {"agentic-dev-platform/tenant": "gamma"}
    _unreadable_registry(monkeypatch)

    exit_code = _main(monkeypatch, fake, {}, ["scale-down", "tenant-workers"])

    assert exit_code == 0
    assert _replicas(fake) == {"tenant-gamma/activity-worker": 0}
    assert "ALERT the tenant registry could not be read" in capsys.readouterr().err


def test_a_deploy_without_the_registry_stops_before_any_change(monkeypatch, capsys) -> None:
    fake = _FakeKube()
    _unreadable_registry(monkeypatch)

    exit_code = _main(monkeypatch, fake, {}, ["deploy"])

    assert exit_code == 1
    assert "deploy stops before any change" in capsys.readouterr().err
    assert fake.made("patch") == [] and fake.made("request") == []


def _mounting(namespace: str, name: str, *arns: str) -> list[dict]:
    """A Deployment and the secret provider of the same name that mounts the ARNs."""
    return [
        {
            "kind": "SecretProviderClass",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {"parameters": {"objects": json.dumps([{"objectName": arn} for arn in arns])}},
        },
        {
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [{"csi": {"volumeAttributes": {"secretProviderClass": name}}}]
                    }
                }
            },
        },
    ]


TOKEN_ARN = (
    "arn:aws:secretsmanager:us-east-1:1:secret:agentic/tenants/{}/repo-intelligence-token-Ab12Cd"
)
GITHUB_ARN = "arn:aws:secretsmanager:us-east-1:1:secret:agentic/tenants/{}/github-token-Xy34Zw"


def _tenant_providers(*tenants: str) -> _FakeKube:
    return _FakeKube(
        *(
            document
            for tenant in tenants
            for document in (
                *_mounting(
                    f"tenant-{tenant}",
                    "activity-worker",
                    TOKEN_ARN.format(tenant),
                    GITHUB_ARN.format(tenant),
                ),
                *_mounting(f"tenant-{tenant}", "mcp-gateway", TOKEN_ARN.format(tenant)),
                *_mounting(f"tenant-{tenant}-review", "review-worker", "arn:review"),
            )
        )
    )


@pytest.mark.parametrize(
    "secret",
    [
        "agentic/tenants/adp/repo-intelligence-token",
        TOKEN_ARN.format("adp"),
    ],
)
def test_a_tenant_secret_restarts_each_deployment_of_its_tenant_that_mounts_it(
    kube, monkeypatch, secret
) -> None:
    cluster = _tenant_providers("adp", "beta")
    _use(monkeypatch, cluster)

    eks_deploy_task.restart([secret], {"tenants": [{"name": "adp"}, {"name": "beta"}]})

    assert cluster.made("restart") == [("tenant-adp/activity-worker",), ("tenant-adp/mcp-gateway",)]


def test_a_disabled_tenants_secret_restarts_nothing(monkeypatch) -> None:
    cluster = _tenant_providers("adp")
    _use(monkeypatch, cluster)

    eks_deploy_task.restart(
        ["agentic/tenants/adp/github-token", "tenant-workers"],
        {"tenants": [{"name": "adp", "state": "disabled"}]},
    )

    assert cluster.made("restart") == []


def _sandbox(cluster: _FakeKube, plural: str, name: str, **spec: Any) -> None:
    cluster.objects[(plural, "tenant-adp-sandbox", name)] = {
        "metadata": {"name": name, "namespace": "tenant-adp-sandbox"},
        "spec": spec,
    }


def _disabled_inputs(build: str) -> dict:
    return {
        "tenants": [{"name": "adp", "state": "disabled"}],
        "images": {"platform": _image(build)},
    }


def test_a_disabled_tenants_deploy_holds_it_at_zero_and_stops_its_sandboxes(monkeypatch) -> None:
    current = _worker("tenant-adp", "activity-worker", "b2")
    gateway = _worker("tenant-adp", "mcp-gateway", "b2", slot=None)
    for asleep in (current, gateway):
        asleep["spec"]["replicas"] = 0
        asleep["metadata"]["annotations"][eks_deploy_task.REPLICAS_ANNOTATION] = "1"
    cluster = _Cluster(
        current, gateway, _worker("tenant-adp", "activity-worker", "b1", slot="drain")
    )
    _sandbox(cluster, "sandboxwarmpools", "openhands", replicas=1)
    _sandbox(cluster, "sandboxclaims", "run-adp-1", warmPool="openhands")
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})
    rendered = copy.deepcopy(current)
    del rendered["metadata"]["annotations"][eks_deploy_task.REPLICAS_ANNOTATION]

    _deploy_slots(monkeypatch, cluster, "b2", [rendered], inputs=_disabled_inputs("b2"))

    for name in ("activity-worker", "activity-worker-drain", "mcp-gateway"):
        deployment = cluster.deployments[f"tenant-adp/{name}"]
        assert deployment["spec"]["replicas"] == 0
        assert eks_deploy_task.REPLICAS_ANNOTATION not in deployment["metadata"]["annotations"]
    pool = cluster.objects[("sandboxwarmpools", "tenant-adp-sandbox", "openhands")]
    assert pool["spec"]["replicas"] == 0
    assert ("sandboxclaims", "tenant-adp-sandbox", "run-adp-1") not in cluster.objects


def test_a_disabled_tenants_new_drain_slot_starts_at_zero(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    applied: list[int] = []
    serve = cluster.__call__

    def record(args, *, stdin=None, **kwargs):
        applied.extend(
            item["spec"]["replicas"]
            for item in json.loads(stdin or "")["items"]
            if item["metadata"]["name"].endswith("-drain")
        )
        return serve(args, stdin=stdin, **kwargs)

    _pinned(monkeypatch, {"b1": ["run-adp-1"]})
    rendered = _worker("tenant-adp", "activity-worker", "b2")
    rendered["spec"]["replicas"] = 0

    _deploy_slots(monkeypatch, cluster, "b2", [rendered], inputs=_disabled_inputs("b2"), run=record)

    assert applied == [0]


def test_a_claim_replacement_leaves_a_disabled_tenants_drain_at_zero(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp-review", "review-worker", "b2"),
        _worker("tenant-adp-review", "review-worker", "b1", slot="drain"),
    )
    cluster.add(_review_claim(["ReadOnlyMany"]))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(
        monkeypatch,
        cluster,
        "b2",
        [_review_claim(["ReadWriteMany"]), _worker("tenant-adp-review", "review-worker", "b2")],
        inputs=_disabled_inputs("b2"),
    )

    drain = "tenant-adp-review/review-worker-drain"
    assert not [
        call
        for call in cluster.made("patch")
        if f"{call[1]}/{call[2]}" == drain and call[3]["spec"]["replicas"]
    ]


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
        self.sleeps = 0

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += timedelta(seconds=seconds)


def _held_lease(kube: _FakeKube, holder: str, renewed: datetime) -> None:
    kube.objects[("leases", "agentic-dev-platform", "eks-deploy")] = {
        "metadata": {"name": "eks-deploy", "resourceVersion": "7"},
        "spec": {
            "holderIdentity": holder,
            "leaseDurationSeconds": eks_deploy_task.LEASE_SECONDS,
            "renewTime": renewed.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        },
    }


def _lease_holder(kube: _FakeKube) -> str | None:
    lease = kube.objects.get(("leases", "agentic-dev-platform", "eks-deploy"))
    return None if lease is None else lease["spec"]["holderIdentity"]


def test_a_second_deploy_waits_for_the_lease_holder_to_release_it(kube, monkeypatch) -> None:
    clock = _Clock()
    _held_lease(kube, "task-1", clock.now)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.sleeps == 3:
            kube.objects.pop(("leases", "agentic-dev-platform", "eks-deploy"))

    eks_deploy_task.DeployLease("task-2", now=clock, sleep=sleep).acquire()

    assert clock.sleeps == 3
    assert _lease_holder(kube) == "task-2"


def test_a_lease_past_its_duration_is_taken_over(kube, capsys) -> None:
    clock = _Clock()
    _held_lease(kube, "task-1", clock.now - timedelta(seconds=eks_deploy_task.LEASE_SECONDS + 1))

    eks_deploy_task.DeployLease("task-2", now=clock, sleep=clock.sleep).acquire()

    assert clock.sleeps == 0
    assert _lease_holder(kube) == "task-2"
    assert "taking over the eks-deploy Lease, which task-1 let expire" in capsys.readouterr().out


def test_a_lease_held_past_the_wait_stops_the_deploy(kube) -> None:
    clock = _Clock()
    lease = eks_deploy_task.DeployLease("task-2", now=clock, wait_seconds=60)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        _held_lease(kube, "task-1", clock.now)

    lease._sleep = sleep
    _held_lease(kube, "task-1", clock.now)

    with pytest.raises(eks_deploy_task.DeployError, match="task-1 has held the eks-deploy Lease"):
        lease.acquire()
    assert _lease_holder(kube) == "task-1"


def test_the_deploy_holds_the_lease_from_the_release_check_until_it_ends(kube, monkeypatch) -> None:
    held: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        eks_deploy_task,
        "check_release",
        lambda inputs, **_: held.append(("check", _lease_holder(kube))) or "none",
    )
    monkeypatch.setattr(
        eks_deploy_task,
        "deploy",
        lambda inputs, omit, floor: held.append(("deploy", _lease_holder(kube))),
    )
    monkeypatch.setattr(eks_deploy_task, "tenant_omissions", lambda inputs: [])

    assert _main(monkeypatch, kube, {}, ["deploy"]) == 0

    assert [step for step, _ in held] == ["check", "deploy"]
    assert all(holder for _, holder in held)
    assert _lease_holder(kube) is None


def test_the_deploy_leaves_out_each_tenant_secret_without_a_value(
    kube, monkeypatch, capsys
) -> None:
    omitted: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "check_release", lambda inputs, **_: "none")
    monkeypatch.setattr(
        eks_deploy_task, "deploy", lambda inputs, omit, floor: omitted.append(list(omit))
    )
    secrets = _FakeSecrets({"arn:gh": True, "arn:review": False, "arn:gamma-gh": False})
    monkeypatch.setattr(eks_deploy_task, "secrets_client", lambda inputs: secrets)
    _registry(
        monkeypatch,
        _record("adp", secrets={"github_token": "arn:gh", "review_signing_key": "arn:review"}),
        _record("gamma", secrets={"github_token": "arn:gamma-gh"}),
    )

    exit_code = _main(monkeypatch, kube, {}, ["deploy", "--omit-secret", "jira_pat"])

    assert exit_code == 0
    assert omitted == [["jira_pat", "adp:review_signing_key", "gamma:github_token"]]
    out = capsys.readouterr().out
    assert "review worker of adp refuses to start" in out
    assert "trust root under tenant adp" in out
    assert "gamma:github_token has no value, so the pods that mount it start without it" in out


def test_the_deploy_leaves_out_each_platform_secret_without_a_value(
    kube, monkeypatch, capsys
) -> None:
    omitted: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "check_release", lambda inputs, **_: "none")
    monkeypatch.setattr(
        eks_deploy_task, "deploy", lambda inputs, omit, floor: omitted.append(list(omit))
    )
    monkeypatch.setattr(
        eks_deploy_task, "mounted_secret_keys", lambda: ["registry_token", "temporal_ca"]
    )
    secrets = _FakeSecrets({"arn:registry": False, "arn:ca": True})
    monkeypatch.setattr(eks_deploy_task, "secrets_client", lambda inputs: secrets)
    inputs = {"secrets": {"registry_token": "arn:registry", "temporal_ca": "arn:ca"}}

    assert _main(monkeypatch, kube, inputs, ["deploy"]) == 0

    assert omitted == [["registry_token"]]
    assert "registry_token has no value, so the pods" in capsys.readouterr().out


def _tenant_objects(kube: _FakeKube, tenant: str) -> None:
    for namespace in (f"tenant-{tenant}", f"tenant-{tenant}-review", f"tenant-{tenant}-sandbox"):
        kube.add({"kind": "Namespace", "metadata": {"name": namespace}})
    for volume in (f"tenant-{tenant}-workspace", f"tenant-{tenant}-review-workspace"):
        kube.add(
            {
                "kind": "PersistentVolume",
                "metadata": {"name": volume, "labels": {"agentic-dev-platform/tenant": tenant}},
            }
        )


def test_teardown_deletes_a_removed_tenants_namespaces_and_volumes_only(kube, monkeypatch) -> None:
    _tenant_objects(kube, "adp")
    _tenant_objects(kube, "beta")
    _registry(monkeypatch, _record("adp", "removed"), _record("beta"))

    assert _main(monkeypatch, kube, {}, ["teardown-tenant", "adp"]) == 0

    assert sorted(
        name for kind, _, name in kube.objects if kind in ("namespace", "persistentvolume")
    ) == [
        "tenant-beta",
        "tenant-beta-review",
        "tenant-beta-review-workspace",
        "tenant-beta-sandbox",
        "tenant-beta-workspace",
    ]
    assert _lease_holder(kube) is None


@pytest.mark.parametrize("state", ["active", "disabled"])
def test_teardown_refuses_a_tenant_the_registry_still_lists(
    kube, monkeypatch, capsys, state
) -> None:
    _tenant_objects(kube, "adp")
    _registry(monkeypatch, _record("adp", state))

    assert _main(monkeypatch, kube, {}, ["teardown-tenant", "adp"]) == 1

    assert f"tenant adp is {state} in the tenant list" in capsys.readouterr().err
    assert kube.made("delete") == []


def test_the_deploy_publishes_each_registry_gateway_host_and_none_of_a_removed_tenant(
    monkeypatch,
) -> None:
    route53 = _FakeRoute53()
    session = _FakeSession(
        {
            "acm": _FakeAcm("*.mcp.example.internal", []),
            "secretsmanager": _FakeSecrets({}),
            "s3": _RegistryS3(
                _record("adp"), _record("beta", "removed"), _record("gamma", "disabled")
            ),
            "ecs": _FakeEcs(0),
            "logs": _FakeLogs(),
            "elbv2": _FakeElb(
                [_balancer("group")],
                {"arn:lb/group": _stack("agentic-dev-platform-mcp-gateway")},
            ),
            "route53": route53,
        }
    )

    assert eks_deploy.deploy(session, _eks(), ["deploy"]) == 0

    names = [change["ResourceRecordSet"]["Name"] for change in route53.changes[0]["Changes"]]
    assert names == ["mcp-adp.mcp.example.internal", "mcp-gamma.mcp.example.internal"]


def test_the_host_leaves_every_secret_check_to_the_task() -> None:
    ecs = _FakeEcs(0)
    session = _FakeSession(
        {
            "secretsmanager": _FakeSecrets({"arn:gh": False}),
            "s3": _RegistryS3(_record("adp", secrets={"jira_pat": "arn:unset"})),
            "ecs": ecs,
            "logs": _FakeLogs(),
        }
    )
    eks = {**_eks(), "mcp_gateway_zone_id": None, "secret_arns": {"github_token": "arn:gh"}}

    assert eks_deploy.deploy(session, eks, ["deploy"]) == 0

    [override] = ecs.started["overrides"]["containerOverrides"]
    assert override["command"] == ["deploy"]


class _ZoneRecords(_FakeRoute53):
    def __init__(self, *names: str) -> None:
        super().__init__()
        self.records = [
            {
                "Name": f"{name}.",
                "Type": "A",
                "AliasTarget": {"HostedZoneId": "Z35", "DNSName": f"lb-{name}"},
            }
            for name in sorted(names)
        ]

    def list_resource_record_sets(self, HostedZoneId, StartRecordName, StartRecordType, MaxItems):  # noqa: N803
        later = [r for r in self.records if r["Name"].rstrip(".") >= StartRecordName]
        return {"ResourceRecordSets": later[: int(MaxItems)]}


def test_teardown_runs_the_task_then_deletes_only_the_removed_tenants_gateway_record() -> None:
    route53 = _ZoneRecords("mcp-adp.mcp.example.internal", "mcp-beta.mcp.example.internal")
    ecs = _FakeEcs(0)
    session = _FakeSession(
        {
            "s3": _RegistryS3(_record("adp", "removed")),
            "ecs": ecs,
            "logs": _FakeLogs(),
            "route53": route53,
        }
    )
    assert eks_deploy.deploy(session, _eks(), ["teardown-tenant", "adp"]) == 0

    [override] = ecs.started["overrides"]["containerOverrides"]
    assert override["command"] == ["teardown-tenant", "adp"]
    assert session.order.index("ecs") < session.order.index("route53")
    [change] = route53.changes[0]["Changes"]
    assert change["Action"] == "DELETE"
    assert change["ResourceRecordSet"] == route53.records[0]


def test_teardown_of_a_failed_task_deletes_no_record() -> None:
    route53 = _ZoneRecords("mcp-adp.mcp.example.internal")
    session = _FakeSession(
        {
            "s3": _RegistryS3(_record("adp", "removed")),
            "ecs": _FakeEcs(1),
            "logs": _FakeLogs(),
            "route53": route53,
        }
    )

    with pytest.raises(eks_deploy.DeployError, match="exited with 1"):
        eks_deploy.deploy(session, _eks(), ["teardown-tenant", "adp"])
    assert route53.changes == []


def test_the_release_checks_grant_token_reviews_and_run_the_rendered_cronjob(monkeypatch) -> None:
    applied: list[list[dict]] = []
    monkeypatch.setattr(eks_deploy_task, "apply", applied.append)
    grants = [
        {"kind": kind, "metadata": {"name": eks_deploy_task.REVIEWER_GRANT}}
        for kind in ("ClusterRole", "ClusterRoleBinding")
    ]
    cronjob = {
        "kind": "CronJob",
        "metadata": {"name": "deployment-validate", "namespace": "agentic-dev-platform"},
    }
    other = {"kind": "ClusterRole", "metadata": {"name": "something-else"}}

    template = PREPARE_RELEASE_CHECKS([other, *grants, cronjob])

    assert template is cronjob
    assert applied == [grants]


class _StreamLogs:
    exceptions = SimpleNamespace(ResourceNotFoundException=KeyError)

    def __init__(self, pages: list[list[str]]) -> None:
        self.pages = pages

    def get_log_events(self, **request: Any) -> dict[str, Any]:
        assert request["logStreamName"] == "eks-deployer/eks-deployer/t1"
        index = int(request.get("nextToken", "0"))
        events = self.pages[index] if index < len(self.pages) else []
        return {
            "events": [{"message": line} for line in events],
            "nextForwardToken": str(min(index + 1, len(self.pages))),
        }


def test_the_deployer_log_is_read_by_stream_until_the_token_repeats(capsys) -> None:
    logs = _StreamLogs([["first", "second"], ["third"]])

    eks_deploy.print_log(logs, "/aws/ecs/eks-deployer", "eks-deployer/eks-deployer/t1")

    assert capsys.readouterr().out.splitlines() == ["first", "second", "third"]
