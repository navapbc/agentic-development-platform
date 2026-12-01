"""inv eks-deploy runs the eks-deployer task, and the task deploys from inside the VPC."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts import eks_deploy, eks_deploy_task
from scripts.validation_job import JobResult


def _release_jobs(monkeypatch, results: dict[tuple[str, str], tuple[int, str]]):
    """Answer each release Job by its entry and whether it runs the new image."""
    jobs: list[tuple[str, list[str], str]] = []

    def release_job(args, *, entry, image=""):
        jobs.append((entry, list(args), image))
        default = (0, "[release-floor] floor none" if entry == eks_deploy_task.FLOOR_ENTRY else "")
        code, report = results.get((entry, "new" if image else "old"), default)
        return JobResult(code == 0, code, report)

    monkeypatch.setattr(eks_deploy_task, "release_job", release_job)
    return jobs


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
    assert user["command"] == eks_deploy_task.AUTHENTICATOR
    assert user["args"] == ["token", "-i", "agentic-platform-eks"]
    assert "token" not in config["users"][0]["user"]


def test_restart_rolls_each_named_deployment(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: calls.append(args) or "")

    eks_deploy_task.restart(["tenant-workers", "inbound-webhook"], {"tenants": [{"name": "adp"}]})

    calls = [c for c in calls if c[3] == "rollout"]
    assert [c[1:6] for c in calls[:2]] == [
        ["-n", "tenant-adp", "rollout", "restart", "deployment/activity-worker"],
        ["-n", "agentic-dev-platform", "rollout", "restart", "deployment/inbound-webhook"],
    ]
    assert [c[1:3] + c[5:6] for c in calls[2:]] == [
        ["-n", "tenant-adp", "deployment/activity-worker"],
        ["-n", "agentic-dev-platform", "deployment/inbound-webhook"],
    ]


def _graced(namespace: str, name: str, seconds: int) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"template": {"spec": {"terminationGracePeriodSeconds": seconds}}},
    }


def test_a_rollout_waits_through_the_termination_grace_of_the_pods_it_replaces(
    monkeypatch,
) -> None:
    calls: list[list[str]] = []
    live = {("tenant-adp", "activity-worker"): _graced("tenant-adp", "activity-worker", 2460)}

    def run(args, **_):
        calls.append(args)
        deployment = live.get((args[2], args[5])) if args[3:5] == ["get", "deployment"] else None
        return json.dumps(deployment) if deployment else ""

    monkeypatch.setattr(eks_deploy_task, "run", run)

    eks_deploy_task.restart(["tenant-workers", "inbound-webhook"], {"tenants": [{"name": "adp"}]})

    statuses = {c[5]: c[6] for c in calls if c[3:5] == ["rollout", "status"]}
    assert statuses == {
        "deployment/activity-worker": "--timeout=3060s",
        "deployment/inbound-webhook": "--timeout=630s",
    }


def _review_claim(access_modes: list[str]) -> dict:
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "workspaces", "namespace": "tenant-adp-review"},
        "spec": {"accessModes": access_modes, "volumeName": "tenant-adp-review-workspace"},
    }


def _live_claims(monkeypatch, live: dict) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(args, **_):
        calls.append(args)
        return json.dumps(live) if args[3:5] == ["get", "pvc"] else ""

    monkeypatch.setattr(eks_deploy_task, "run", run)
    return calls


def test_a_claim_whose_access_modes_changed_is_deleted_with_its_volume(monkeypatch) -> None:
    calls = _live_claims(monkeypatch, _review_claim(["ReadOnlyMany"]))

    eks_deploy_task.replace_changed_claims([_review_claim(["ReadWriteMany"])])

    assert [c[1:] for c in calls[1:] if c[3:5] != ["get", "deployment"]] == [
        ["-n", "tenant-adp-review", "scale", "deployment", "--all", "--replicas=0"],
        ["-n", "tenant-adp-review", "delete", "pvc", "workspaces", "--wait=true", "--timeout=300s"],
        [
            "delete",
            "pv",
            "tenant-adp-review-workspace",
            "--ignore-not-found",
            "--wait=true",
            "--timeout=300s",
        ],
    ]


def test_a_claim_waits_for_its_pods_to_finish_their_activities_before_it_is_deleted(
    monkeypatch,
) -> None:
    calls = _live_claims(monkeypatch, _review_claim(["ReadOnlyMany"]))

    eks_deploy_task.replace_changed_claims(
        [_review_claim(["ReadWriteMany"]), _graced("tenant-adp-review", "review-worker", 2460)]
    )

    deletes = [c for c in calls if c[3:4] == ["delete"] or c[1:2] == ["delete"]]
    assert [c[-1] for c in deletes] == ["--timeout=2760s", "--timeout=2760s"]


def test_a_claim_with_unchanged_access_modes_is_kept(monkeypatch) -> None:
    calls = _live_claims(monkeypatch, _review_claim(["ReadWriteMany"]))

    eks_deploy_task.replace_changed_claims([_review_claim(["ReadWriteMany"])])

    assert len(calls) == 1


def test_diagnose_prints_the_logs_of_each_pod_that_is_not_ready(monkeypatch, capsys) -> None:
    pods = {
        "items": [
            {
                "metadata": {"name": "worker-old"},
                "status": {"containerStatuses": [{"ready": True, "restartCount": 0}]},
            },
            {
                "metadata": {"name": "worker-new"},
                "status": {"containerStatuses": [{"ready": False, "restartCount": 6}]},
            },
        ]
    }
    calls: list[list[str]] = []

    def run(args, **_):
        calls.append(args)
        return json.dumps(pods) if args[-2:] == ["-o", "json"] else ""

    monkeypatch.setattr(eks_deploy_task, "run", run)

    eks_deploy_task.diagnose("activity-worker", "tenant-beta")

    logs = [c[3:] for c in calls if c[3] == "logs"]
    assert logs == [
        ["logs", "pod/worker-new", "--all-containers", "--tail=60"],
        ["logs", "pod/worker-new", "--all-containers", "--tail=60", "--previous"],
    ]


def test_restarting_the_gateway_rolls_every_tenant_gateway(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: calls.append(args) or "")

    eks_deploy_task.restart(["mcp-gateway"], {"tenants": [{"name": "adp"}, {"name": "beta"}]})

    assert [c[1:6] for c in calls[:2]] == [
        ["-n", "tenant-adp", "rollout", "restart", "deployment/mcp-gateway"],
        ["-n", "tenant-beta", "rollout", "restart", "deployment/mcp-gateway"],
    ]
    assert not [c for c in calls if "agentic-dev-platform" in c]


def test_restarting_the_review_workers_rolls_each_tenants_review_worker(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: calls.append(args) or "")

    eks_deploy_task.restart(
        ["tenant-review-workers"], {"tenants": [{"name": "adp"}, {"name": "beta"}]}
    )

    calls = [c for c in calls if c[3] == "rollout"]
    assert [c[1:6] for c in calls[:2]] == [
        ["-n", "tenant-adp-review", "rollout", "restart", "deployment/review-worker"],
        ["-n", "tenant-beta-review", "rollout", "restart", "deployment/review-worker"],
    ]
    assert not [c for c in calls if "agentic-dev-platform" in c]


def test_the_platform_gateway_is_retired(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: calls.append(args) or "")

    eks_deploy_task.delete_retired()

    deleted = [c[1:6] for c in calls]
    for kind in ("deployment", "service", "ingress", "secretproviderclass", "serviceaccount"):
        assert ["-n", "agentic-dev-platform", "delete", kind, "mcp-gateway"] in deleted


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
    monkeypatch.setattr(eks_deploy_task, "install_controller", lambda inputs: None)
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


def test_the_deploy_ends_with_the_validation_of_every_tenant(monkeypatch) -> None:
    steps: list[str] = []
    monkeypatch.setattr(
        "scripts.validation_job.report_after_rollout",
        lambda kubectl, namespace: steps.append(f"{kubectl[0]} {namespace}") or False,
    )

    rolled = _deploy_without_a_cluster(
        monkeypatch,
        {"tenant-adp": "adp.elb.example", "tenant-beta": "beta.elb.example"},
        validate=eks_deploy_task.validate,
    )

    assert rolled and steps == [f"{eks_deploy_task.KUBECTL} agentic-dev-platform"]


def test_a_gateway_load_balancer_that_never_appears_fails_the_deploy(monkeypatch) -> None:
    with pytest.raises(eks_deploy_task.DeployError, match="beta mcp-gateway load balancer"):
        _deploy_without_a_cluster(monkeypatch, {"tenant-adp": "adp.elb.example", "tenant-beta": ""})


def test_the_retired_objects_are_deleted_when_present(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(eks_deploy_task, "run", lambda args, **_: calls.append(args) or "")

    eks_deploy_task.delete_retired()

    assert ["delete", "namespace", "agent-sandbox", "--ignore-not-found", "--wait=false"] in [
        c[1:] for c in calls
    ]
    assert all("--ignore-not-found" in c for c in calls)
    assert ["-n", "agentic-dev-platform", "delete", "deployment", "activity-worker"] in [
        c[1:6] for c in calls
    ]


def test_the_mounted_secrets_cover_every_provider_object() -> None:
    keys = eks_deploy.mounted_secret_keys()

    assert "database_platform_app" in keys
    assert "temporal_ca" in keys
    assert "mcp_gateway_token" in keys


def test_a_key_every_tenant_holds_needs_no_platform_secret() -> None:
    tenants = [
        {"name": "adp", "secrets": {"mcp_gateway_token": "arn:adp", "github_token": "arn:a"}},
        {"name": "beta", "secrets": {"mcp_gateway_token": "arn:beta"}},
    ]
    mounted = ["github_token", "jira_pat", "mcp_gateway_token"]

    keys = eks_deploy.platform_mounted_keys(mounted, {"github_token": "arn:gh"}, tenants)

    assert keys == ["github_token", "jira_pat"]


def test_a_key_one_tenant_lacks_still_needs_a_platform_secret() -> None:
    tenants = [
        {"name": "adp", "secrets": {"mcp_gateway_token": "arn:adp"}},
        {"name": "beta", "secrets": {}},
    ]

    keys = eks_deploy.platform_mounted_keys(["mcp_gateway_token"], {}, tenants)

    assert keys == ["mcp_gateway_token"]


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

    assert eks_deploy.unset_secrets(list(arns), arns, secrets) == ["github_token"]


def test_tenant_secrets_without_a_current_value_are_named_by_tenant() -> None:
    tenants = [{"name": "adp", "secrets": {"github_token": "arn:gh", "jira_pat": "arn:pat"}}]
    secrets = _FakeSecrets({"arn:gh": True, "arn:pat": False})

    assert eks_deploy.unset_tenant_secrets(tenants, secrets) == ["adp:jira_pat"]


def test_an_unset_review_signing_key_names_the_review_worker_that_cannot_start() -> None:
    tenants = [
        {"name": name, "secrets": {"review_signing_key": f"arn:{name}-review"}}
        for name in ("adp", "beta")
    ]
    secrets = _FakeSecrets({"arn:adp-review": True, "arn:beta-review": False})
    mounted = eks_deploy.mounted_secret_keys()

    assert "review_signing_key" in mounted
    assert "review_signing_key" not in eks_deploy.platform_mounted_keys(mounted, {}, tenants)
    assert eks_deploy.unset_tenant_secrets(tenants, secrets) == ["beta:review_signing_key"]
    message = eks_deploy.unset_message("beta:review_signing_key")
    assert "review worker of beta refuses to start" in message
    assert "trust root under tenant beta" in message
    assert "start without it" in eks_deploy.unset_message("beta:jira_pat")


def test_a_secret_without_an_arn_is_an_error() -> None:
    with pytest.raises(eks_deploy.DeployError, match="no secret for github_token"):
        eks_deploy.unset_secrets(["github_token"], {}, _FakeSecrets({}))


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

    def get_paginator(self, name):
        logs = self

        class _Pages:
            def paginate(self, logGroupName, logStreamNames):  # noqa: N803
                logs.streams += logStreamNames
                yield {"events": [{"message": "[eks-deployer] deployment/litellm is rolled out"}]}

        return _Pages()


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


def test_the_objects_kubectl_prints_one_after_another_are_all_read() -> None:
    text = (
        '{"kind": "Namespace", "metadata": {"name": "a"}}\n'
        '{\n  "kind": "List",\n  "items": [{"kind": "ConfigMap"}]\n}\n'
    )

    assert [o["kind"] for o in eks_deploy_task.json_objects(text)] == ["Namespace", "ConfigMap"]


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


def _stack(namespace: str, cluster: str = "platform-eks") -> dict[str, str]:
    return {"elbv2.k8s.aws/cluster": cluster, "ingress.k8s.aws/stack": f"{namespace}/mcp-gateway"}


def test_each_gateway_load_balancer_is_found_by_its_ingress_tags() -> None:
    elb = _FakeElb(
        [
            _balancer("adp"),
            _balancer("beta"),
            _balancer("other-cluster"),
            _balancer("webhook"),
            _balancer("other-vpc", vpc="vpc-2"),
        ],
        {
            "arn:lb/adp": _stack("tenant-adp"),
            "arn:lb/beta": _stack("tenant-beta"),
            "arn:lb/other-cluster": _stack("tenant-adp", cluster="other"),
            "arn:lb/webhook": {
                "elbv2.k8s.aws/cluster": "platform-eks",
                "ingress.k8s.aws/stack": "agentic-dev-platform/inbound-webhook",
            },
            "arn:lb/other-vpc": _stack("tenant-beta"),
        },
    )

    found = eks_deploy.gateway_load_balancers(elb, "platform-eks", "vpc-1", ["adp", "beta"])

    assert {tenant: b["LoadBalancerArn"] for tenant, b in found.items()} == {
        "adp": "arn:lb/adp",
        "beta": "arn:lb/beta",
    }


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
        return self.clients[name]


def _eks() -> dict:
    return {
        "deployer": DEPLOYER,
        "cluster_name": "platform-eks",
        "vpc_id": "vpc-1",
        "secret_arns": {},
        "tenants": [],
        "mcp_gateway_certificate_arn": "arn:cert",
        "mcp_gateway_zone_id": "Z0MCP",
        "mcp_gateway_hosts": HOSTS,
        "environment_config": {"platform-escalation.yaml": "config_version: 1\n"},
    }


def test_the_deploy_checks_the_certificate_then_names_each_gateway(monkeypatch) -> None:
    monkeypatch.setattr(eks_deploy, "mounted_secret_keys", lambda: [])
    route53 = _FakeRoute53()
    session = _FakeSession(
        {
            "acm": _FakeAcm("*.mcp.example.internal", []),
            "secretsmanager": _FakeSecrets({}),
            "ecs": _FakeEcs(0),
            "logs": _FakeLogs(),
            "elbv2": _FakeElb(
                [_balancer("adp"), _balancer("beta")],
                {"arn:lb/adp": _stack("tenant-adp"), "arn:lb/beta": _stack("tenant-beta")},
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
    session = _FakeSession({"acm": _FakeAcm("*.us-east-1.elb.amazonaws.com", []), "ecs": ecs})

    with pytest.raises(eks_deploy.DeployError, match="MCP gateway certificate"):
        eks_deploy.deploy(session, _eks(), ["deploy"])
    assert ecs.started == {}


def test_an_environment_config_without_platform_escalation_stops_the_deploy_before_the_task():
    ecs = _FakeEcs(0)
    session = _FakeSession({"acm": _FakeAcm("*.mcp.example.internal", []), "ecs": ecs})
    eks = {**_eks(), "environment_config": {}}

    with pytest.raises(eks_deploy.DeployError, match="platform-escalation.yaml.example"):
        eks_deploy.deploy(session, eks, ["deploy"])
    assert ecs.started == {}


def test_a_restart_leaves_the_gateway_names_alone() -> None:
    session = _FakeSession({"ecs": _FakeEcs(0), "logs": _FakeLogs()})

    assert eks_deploy.deploy(session, _eks(), ["restart", "mcp-gateway"]) == 0
    assert session.order == ["ecs", "logs"]


class _Kubectl:
    """Deployments and pods keyed by `namespace/name`, served to the kubectl calls of the task."""

    def __init__(self, replicas: dict[str, int], pods: dict[str, list[str]] | None = None) -> None:
        self.deployments = {
            target: {
                "metadata": {"annotations": {}},
                "spec": {"replicas": count, "selector": {"matchLabels": {"app": target}}},
            }
            for target, count in replicas.items()
        }
        self.pods = pods or {}
        self.rolled: list[str] = []

    def __call__(self, args: list[str], **_: object) -> str:
        namespace, verb = args[2], args[3]
        if verb == "get" and args[4] == "deployment":
            deployment = self.deployments.get(f"{namespace}/{args[5]}")
            return json.dumps(deployment) if deployment else ""
        if verb == "get" and args[4] == "pods":
            target = args[6].removeprefix("app=")
            items = [
                {"metadata": {"name": pod}, "status": {"phase": "Running"}}
                for pod in self.pods.get(target, [])
            ]
            return json.dumps({"items": items})
        if verb == "patch":
            deployment = self.deployments[f"{namespace}/{args[4].removeprefix('deployment/')}"]
            patch = json.loads(args[-1])
            annotations = deployment["metadata"]["annotations"]
            for key, value in patch["metadata"]["annotations"].items():
                if value is None:
                    annotations.pop(key, None)
                else:
                    annotations[key] = value
            deployment["spec"]["replicas"] = patch["spec"]["replicas"]
            return ""
        if verb == "rollout":
            self.rolled.append(f"{namespace}/{args[5].removeprefix('deployment/')}")
            return ""
        raise AssertionError(args)

    def replicas(self) -> dict[str, int]:
        return {target: d["spec"]["replicas"] for target, d in self.deployments.items()}

    def recorded(self) -> dict[str, str]:
        annotation = eks_deploy_task.REPLICAS_ANNOTATION
        return {
            target: d["metadata"]["annotations"][annotation]
            for target, d in self.deployments.items()
            if annotation in d["metadata"]["annotations"]
        }


TENANT = {"tenants": [{"name": "adp"}]}


def test_scale_down_records_each_running_deployment_and_keeps_an_earlier_record(
    monkeypatch,
) -> None:
    kubectl = _Kubectl({"tenant-adp/activity-worker": 2, "agentic-dev-platform/litellm": 0})
    kubectl.deployments["agentic-dev-platform/litellm"]["metadata"]["annotations"][
        eks_deploy_task.REPLICAS_ANNOTATION
    ] = "1"
    monkeypatch.setattr(eks_deploy_task, "run", kubectl)

    running = eks_deploy_task.scale_down(["tenant-workers", "litellm", "inbound-webhook"], TENANT)

    assert running == []
    assert kubectl.replicas() == {
        "tenant-adp/activity-worker": 0,
        "agentic-dev-platform/litellm": 0,
    }
    assert kubectl.recorded() == {
        "tenant-adp/activity-worker": "2",
        "agentic-dev-platform/litellm": "1",
    }


def test_scale_up_restores_only_the_recorded_deployments_and_forgets_the_record(
    monkeypatch,
) -> None:
    kubectl = _Kubectl({"tenant-adp/activity-worker": 0, "agentic-dev-platform/litellm": 0})
    kubectl.deployments["tenant-adp/activity-worker"]["metadata"]["annotations"][
        eks_deploy_task.REPLICAS_ANNOTATION
    ] = "2"
    monkeypatch.setattr(eks_deploy_task, "run", kubectl)

    eks_deploy_task.scale_up(["tenant-workers", "litellm"], TENANT)

    assert kubectl.replicas() == {
        "tenant-adp/activity-worker": 2,
        "agentic-dev-platform/litellm": 0,
    }
    assert kubectl.recorded() == {}
    assert kubectl.rolled == ["tenant-adp/activity-worker"]


def test_check_stopped_names_each_running_pod_and_fails(monkeypatch, capsys) -> None:
    kubectl = _Kubectl(
        {"tenant-adp/activity-worker": 0, "agentic-dev-platform/inbound-webhook": 0},
        pods={"agentic-dev-platform/inbound-webhook": ["inbound-webhook-7d9-abc"]},
    )
    monkeypatch.setattr(eks_deploy_task, "run", kubectl)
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

    def run_job(kubectl, namespace, args, *, entry):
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


class _Cluster:
    """Live Deployments and pods keyed by `namespace/name`, which records each change in order."""

    def __init__(self, *deployments: dict, pods: list[dict] | None = None) -> None:
        self.deployments = {
            f"{d['metadata']['namespace']}/{d['metadata']['name']}": d for d in deployments
        }
        self.pods = pods or []
        self.events: list[tuple[str, ...]] = []

    def __call__(self, args: list[str], *, stdin: str | None = None, **_: object) -> str:
        if args[1] == "apply":
            for item in json.loads(stdin or "")["items"]:
                if item["kind"] != "Deployment":
                    continue
                target = f"{item['metadata']['namespace']}/{item['metadata']['name']}"
                self.deployments[target] = item
                self.events.append(("apply", target, _build(item)))
            return ""
        namespace, verb = args[2], args[3]
        if verb == "get" and args[4] == "deployment":
            deployment = self.deployments.get(f"{namespace}/{args[5]}")
            return json.dumps(deployment) if deployment else ""
        if verb == "get" and args[4] == "pods":
            wanted = dict(pair.split("=", 1) for pair in args[6].split(","))
            items = [
                pod
                for pod in self.pods
                if pod["metadata"]["namespace"] == namespace
                and wanted.items() <= pod["metadata"]["labels"].items()
            ]
            return json.dumps({"items": items})
        if verb == "rollout":
            self.events.append((f"rollout {args[4]}", f"{namespace}/{args[5].split('/')[1]}"))
            return ""
        if verb == "delete" and args[4] == "deployment":
            self.deployments.pop(f"{namespace}/{args[5]}", None)
            self.events.append(("delete", f"{namespace}/{args[5]}"))
            return ""
        if verb == "scale":
            for target, deployment in self.deployments.items():
                if target.startswith(f"{namespace}/"):
                    deployment["spec"]["replicas"] = 0
            self.events.append(("scale to zero", namespace))
            return ""
        if verb == "patch":
            target = f"{namespace}/{args[4].removeprefix('deployment/')}"
            self.deployments[target]["spec"]["replicas"] = json.loads(args[-1])["spec"]["replicas"]
            return ""
        if verb == "get" and args[4] == "pvc":
            return json.dumps({"spec": {"accessModes": ["ReadOnlyMany"]}})
        if verb == "delete":
            return ""
        raise AssertionError(args)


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
) -> None:
    monkeypatch.setattr(eks_deploy_task, "run", cluster)
    monkeypatch.setattr(eks_deploy_task, "install_controller", lambda inputs: None)
    monkeypatch.setattr(eks_deploy_task, "overlay_documents", list)
    monkeypatch.setattr(eks_deploy_task, "render", lambda *_, **__: (rendered, []))
    monkeypatch.setattr(eks_deploy_task, "delete_retired", lambda: None)
    monkeypatch.setattr(eks_deploy_task, "report_unselected", lambda: [])
    monkeypatch.setattr(eks_deploy_task, "validate", lambda: None)
    eks_deploy_task.deploy(_slot_inputs(build, tenants), [])


def _changes(cluster: _Cluster) -> list[tuple[str, ...]]:
    return [event for event in cluster.events if event[0] != "rollout status"]


def test_a_deploy_keeps_the_pinned_build_in_a_drain_slot_before_the_current_slot_moves(
    monkeypatch,
) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(monkeypatch, cluster, "b2", [_worker("tenant-adp", "activity-worker", "b2")])

    assert cluster.events[:3] == [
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
    assert ("rollout status", "tenant-adp/activity-worker-drain") in cluster.events[3:]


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
        applied = any(event[0] == "apply" for event in cluster.events)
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

    assert ("apply", "tenant-adp/activity-worker-drain", "b2") not in cluster.events


def test_a_failed_late_pin_check_names_the_replaced_build_and_the_worker(monkeypatch) -> None:
    cluster = _Cluster(_worker("tenant-adp", "activity-worker", "b1"))
    calls: list[str] = []

    def check(build: str) -> list[str]:
        calls.append(build)
        if any(event[0] == "apply" for event in cluster.events):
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
    monkeypatch.setattr(eks_deploy_task, "run", cluster)
    monkeypatch.setattr(eks_deploy_task, "write_kubeconfig", lambda cluster, path: None)
    monkeypatch.setenv("DEPLOY_INPUTS", json.dumps({"cluster": {}, **_slot_inputs(build)}))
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
    assert cluster.events == []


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
    assert cluster.events == []
    assert "tenant-adp/activity-worker-drain" not in cluster.deployments


def test_a_claim_replacement_restores_the_drain_replicas(monkeypatch) -> None:
    claim = _review_claim(["ReadWriteMany"])
    cluster = _Cluster(
        _worker("tenant-adp-review", "review-worker", "b2"),
        _worker("tenant-adp-review", "review-worker", "b1", slot="drain"),
    )
    cluster.deployments["tenant-adp-review/review-worker-drain"]["spec"]["replicas"] = 2
    _pinned(monkeypatch, {"b1": ["run-adp-1"]})

    _deploy_slots(
        monkeypatch, cluster, "b2", [claim, _worker("tenant-adp-review", "review-worker", "b2")]
    )

    assert ("scale to zero", "tenant-adp-review") in cluster.events
    assert cluster.deployments["tenant-adp-review/review-worker-drain"]["spec"]["replicas"] == 2


def test_restarting_the_tenant_workers_rolls_both_slots_when_a_drain_exists(monkeypatch) -> None:
    cluster = _Cluster(
        _worker("tenant-adp", "activity-worker", "b2"),
        _worker("tenant-adp", "activity-worker", "b1", slot="drain"),
    )
    monkeypatch.setattr(eks_deploy_task, "run", cluster)

    eks_deploy_task.restart(["tenant-workers"], TENANT)

    assert [event for event in cluster.events if event[0] == "rollout restart"] == [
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
    monkeypatch.setattr(eks_deploy_task, "run", cluster)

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
def test_a_changed_scanner_image_restarts_the_kept_drain_slot(monkeypatch, live, restarted) -> None:
    commands: list[list[str]] = []

    def run(args, **kwargs):
        commands.append(list(args))
        if "configmap" in args:
            return json.dumps({"data": {"SEMGREP_IMAGE": live}})
        return ""

    monkeypatch.setattr(eks_deploy_task, "run", run)
    changed = eks_deploy_task.runner_images_changed([_runner_config("semgrep@sha256:new")])
    move = eks_deploy_task.SlotMove(
        "tenant-adp/activity-worker", None, "b3", "b2", False, True, None, "adp"
    )
    eks_deploy_task.restart_drains([move], changed)

    restarts = [c for c in commands if "restart" in c]
    assert bool(restarts) is restarted
    if restarted:
        assert restarts[0][-1] == "deployment/activity-worker-drain"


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
