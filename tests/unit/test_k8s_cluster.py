from __future__ import annotations

import base64
import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from scripts import k8s_cluster, k8s_render
from scripts.cluster_env import (
    compose_network,
    litellm_database_url,
    qualify_in_cluster_services,
    rewrite_address,
    rewrite_env,
)
from scripts.k8s_cluster import (
    apply,
    delete_retired,
    deployments,
    exec_argv,
    one_off_argv,
    removable,
    replace_moved_load_balancers,
)
from scripts.k8s_render import RenderInputs, render
from scripts.kube_api import KubeError
from scripts.tenant_render import RETIRED
from services import process
from services.integration.tenant_config import TENANT_ONLY_FILES
from services.repository_intelligence.tenant_tokens import derive_token
from tests.support import hermetic_settings, local_tenants

REPOSITORY = Path(__file__).resolve().parents[2]
TENANT_TEMPLATE = REPOSITORY / "config/local/tenants/tenant.example"

NETWORK = compose_network(
    {
        "services": {
            "postgres": {"ports": [{"target": 5432, "published": "5432"}]},
            "minio": {"ports": [{"target": 9000, "published": "9090"}]},
            "repo-intelligence": {"ports": [{"target": 8120, "published": "8120"}]},
            "temporal": {"ports": [{"target": 7233, "published": "7233"}]},
            "redis": {"ports": [{"target": 6379}]},
            "mailpit": {"ports": [{"target": 1025, "published": "1025"}]},
        }
    }
)

CLAIMS_REPOSITORIES = """config_version: 1
repositories:
  claims-web:
    backend: local
    path: /src/claims-web
"""
BETA_REPOSITORIES = """config_version: 1
repositories:
  beta-web:
    backend: local
    path: /src/beta-web
    profile: node-react
"""
ADP_TICKETS = """config_version: 1
backend:
  repo_root: /tenants/adp/rebar-tickets
store:
  bucket: rebar-tickets
  prefix: tenants/adp/tickets
"""


def _beta_tickets(
    repo_root: str = "/tenants/beta/rebar-tickets", prefix: str = "tenants/beta/tickets"
):
    return ADP_TICKETS.replace("/tenants/adp/rebar-tickets", repo_root).replace(
        "prefix: tenants/adp/tickets", f"prefix: {prefix}"
    )


def _beta_files(**extra: str) -> dict[str, str]:
    return {
        "tickets.yaml": ADP_TICKETS,
        "authorship-signing-key": "adp-signing-key\n",
        "tenants/beta/repositories.yaml": BETA_REPOSITORIES,
        "tenants/beta/tickets.yaml": _beta_tickets(),
        "tenants/beta.env": "GITHUB_TOKEN=beta-token\nREBAR_PROJECT=BETA\nTICKET_BACKEND=rebar\n"
        "MCP_GATEWAY_TOKEN=beta-gateway-token\n",
        **extra,
    }


ADP_ENV = {
    "GITHUB_TOKEN": "adp-token",
    "TICKET_BACKEND": "rebar",
    "SLACK_WEBHOOK_URL": "adp-hook",
    "MCP_GATEWAY_TOKEN": "gateway-token",
}
TOKEN_KEY = "workstation-token-key"


def test_a_compose_address_becomes_the_published_port_on_the_pod_address() -> None:
    value, unreachable = rewrite_address(
        "postgresql+asyncpg://u:p@postgres:5432/db", NETWORK, "host.docker.internal"
    )

    assert value == "postgresql+asyncpg://u:p@host.docker.internal:5432/db"
    assert unreachable == set()


def test_a_remapped_port_follows_the_published_one() -> None:
    value, _ = rewrite_address("http://minio:9000", NETWORK, "host.docker.internal")

    assert value == "http://host.docker.internal:9090"


def test_an_in_cluster_service_is_qualified_with_its_namespace_and_others_are_kept() -> None:
    assert qualify_in_cluster_services("http://litellm:4000/v1", "platform") == (
        "http://litellm.platform.svc.cluster.local:4000/v1"
    )
    assert qualify_in_cluster_services("http://minio:9000", "platform") == "http://minio:9000"


def test_litellm_keeps_its_service_name_and_opa_moves_to_loopback() -> None:
    assert rewrite_address("http://litellm:4000", NETWORK, "h")[0] == "http://litellm:4000"
    assert rewrite_address("http://opa:8181", NETWORK, "h")[0] == "http://127.0.0.1:8181"


def test_an_unpublished_compose_port_is_reported() -> None:
    value, unreachable = rewrite_address("redis:6379", NETWORK, "h")

    assert value == "redis:6379"
    assert unreachable == {"redis:6379"}


def test_workstation_settings_stay_on_the_workstation() -> None:
    rewritten = rewrite_env(
        {"AWS_PROFILE": "p", "KUBECONFIG": "k", "TEMPORAL_HOST": "temporal:7233", "EMPTY": None},
        NETWORK,
        "h",
    )

    assert rewritten.values == {"TEMPORAL_HOST": "h:7233"}


def test_a_multi_line_value_is_refused() -> None:
    with pytest.raises(ValueError, match="multi-line"):
        rewrite_env({"KEY": "a\nb"}, NETWORK, "h")


def _rendered(
    tmp_path: Path,
    files: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
    *,
    adp: dict[str, str] | None = None,
    platform_files: dict[str, str] | None = None,
    platform_escalation: str = "",
    review_keys: bool = True,
    **settings: object,
) -> list[dict]:
    """Render the tenant folders of a checkout with env as its platform settings.

    The tenant adp always exists, with adp as its settings file. Each tenant-only name of files
    goes into tenants/adp/, and a tenants/<tenant>/ or tenants/<tenant>.env name adds or replaces
    that file of another tenant. platform_files go into config/local as given, and
    platform_escalation is the checkout's config/platform/platform-escalation.yaml. With
    review_keys, each tenant settings file without a REVIEW_SIGNING_KEY receives one of its own.
    """
    root = tmp_path / "checkout"
    root.mkdir(parents=True)
    for directory in ("deploy", "openhands/policies", "config/policies", "config/platform"):
        shutil.copytree(REPOSITORY / directory, root / directory)
    escalation = root / "config" / "platform" / "platform-escalation.yaml"
    escalation.unlink(missing_ok=True)
    if platform_escalation:
        escalation.write_text(platform_escalation)
    config = root / "config" / "local"
    adp_dir = config / "tenants" / "adp"
    adp_dir.mkdir(parents=True)
    adp_settings = {"MCP_GATEWAY_TOKEN": "gateway-token"} if adp is None else adp
    (config / "tenants" / "adp.env").write_text(
        "".join(f"{key}={value}\n" for key, value in adp_settings.items())
    )
    for name in ("integrations.yaml", "image_policy.yaml"):
        (config / name).write_text((REPOSITORY / "config/local" / f"{name}.example").read_text())
    for name in ("github.yaml", "jira.yaml", "repositories.yaml"):
        (adp_dir / name).write_text((TENANT_TEMPLATE / name).read_text())
    (config / "rebar-store-aws-config").write_text("endpoint_url = https://minio:9000\n")
    for name, text in (files or {}).items():
        path = adp_dir / name if name.removesuffix(".yaml") in TENANT_ONLY_FILES else config / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for name, text in (platform_files or {}).items():
        (config / name).write_text(text)
    for path in (config / "tenants").glob("*.env") if review_keys else ():
        text = path.read_text()
        if not re.search(r"^REVIEW_SIGNING_KEY=", text, re.MULTILINE):
            path.write_text(f"{text}\nREVIEW_SIGNING_KEY={path.stem}-review-key\n")
    return render(
        RenderInputs(
            settings=hermetic_settings(**settings),
            env={
                "DATABASE_URL": "postgresql://u:p@postgres:5432/db",
                "AWS_PROFILE": "p",
                **(env or {}),
            },
            network=NETWORK,
            build_id="0.3.0.1",
            root=root,
        )
    )


def _named(documents: list[dict], kind: str, name: str) -> dict:
    return next(d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name)


def _pod_specs(documents: list[dict]) -> list[dict]:
    return [d["spec"]["template"]["spec"] for d in documents if d["kind"] == "Deployment"]


def test_no_pod_mounts_a_host_path(tmp_path: Path) -> None:
    volumes = [v for spec in _pod_specs(_rendered(tmp_path)) for v in spec.get("volumes", [])]

    assert volumes
    assert all("hostPath" not in volume for volume in volumes)


class _Kube:
    """Serves the objects each test names, keyed by (kind, namespace, name), and records calls."""

    def __init__(
        self,
        objects: dict[tuple[str, str, str], dict] | None = None,
        *,
        unreachable: bool = False,
    ) -> None:
        self.objects = objects or {}
        self.unreachable = unreachable
        self.calls: list[tuple] = []

    def get(self, kind, name, namespace=""):
        return self.objects.get((kind, namespace, name))

    def list(self, kind, namespace=""):
        if self.unreachable:
            raise KubeError("GET /api/v1/nodes: connection refused")
        self.calls.append(("list", kind, namespace))
        return [
            obj
            for (k, ns, _), obj in self.objects.items()
            if k == kind and (not namespace or ns == namespace)
        ]

    def delete(self, kind, name, namespace="", *, wait=0.0):
        self.calls.append(("delete", kind, namespace, name))
        return self.objects.pop((kind, namespace, name), None) is not None

    def patch(self, kind, name, namespace, patch, *, sub=""):
        self.calls.append(("patch", kind, namespace, name, patch))

    def scale(self, kind, name, namespace, replicas):
        self.calls.append(("scale", kind, namespace, name, replicas))

    def wait_rollout(self, name, namespace, timeout):
        self.calls.append(("wait", namespace, name, timeout))
        return f"deployment {name} successfully rolled out"


def test_the_local_roll_waits_through_the_termination_grace_of_each_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graced = {"spec": {"template": {"spec": {"terminationGracePeriodSeconds": 2460}}}}
    kube = _Kube({("deployment", "tenant-adp", "activity-worker"): graced})
    monkeypatch.setattr(
        k8s_cluster,
        "deployments",
        lambda settings: [("tenant-adp", "activity-worker"), ("agentic-dev-platform", "litellm")],
    )

    k8s_cluster.roll(hermetic_settings(), cast(Any, kube))

    assert [call[3] for call in kube.calls if call[0] == "wait"] == [3060, 630]


def test_stop_suspends_each_cron_job_the_next_apply_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    validate = {"metadata": {"name": "deployment-validate"}}
    kube = _Kube({("cronjob", "agentic-dev-platform", "deployment-validate"): validate})
    monkeypatch.setattr(
        k8s_cluster, "deployments", lambda settings: [("tenant-adp", "activity-worker")]
    )

    k8s_cluster.suspend_cron_jobs(
        hermetic_settings(k8s_namespace="agentic-dev-platform"), cast(Any, kube)
    )

    assert [call for call in kube.calls if call[0] == "patch"] == [
        (
            "patch",
            "cronjob",
            "agentic-dev-platform",
            "deployment-validate",
            {"spec": {"suspend": True}},
        )
    ]
    cron_job = _named(_rendered(tmp_path), "CronJob", "deployment-validate")
    assert cron_job["spec"]["suspend"] is False


def test_the_local_workers_keep_the_selector_they_were_created_with(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)

    for name in ("activity-worker", "review-worker"):
        worker = _named(documents, "Deployment", name)
        assert worker["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/name": name}


def test_the_workers_run_the_build_image_and_report_its_build_id(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)

    for name in ("activity-worker", "review-worker"):
        container = _named(documents, "Deployment", name)["spec"]["template"]["spec"]["containers"][
            0
        ]
        assert container["image"] == "agentic-dev-platform-local:0.3.0.1"
        assert {"name": "AGENT_BUILD_ID", "value": "0.3.0.1"} in container["env"]
    opa = next(
        c
        for c in _named(documents, "Deployment", "activity-worker")["spec"]["template"]["spec"][
            "initContainers"
        ]
        if c["name"] == "opa"
    )
    assert opa["image"] == "agentic-dev-platform-opa:0.3.0.1"
    assert opa["restartPolicy"] == "Always"
    assert "--addr=127.0.0.1:8181" in opa["args"]


def test_litellm_runs_the_image_built_from_the_litellm_dockerfile(tmp_path: Path) -> None:
    litellm = _named(_rendered(tmp_path), "Deployment", "litellm")

    container = litellm["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "agentic-dev-platform-litellm:0.3.0.1"


def test_no_service_exposes_opa(tmp_path: Path) -> None:
    services = [d for d in _rendered(tmp_path) if d["kind"] == "Service"]

    assert all(port["port"] != 8181 for s in services for port in s["spec"]["ports"])


def test_compose_services_reach_the_broker_at_the_compose_address_its_certificate_names(
    tmp_path: Path,
) -> None:
    from cryptography import x509

    documents = _rendered(tmp_path)

    service = _named(documents, "Service", "tenant-broker")["spec"]
    assert service["type"] == "LoadBalancer"
    assert [port["port"] for port in service["ports"]] == [8170]
    pem = base64.b64decode(_named(documents, "Secret", "tenant-broker-tls")["data"]["tls.crt"])
    names = x509.load_pem_x509_certificate(pem).extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    )
    assert "host.docker.internal" in names.value.get_values_for_type(x509.DNSName)
    assert "127.0.0.1" in [str(ip) for ip in names.value.get_values_for_type(x509.IPAddress)]


def test_credentials_and_keys_travel_in_secrets_and_yaml_in_a_config_map(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)

    config = _named(documents, "ConfigMap", "platform-config")["data"]
    secrets = _named(documents, "Secret", "platform-config-secrets")["data"]
    env = _named(documents, "Secret", "agentic-platform-env")["data"]
    assert "integrations.yaml" in config and "repositories.yaml" not in config
    assert "rebar-store-aws-config" not in config
    store = base64.b64decode(secrets["rebar-store-aws-config"]).decode()
    assert store == "endpoint_url = https://host.docker.internal:9090\n"
    assert base64.b64decode(env["DATABASE_URL"]).decode().endswith("@host.docker.internal:5432/db")
    assert "AWS_PROFILE" not in env


def test_a_tunnel_provider_relays_bedrock_into_litellm_alone(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, bedrock_connectivity_provider="jumphost")

    spec = _named(documents, "Deployment", "litellm")["spec"]["template"]["spec"]
    relay = next(c for c in spec["initContainers"] if c["name"] == "bedrock-relay")
    assert relay["args"][1] == "TCP:host.docker.internal:8444"
    assert spec["hostAliases"] == [
        {"ip": "127.0.0.1", "hostnames": ["bedrock-runtime.us-east-1.amazonaws.com"]}
    ]
    for name in ("activity-worker", "review-worker"):
        other = _named(documents, "Deployment", name)["spec"]["template"]["spec"]
        assert "hostAliases" not in other
        assert "bedrock-relay" not in [c["name"] for c in other.get("initContainers", [])]


def test_the_direct_provider_runs_no_relay(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, bedrock_connectivity_provider="direct")

    for spec in _pod_specs(documents):
        names = [c["name"] for c in spec.get("initContainers", [])]
        assert "bedrock-relay" not in names


def test_configured_namespaces_move_every_resource_and_reference(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, k8s_namespace="platform", openhands_sandbox_namespace="sbx")

    namespaces = {d["metadata"].get("namespace") for d in documents} - {None}
    assert namespaces == {"platform", "tenant-adp", "tenant-adp-sandbox", "tenant-adp-review"}
    binding = _named(documents, "RoleBinding", "activity-worker-sandbox")
    assert binding["metadata"]["namespace"] == "tenant-adp-sandbox"
    assert binding["subjects"][0]["namespace"] == "tenant-adp"
    activity = _named(documents, "Deployment", "activity-worker")["spec"]["template"]["spec"]
    sandbox_url = next(
        e["value"]
        for e in activity["containers"][0]["env"]
        if e["name"] == "SANDBOX_LITELLM_BASE_URL"
    )
    assert sandbox_url == "https://litellm.platform.svc.cluster.local:4443"
    policy = _named(documents, "NetworkPolicy", "gate-engine-egress")
    assert "platform" in json.dumps(policy["spec"])
    assert not any(d["kind"] == "Namespace" and d["metadata"]["name"] == "sbx" for d in documents)
    assert yaml.safe_load_all(k8s_render.dump(documents))


def test_each_tenant_writes_its_own_host_directory_and_its_review_worker_reads_only_it(
    tmp_path: Path,
) -> None:
    files = {
        "tenants/claims/repositories.yaml": CLAIMS_REPOSITORIES,
        "tenants/claims/jira.yaml": (TENANT_TEMPLATE / "jira.yaml")
        .read_text()
        .replace("intake_label: adp", "intake_label: claims"),
        "tenants/claims.env": "MCP_GATEWAY_TOKEN=claims-gateway-token\n",
    }
    documents = _rendered(tmp_path, files)

    for tenant in ("adp", "claims"):
        worker = next(
            d
            for d in documents
            if d["kind"] == "Deployment" and d["metadata"]["namespace"] == f"tenant-{tenant}"
        )
        spec = worker["spec"]["template"]["spec"]
        owner = spec["initContainers"][0]
        assert owner["command"] == ["chown", "10001:10001", f"/tenants/{tenant}"]
        assert owner["securityContext"]["capabilities"] == {"drop": ["ALL"], "add": ["CHOWN"]}
        claim = next(
            d
            for d in documents
            if d["kind"] == "PersistentVolumeClaim"
            and d["metadata"]["namespace"] == f"tenant-{tenant}"
        )
        volume = _named(documents, "PersistentVolume", claim["spec"]["volumeName"])
        assert volume["spec"]["hostPath"]["path"] == f"{k8s_render.TENANTS_HOST_ROOT}/{tenant}"
        review = _review(documents, tenant)["spec"]["template"]["spec"]
        assert "workspace-owner" not in [c["name"] for c in review["initContainers"]]
        (mount,) = [m for m in review["containers"][0]["volumeMounts"] if m["name"] == "workspaces"]
        assert mount == {"name": "workspaces", "mountPath": f"/tenants/{tenant}", "readOnly": True}
        (source,) = [v for v in review["volumes"] if v["name"] == "workspaces"]
        assert source["persistentVolumeClaim"] == {"claimName": "workspaces", "readOnly": True}
        claim = _in(documents, "PersistentVolumeClaim", f"tenant-{tenant}-review", "workspaces")
        assert claim is not None and claim["spec"]["accessModes"] == ["ReadOnlyMany"]
        volume = _named(documents, "PersistentVolume", claim["spec"]["volumeName"])
        assert volume["spec"]["hostPath"]["path"] == f"{k8s_render.TENANTS_HOST_ROOT}/{tenant}"
    host_paths = [
        d["spec"]["hostPath"]["path"] for d in documents if d["kind"] == "PersistentVolume"
    ]
    assert k8s_render.TENANTS_HOST_ROOT not in host_paths


def test_the_local_render_refuses_a_workstation_without_a_tenant(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="config/local/tenants/ holds no tenant"):
        k8s_render.local_tenants([], [], tmp_path)


def test_the_tenant_folders_with_their_settings_files_are_the_rendered_tenants(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path / "two", _beta_files(), adp=ADP_ENV)

    workers = {
        d["metadata"]["namespace"]
        for d in documents
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "activity-worker"
    }
    assert workers == {"tenant-adp", "tenant-beta"}
    for tenant in ("adp", "beta"):
        assert _secret_values(documents, f"tenant-{tenant}", k8s_render.PLATFORM_ENV)[
            "TENANTS"
        ] == ("adp,beta")
        assert _worker_env(documents, tenant)["TENANT"] == tenant
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert platform["TENANTS"] == "adp,beta"

    documents = _rendered(tmp_path / "one", adp=ADP_ENV)

    assert not any(d["metadata"].get("namespace") == "tenant-beta" for d in documents)
    assert _worker_env(documents, "adp")["TENANT"] == "adp"


@pytest.mark.parametrize(
    ("kept", "refusal"),
    [
        ("tenants/beta/", "tenants/beta/ has no settings file"),
        ("tenants/beta.env", "tenants/beta.env has no tenant folder"),
    ],
)
def test_a_tenant_folder_or_settings_file_without_the_other_refuses_the_render(
    tmp_path: Path, kept: str, refusal: str
) -> None:
    files = {
        name: text
        for name, text in _beta_files().items()
        if not name.startswith("tenants/beta") or name.startswith(kept)
    }

    with pytest.raises(ValueError, match=refusal):
        _rendered(tmp_path, files, adp=ADP_ENV)


@pytest.mark.parametrize(
    "setting", ["GITHUB_TOKEN", "TENANT", "TENANTS", "GITHUB_WEBHOOK_SECRET", "REVIEW_SIGNING_KEY"]
)
def test_the_render_refuses_a_tenant_setting_in_the_platform_settings(
    tmp_path: Path, setting: str
) -> None:
    from scripts.config import TenantSettingError

    with pytest.raises(TenantSettingError, match=f"sets {setting}.*config/local/tenants/<tenant>"):
        _rendered(tmp_path, env={setting: "value"})


def test_a_delete_keeps_the_namespaces_and_the_volume_unless_asked() -> None:
    documents = [
        {"kind": "Namespace"},
        {"kind": "ValidatingAdmissionPolicy"},
        {"kind": "ValidatingAdmissionPolicyBinding"},
        {"kind": "PersistentVolume"},
        {"kind": "PersistentVolumeClaim"},
        {"kind": "Deployment"},
    ]

    assert [d["kind"] for d in removable(documents, volumes=False)] == ["Deployment"]
    assert [d["kind"] for d in removable(documents, volumes=True)] == [
        "PersistentVolume",
        "PersistentVolumeClaim",
        "Deployment",
    ]


def test_scripted_tasks_run_in_the_activity_worker_of_the_configured_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_tenants(monkeypatch, tmp_path, "adp")
    settings = hermetic_settings(k8s_context="ctx", k8s_namespace="ns", tenant="adp")

    assert exec_argv(settings, ["python", "-m", "x"], tty=False) == [
        "kubectl",
        "--context",
        "ctx",
        "--namespace",
        "tenant-adp",
        "exec",
        "-i",
        "deploy/activity-worker",
        "-c",
        "activity-worker",
        "--",
        "python",
        "-m",
        "x",
    ]


def test_a_one_off_pod_copies_the_worker_template_without_its_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_tenants(monkeypatch, tmp_path, "adp")
    deployment = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "activity-worker",
                            "image": "img:1",
                            "args": ["python", "-m", "worker"],
                            "livenessProbe": {},
                            "startupProbe": {},
                        }
                    ],
                    "volumes": [{"name": "workspaces"}],
                }
            }
        }
    }

    argv = one_off_argv(hermetic_settings(tenant="adp"), deployment, ["python", "-m", "job"], "job")
    overrides = json.loads(next(a for a in argv if a.startswith("--overrides=")).split("=", 1)[1])
    container = overrides["spec"]["containers"][0]

    assert container["name"] == "job"
    assert container["args"] == ["python", "-m", "job"]
    assert "command" not in container
    assert "livenessProbe" not in container and "startupProbe" not in container
    assert overrides["spec"]["restartPolicy"] == "Never"
    assert overrides["spec"]["volumes"] == [{"name": "workspaces"}]


def test_a_config_change_changes_every_pod_template_and_a_rerender_does_not(
    tmp_path: Path,
) -> None:
    def hashes(documents: list[dict]) -> dict[str, str]:
        return {
            d["metadata"]["name"]: d["spec"]["template"]["metadata"]["annotations"][
                k8s_render.CONFIG_HASH
            ]
            for d in documents
            if d["kind"] == "Deployment"
        }

    first = hashes(_rendered(tmp_path / "a"))
    again = hashes(_rendered(tmp_path / "b"))
    changed = hashes(_rendered(tmp_path / "c", coordination_url="https://coordination.other:8130"))

    assert first == again
    assert len(first) == 8
    assert all(changed[name] != first[name] for name in first)


def test_the_platform_workload_secret_holds_no_gateway_token(tmp_path: Path) -> None:
    workload = _named(_rendered(tmp_path), "Secret", "agentic-platform")["data"]

    assert "mcp_gateway_token" not in workload


def test_litellm_reads_its_own_database_on_the_compose_postgres(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)
    workload = _named(documents, "Secret", "agentic-platform")["data"]
    platform = base64.b64decode(workload["database_url"]).decode()
    litellm = base64.b64decode(workload["litellm_database_url"]).decode()
    container = _named(documents, "Deployment", "litellm")["spec"]["template"]["spec"][
        "containers"
    ][0]
    env = {e["name"]: e for e in container["env"]}

    assert urlsplit(litellm).scheme == "postgresql"
    assert urlsplit(litellm).netloc == urlsplit(platform).netloc
    assert urlsplit(litellm).path == "/litellm"
    assert parse_qs(urlsplit(litellm).query) == {
        "sslmode": ["require"],
        "sslaccept": ["strict"],
        "sslcert": ["/etc/local-ca/ca.pem"],
    }
    assert env["DATABASE_URL"]["valueFrom"]["secretKeyRef"] == {
        "name": "agentic-platform",
        "key": "litellm_database_url",
    }
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    volumes = {
        v["name"]: v
        for v in _named(documents, "Deployment", "litellm")["spec"]["template"]["spec"]["volumes"]
    }
    assert mounts["local-ca"] == "/etc/local-ca"
    assert volumes["local-ca"]["configMap"]["name"] == "local-ca"
    assert env["OTEL_EXPORTER_OTLP_CERTIFICATE"]["value"] == "/etc/local-ca/ca.pem"


def test_the_litellm_database_url_drops_the_driver_and_the_platform_query() -> None:
    assert litellm_database_url("") == ""
    assert litellm_database_url("postgresql+asyncpg://u:p@h:5432/agent_platform?ssl=disable") == (
        "postgresql://u:p@h:5432/litellm?sslmode=require&sslaccept=strict&sslcert=/etc/local-ca/ca.pem"
    )


def test_each_tenant_worker_rolls_in_its_own_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_tenants(monkeypatch, tmp_path, "adp", "claims")
    settings = hermetic_settings(k8s_namespace="ns")

    assert ("tenant-adp", "activity-worker") in deployments(settings)
    assert ("tenant-claims", "activity-worker") in deployments(settings)
    assert ("ns", "activity-worker") not in deployments(settings)
    assert ("tenant-adp", "mcp-gateway") in deployments(settings)
    assert ("tenant-claims", "mcp-gateway") in deployments(settings)
    assert ("ns", "mcp-gateway") not in deployments(settings)
    assert ("tenant-adp-review", "review-worker") in deployments(settings)
    assert ("tenant-claims-review", "review-worker") in deployments(settings)
    assert ("ns", "review-worker") not in deployments(settings)


def test_the_rollout_list_follows_the_checkout_config_not_platform_env_config_dir(
    tmp_path: Path, monkeypatch
) -> None:
    settings = hermetic_settings(k8s_namespace="ns")
    deployed = tmp_path / "deployed"
    deployed.mkdir()
    (deployed / "slack-shared-app.yaml").write_text("config_version: 1\n")
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(deployed))
    checkout = tmp_path / "checkout"
    (checkout / "config" / "local").mkdir(parents=True)

    assert ("ns", "slack-poster") not in deployments(settings, root=checkout)

    (checkout / "config" / "local" / "slack-shared-app.yaml").write_text("config_version: 1\n")
    assert ("ns", "slack-poster") in deployments(settings, root=checkout)


@pytest.mark.parametrize("volumes", [True, False])
def test_a_delete_with_the_volumes_removes_the_session_credentials(monkeypatch, volumes) -> None:
    inputs: list[str] = []
    monkeypatch.setattr("scripts.aws_login.credential_namespaces", lambda settings: ["ns"])
    monkeypatch.setattr(
        "scripts.aws_login.retired_credential_namespaces", lambda settings: ["tenant-a-review"]
    )

    def run(argv, **kwargs):
        if "input" in kwargs:
            inputs.append(kwargs["input"])
        return process.CompletedProcess(argv, 0, "", "")

    k8s_cluster.delete(
        hermetic_settings(k8s_namespace="ns"), [{"kind": "Deployment"}], volumes=volumes, run=run
    )

    deleted = [
        (doc["kind"], doc.get("metadata", {}).get("namespace", ""))
        for doc in yaml.safe_load_all(inputs[0])
    ]
    secrets = [("Secret", "ns"), ("Secret", "tenant-a-review")] if volumes else []
    assert deleted == [("Deployment", ""), *secrets]


@pytest.mark.parametrize("volumes", [True, False])
def test_a_delete_with_the_volumes_stops_the_workload_pods_without_their_grace(
    monkeypatch, volumes
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("scripts.aws_login.credential_namespaces", lambda settings: [])
    monkeypatch.setattr("scripts.aws_login.retired_credential_namespaces", lambda settings: [])

    def run(argv, **kwargs):
        calls.append(argv[3:])
        return process.CompletedProcess(argv, 0, "", "")

    documents = [
        {"kind": "Deployment", "metadata": {"name": "activity-worker", "namespace": "tenant-a"}},
        {"kind": "PersistentVolumeClaim", "metadata": {"name": "ws", "namespace": "tenant-a"}},
        {"kind": "Service", "metadata": {"name": "webhook", "namespace": "platform"}},
    ]
    k8s_cluster.delete(hermetic_settings(k8s_namespace="ns"), documents, volumes=volumes, run=run)

    if volumes:
        assert calls == [
            ["delete", "--ignore-not-found", "--wait=false", "-f", "-"],
            [
                "-n",
                "tenant-a",
                "wait",
                "--for=delete",
                "replicaset,statefulset,daemonset,job",
                "-l",
                "app.kubernetes.io/part-of=agentic-dev-platform",
                "--timeout=300s",
            ],
            [
                "-n",
                "tenant-a",
                "delete",
                "pods",
                "-l",
                "app.kubernetes.io/part-of=agentic-dev-platform",
                "--ignore-not-found",
                "--grace-period=0",
                "--force",
            ],
            ["delete", "--ignore-not-found", "-f", "-"],
        ]
    else:
        assert calls == [["delete", "--ignore-not-found", "-f", "-"]]


def test_a_reload_refuses_a_tenant_whose_worker_would_refuse_its_bundle(monkeypatch) -> None:
    problems = {"adp": "", "beta": "tickets.yaml: backend.repo_root must be an absolute path"}
    monkeypatch.setattr("scripts.tenant_config.local_bundle_problems", problems.__getitem__)

    with pytest.raises(SystemExit) as refused:
        k8s_cluster.refuse_invalid_bundles(["adp", "beta"])

    message = str(refused.value)
    assert "tenant beta is not deployed" in message
    assert "config/local/tenants/beta/. tickets.yaml" in message
    assert "tenant adp" not in message


def test_a_one_off_pod_is_built_from_the_worker_deployment_the_api_returns(monkeypatch) -> None:
    worker = {
        "spec": {
            "template": {
                "spec": {"containers": [{"name": "activity-worker", "image": "platform:b1"}]}
            }
        }
    }
    kube = _Kube({("deployment", "tenant-adp", "activity-worker"): worker})
    monkeypatch.setattr(k8s_cluster, "worker_tenant", lambda settings: "adp")
    launched: list[list[str]] = []

    def run(argv, **_):
        launched.append(argv)
        return process.CompletedProcess(argv, 0, "", "")

    assert k8s_cluster.run_one_off(hermetic_settings(), cast(Any, kube), ["true"], run) == 0
    assert "--image=platform:b1" in launched[0]

    with pytest.raises(SystemExit, match="tenant-adp runs no activity-worker"):
        k8s_cluster.run_one_off(hermetic_settings(), cast(Any, _Kube()), ["true"], run)


def _service(name: str, port: int, kind: str = "LoadBalancer") -> dict:
    return {
        "kind": "Service",
        "metadata": {"name": name, "namespace": "ns"},
        "spec": {"type": kind, "ports": [{"name": "p", "port": port, "targetPort": "p"}]},
    }


def test_only_a_load_balancer_whose_ports_changed_is_recreated(capsys) -> None:
    settings = hermetic_settings(k8s_namespace="ns")
    kube = _Kube(
        {
            ("service", "ns", "litellm"): _service("litellm", 4000),
            ("service", "ns", "inbound-webhook"): _service("inbound-webhook", 8140),
            ("service", "ns", "slack-poster"): _service("slack-poster", 8150, "ClusterIP"),
        }
    )
    documents = [
        _service("litellm", 4443),
        _service("inbound-webhook", 8140),
        _service("slack-poster", 8160, "ClusterIP"),
        _service("new-balancer", 9000),
    ]

    replace_moved_load_balancers(settings, documents, cast(Any, kube))

    assert [call for call in kube.calls if call[0] == "delete"] == [
        ("delete", "service", "ns", "litellm")
    ]
    assert capsys.readouterr().out == '[k8s] service "litellm" deleted, because its ports changed\n'


def test_the_retired_objects_are_deleted_from_the_configured_namespaces(capsys) -> None:
    settings = hermetic_settings(k8s_namespace="ns", openhands_sandbox_namespace="sbx")
    kube = _Kube({("deployment", "ns", "activity-worker"): {}})

    delete_retired(settings, cast(Any, kube))

    deleted = [call[1:] for call in kube.calls if call[0] == "delete"]
    assert ("deployment", "ns", "activity-worker") in deleted
    assert ("deployment", "ns", "review-worker") in deleted
    assert ("persistentvolumeclaim", "ns", "tenants") in deleted
    assert ("namespace", "", "sbx") in deleted
    assert capsys.readouterr().out == '[k8s] deployment "activity-worker" deleted\n'


def _in(documents: list[dict], kind: str, namespace: str | None, name: str) -> dict | None:
    return next(
        (
            d
            for d in documents
            if d["kind"] == kind
            and d["metadata"].get("namespace") == namespace
            and d["metadata"]["name"] == name
        ),
        None,
    )


def _secret_values(documents: list[dict], namespace: str, name: str) -> dict[str, str]:
    found = _in(documents, "Secret", namespace, name)
    assert found is not None
    return {key: base64.b64decode(value).decode() for key, value in found["data"].items()}


def _worker(documents: list[dict], tenant: str) -> dict:
    found = _in(documents, "Deployment", f"tenant-{tenant}", "activity-worker")
    assert found is not None
    return found


def _gateway(documents: list[dict], tenant: str) -> dict:
    found = _in(documents, "Deployment", f"tenant-{tenant}", "mcp-gateway")
    assert found is not None
    return found


def _review(documents: list[dict], tenant: str) -> dict:
    found = _in(documents, "Deployment", f"tenant-{tenant}-review", "review-worker")
    assert found is not None
    return found


def _worker_env(documents: list[dict], tenant: str) -> dict[str, str]:
    container = _worker(documents, tenant)["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e["value"] for e in container["env"] if "value" in e}


def test_each_tenant_worker_runs_the_gate_engines_and_scanners_in_pods(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    for tenant in ("adp", "beta"):
        env = _worker_env(documents, tenant)
        assert (env["GATE_ENGINE_EXECUTION"], env["SCANNER_EXECUTION"]) == ("pod", "pod")


def test_each_tenant_worker_keeps_its_bundle_store_in_its_own_workspace(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    for tenant in ("adp", "beta"):
        store = _worker_env(documents, tenant)[k8s_render.BUNDLE_STORE_SETTING]
        assert store == f"/tenants/{tenant}/.tenant-config"
        for namespace, name in (
            (f"tenant-{tenant}", "mcp-gateway"),
            (f"tenant-{tenant}-review", "review-worker"),
        ):
            pod = _in(documents, "Deployment", namespace, name)
            assert pod is not None
            names = {
                e["name"]
                for c in pod["spec"]["template"]["spec"]["containers"]
                for e in c.get("env", [])
            }
            assert k8s_render.BUNDLE_STORE_SETTING not in names


def _bundle_sources(documents: list[dict], tenant: str) -> list[dict]:
    volumes = _worker(documents, tenant)["spec"]["template"]["spec"]["volumes"]
    config = next(v for v in volumes if v["name"] == k8s_render.CONFIG_VOLUME)
    return [
        source["configMap"]
        for source in config["projected"]["sources"]
        if source.get("configMap", {}).get("name") == k8s_render.TENANT_BUNDLE
    ]


def test_a_second_tenant_gets_its_own_namespaces_account_queue_and_workspace(
    tmp_path: Path,
) -> None:
    from services.orchestration.task_queues import run_task_queue, tenant_schedule_id

    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    names = {d["metadata"]["name"] for d in documents if d["kind"] == "Namespace"}
    assert {"tenant-adp", "tenant-adp-sandbox", "tenant-beta", "tenant-beta-sandbox"} <= names
    assert _in(documents, "ServiceAccount", "tenant-beta", "activity-worker") is not None
    binding = _in(documents, "RoleBinding", "tenant-beta-sandbox", "activity-worker-sandbox")
    assert binding is not None and binding["subjects"][0]["namespace"] == "tenant-beta"
    env = _worker_env(documents, "beta")
    assert env["TENANT"] == "beta"
    assert env["OPENHANDS_SANDBOX_NAMESPACE"] == "tenant-beta-sandbox"
    assert env["REPOSITORY_ROOT"] == "/tenants/beta/repositories"
    assert env["EXECUTION_WORKSPACE_ROOT"] == "/tenants/beta/workspaces"
    beta = hermetic_settings(tenant=env["TENANT"])
    assert run_task_queue(beta) == "agent-platform-beta"
    assert tenant_schedule_id("rebar-intake", beta) == "rebar-intake-beta"
    assert tenant_schedule_id(beta.reap_schedule_id, beta) == "orphan-reaper-beta"
    claim = _in(documents, "PersistentVolumeClaim", "tenant-beta", "workspaces")
    assert claim is not None
    volume = _named(documents, "PersistentVolume", claim["spec"]["volumeName"])
    assert volume["spec"]["hostPath"]["path"] == f"{k8s_render.TENANTS_HOST_ROOT}/beta"


def test_each_tenant_mounts_only_its_own_bundle(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    bundle = _in(documents, "ConfigMap", "tenant-beta", k8s_render.TENANT_BUNDLE)
    assert bundle is not None
    assert set(bundle["data"]) == {"repositories.yaml", "tickets.yaml"}
    assert "beta-web" in bundle["data"]["repositories.yaml"]
    assert _bundle_sources(documents, "beta") == [
        {
            "name": k8s_render.TENANT_BUNDLE,
            "items": [
                {"key": "repositories.yaml", "path": "tenants/beta/repositories.yaml"},
                {"key": "tickets.yaml", "path": "tenants/beta/tickets.yaml"},
            ],
        }
    ]
    adp = _in(documents, "ConfigMap", "tenant-adp", k8s_render.TENANT_BUNDLE)
    assert adp is not None and "beta-web" not in adp["data"]["repositories.yaml"]
    (source,) = _bundle_sources(documents, "adp")
    assert all(item["path"].startswith("tenants/adp/") for item in source["items"])


def test_no_tenant_receives_another_tenants_settings_or_signing_key(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    adp = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert adp["GITHUB_TOKEN"] == "adp-token" and adp["SLACK_WEBHOOK_URL"] == "adp-hook"
    assert "REBAR_PROJECT" not in adp and "beta-token" not in adp.values()
    assert beta["GITHUB_TOKEN"] == "beta-token" and beta["REBAR_PROJECT"] == "BETA"
    assert "SLACK_WEBHOOK_URL" not in beta and "adp-token" not in beta.values()
    assert beta["TICKET_BACKEND"] == "rebar"
    assert beta["DATABASE_URL"] == "postgresql://host.docker.internal:5432/db"
    assert "AWS_PROFILE" not in beta
    adp_files = _secret_values(documents, "tenant-adp", k8s_render.CONFIG_SECRETS)
    beta_files = _secret_values(documents, "tenant-beta", k8s_render.CONFIG_SECRETS)
    assert "authorship-signing-key" not in adp_files
    assert "authorship-signing-key" not in beta_files
    assert "rebar-store-aws-config" in beta_files
    assert "review-signing-key" not in adp_files and "review-signing-key" not in beta_files
    assert "REVIEW_SIGNING_KEY" not in adp and "REVIEW_SIGNING_KEY" not in beta
    annotations = _worker(documents, "beta")["spec"]["template"]["metadata"]["annotations"]
    assert k8s_render.TENANT_SETTINGS_HASH in annotations


def test_each_tenant_runs_its_own_review_worker_with_its_own_key_and_bundle(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    reviews = [
        d
        for d in documents
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "review-worker"
    ]
    assert sorted(d["metadata"]["namespace"] for d in reviews) == [
        "tenant-adp-review",
        "tenant-beta-review",
    ]
    namespace = _named(documents, "Namespace", "tenant-beta-review")
    assert namespace["metadata"]["labels"]["agentic-dev-platform/namespace-role"] == "review"
    container = _review(documents, "beta")["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in container["env"] if "value" in e}
    assert env["TENANT"] == "beta" and env["WORKER_ROLE"] == "review"
    assert env["REPOSITORY_ROOT"] == "/tenants/beta/repositories"
    assert env["GATE_ENGINE_NAMESPACE"] == "tenant-beta-sandbox"
    assert env["LITELLM_BASE_URL"] == "https://litellm.agentic-dev-platform.svc.cluster.local:4443"
    adp = _secret_values(documents, "tenant-adp-review", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta-review", k8s_render.PLATFORM_ENV)
    assert adp["REVIEW_SIGNING_KEY"] == "adp-review-key"
    assert beta["REVIEW_SIGNING_KEY"] == "beta-review-key"
    assert beta["REBAR_PROJECT"] == "BETA" and beta["TENANTS"] == "adp,beta"
    assert not {"GITHUB_TOKEN", "MCP_GATEWAY_TOKEN", "SLACK_WEBHOOK_URL"} & (set(adp) | set(beta))
    bundle = _in(documents, "ConfigMap", "tenant-beta-review", k8s_render.TENANT_BUNDLE)
    assert bundle is not None and "beta-web" in bundle["data"]["repositories.yaml"]
    adp_bundle = _in(documents, "ConfigMap", "tenant-adp-review", k8s_render.TENANT_BUNDLE)
    assert adp_bundle is not None and "beta-web" not in adp_bundle["data"]["repositories.yaml"]
    volumes = _review(documents, "beta")["spec"]["template"]["spec"]["volumes"]
    config = next(v for v in volumes if v["name"] == k8s_render.CONFIG_VOLUME)
    items = [
        item["path"]
        for source in config["projected"]["sources"]
        for item in source.get("configMap", {}).get("items", [])
    ]
    assert items and all(path.startswith("tenants/beta/") for path in items)
    assert _in(documents, "ServiceAccount", "tenant-beta-review", "review-worker") is not None
    binding = _in(documents, "RoleBinding", "tenant-beta-sandbox", "review-worker-sandbox")
    assert binding is not None
    assert binding["roleRef"]["name"] == "activity-worker-sandbox"
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "review-worker", "namespace": "tenant-beta-review"}
    ]
    outside = [
        base64.b64decode(value).decode()
        for d in documents
        if d["kind"] == "Secret" and not d["metadata"]["namespace"].endswith("-review")
        for value in d.get("data", {}).values()
    ]
    assert outside and not any("review-key" in value for value in outside)


def test_the_platform_namespace_runs_no_review_worker(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)

    platform = [d for d in documents if d["metadata"].get("namespace") == "agentic-dev-platform"]
    assert not [d for d in platform if d["metadata"]["name"] == "review-worker"]
    assert not [d for d in platform if d["kind"] == "PersistentVolumeClaim"]
    assert "REVIEW_SIGNING_KEY" not in _secret_values(
        documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV
    )
    rendered = {
        (d["kind"].lower(), d["metadata"].get("namespace", ""), d["metadata"]["name"])
        for d in documents
    }
    assert not rendered & {*RETIRED, *k8s_render.RETIRED_PLATFORM_REVIEW_OBJECTS}


def test_two_tenants_may_not_share_a_review_signing_key(tmp_path: Path) -> None:
    beta_env = _beta_files()["tenants/beta.env"] + "REVIEW_SIGNING_KEY=shared-key\n"
    files = _beta_files(**{"tenants/beta.env": beta_env})

    with pytest.raises(ValueError, match="tenants adp, beta share one REVIEW_SIGNING_KEY"):
        _rendered(tmp_path, files, adp={**ADP_ENV, "REVIEW_SIGNING_KEY": "shared-key"})


def test_a_tenant_without_a_review_signing_key_fails_the_render_while_signing_is_enabled(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="tenant adp has no REVIEW_SIGNING_KEY"):
        _rendered(tmp_path / "on", review_keys=False)

    documents = _rendered(tmp_path / "off", review_keys=False, review_signing_enabled=False)

    review = _secret_values(documents, "tenant-adp-review", k8s_render.PLATFORM_ENV)
    assert "REVIEW_SIGNING_KEY" not in review


def test_a_platform_review_signing_key_file_fails_the_render(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Set REVIEW_SIGNING_KEY in each tenant's settings file"):
        _rendered(tmp_path, platform_files={"review-signing-key": "platform-key\n"})


def test_a_tenant_receives_only_the_owned_settings_of_its_own_settings_file(
    tmp_path: Path,
) -> None:
    from scripts.config import TENANT_OWNED_SETTINGS

    files = _beta_files(**{"tenants/beta.env": "MCP_GATEWAY_TOKEN=beta-gateway-token\n"})

    documents = _rendered(tmp_path, files, {"TICKET_BACKEND": "rebar"}, adp=ADP_ENV)

    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert set(beta) & TENANT_OWNED_SETTINGS == {"MCP_GATEWAY_TOKEN"}
    assert beta["TICKET_BACKEND"] == "rebar"
    assert _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)["GITHUB_TOKEN"] == (
        "adp-token"
    )


def test_each_tenant_worker_receives_its_own_token_and_no_pod_the_key(tmp_path: Path) -> None:
    env = {"REPO_INTELLIGENCE_TOKEN_KEY": TOKEN_KEY}
    documents = _rendered(tmp_path, _beta_files(), env, adp=ADP_ENV)

    adp = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert adp["REPO_INTELLIGENCE_TOKEN"] == derive_token(TOKEN_KEY, "adp")
    assert beta["REPO_INTELLIGENCE_TOKEN"] == derive_token(TOKEN_KEY, "beta")
    assert adp["REPO_INTELLIGENCE_TOKEN"] != beta["REPO_INTELLIGENCE_TOKEN"]
    assert "REPO_INTELLIGENCE_TOKEN_KEY" not in adp and "REPO_INTELLIGENCE_TOKEN_KEY" not in beta
    assert TOKEN_KEY not in adp.values() and TOKEN_KEY not in beta.values()
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert "REPO_INTELLIGENCE_TOKEN_KEY" not in platform
    assert TOKEN_KEY not in platform.values()
    assert "REPO_INTELLIGENCE_TOKEN" not in platform


def test_only_the_tenant_broker_receives_the_derivation_secret_and_the_issuer_key(
    tmp_path: Path,
) -> None:
    held = {
        "MODEL_KEY_DERIVATION_SECRET": "derivation",
        "LOCAL_IDENTITY_ISSUER_KEY": "issuer",
        "REGISTRY_BOT_TOKEN": "registry-bot-token",
    }
    documents = _rendered(tmp_path, _beta_files(), held)

    broker = _secret_values(documents, "agentic-dev-platform", "tenant-broker")
    assert broker == held
    for secret in (d for d in documents if d["kind"] == "Secret"):
        if secret["metadata"]["name"] == "tenant-broker":
            continue
        values = {base64.b64decode(value).decode() for value in secret.get("data", {}).values()}
        assert not values & set(held.values()), secret["metadata"]
    deployment = _in(documents, "Deployment", "agentic-dev-platform", "tenant-broker")
    assert deployment is not None
    [container] = deployment["spec"]["template"]["spec"]["containers"]
    assert {"secretRef": {"name": "tenant-broker"}} in container["envFrom"]


def test_no_local_tenant_pod_receives_the_litellm_master_key(tmp_path: Path) -> None:
    master = {"LITELLM_MASTER_KEY": "sk-master-of-this-install", "REBAR_LLM_API_KEY": "sk-rebar"}
    documents = _rendered(tmp_path, None, master)

    for namespace in ("tenant-adp", "tenant-adp-review"):
        values = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert not set(master) & set(values)
        assert not set(master.values()) & set(values.values())
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert platform["LITELLM_MASTER_KEY"] == master["LITELLM_MASTER_KEY"]


PLATFORM_DATASTORE_CREDENTIALS = {
    "CLICKHOUSE_USER": "clickhouse",
    "CLICKHOUSE_PASSWORD": "clickhouse-password",
    "REDIS_USERNAME": "langfuse",
    "REDIS_AUTH": "redis-password",
    "MINIO_ROOT_USER": "minio",
    "MINIO_ROOT_PASSWORD": "minio-root-password",
    "LANGFUSE_SALT": "langfuse-salt",
    "LANGFUSE_ENCRYPTION_KEY": "langfuse-encryption-key",
    "NEXTAUTH_SECRET": "nextauth-secret",
    "EVIDENCE_OBJECT_STORE_ACCESS_KEY": "minio",
    "EVIDENCE_OBJECT_STORE_SECRET_KEY": "minio-root-password",
    "SANDBOX_TRANSFER_ACCESS_KEY": "minio",
    "SANDBOX_TRANSFER_SECRET_KEY": "minio-root-password",
}
ADP_OBJECT_STORE_LOGIN = {
    "EVIDENCE_OBJECT_STORE_ACCESS_KEY": "tenant-adp",
    "EVIDENCE_OBJECT_STORE_SECRET_KEY": "adp-object-store-secret",
    "SANDBOX_TRANSFER_ACCESS_KEY": "tenant-adp",
    "SANDBOX_TRANSFER_SECRET_KEY": "adp-object-store-secret",
}


def test_local_tenant_pods_hold_no_platform_datastore_credential_and_their_own_object_store_login(
    tmp_path: Path,
) -> None:
    env = {
        **PLATFORM_DATASTORE_CREDENTIALS,
        "SANDBOX_TRANSFER_BUCKET": "sandbox-transfer",
        "SETTING_NO_ALLOWLIST_NAMES": "unlisted",
    }
    documents = _rendered(tmp_path, _beta_files(), env, adp={**ADP_ENV, **ADP_OBJECT_STORE_LOGIN})

    for tenant, own in (("adp", ADP_OBJECT_STORE_LOGIN), ("beta", {})):
        for namespace in (f"tenant-{tenant}", f"tenant-{tenant}-review"):
            values = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
            held = {key: values[key] for key in PLATFORM_DATASTORE_CREDENTIALS if key in values}
            assert held == own, namespace
            assert "minio-root-password" not in values.values()
            assert "SETTING_NO_ALLOWLIST_NAMES" not in values
            assert values["SANDBOX_TRANSFER_BUCKET"] == "sandbox-transfer"
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert platform["SANDBOX_TRANSFER_SECRET_KEY"] == "minio-root-password"
    assert platform["EVIDENCE_OBJECT_STORE_ACCESS_KEY"] == "minio"


def test_a_local_tenant_reviews_through_litellm_without_an_aws_credential(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, None, {"REBAR_REVIEW_NATIVE": "true"})

    spec = _review(documents, "adp")["spec"]["template"]["spec"]
    [container] = spec["containers"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    for namespace in ("tenant-adp", "tenant-adp-review"):
        values = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert values["REBAR_REVIEW_NATIVE"] == "false"
    assert env["REBAR_LLM_BASE_URL"] == env["LITELLM_BASE_URL"]
    assert not {"AWS_CONFIG_FILE", "AWS_CREDENTIALS_FILE"} & set(env)
    assert not [v for v in spec["volumes"] if (v.get("secret") or {}).get("secretName")]
    assert "aws-credentials" not in json.dumps(spec)
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert platform["REBAR_REVIEW_NATIVE"] == "true"


@pytest.mark.parametrize(
    ("kind", "namespace", "name", "audiences"),
    [
        ("Deployment", "tenant-adp", "activity-worker", {"tenant-broker", "temporal", "telemetry"}),
        ("Deployment", "tenant-adp", "mcp-gateway", {"tenant-broker", "temporal", "telemetry"}),
        (
            "Deployment",
            "tenant-adp-review",
            "review-worker",
            {"tenant-broker", "temporal", "telemetry"},
        ),
        ("Deployment", "agentic-dev-platform", "inbound-webhook", {"temporal", "telemetry"}),
        ("CronJob", "agentic-dev-platform", "deployment-validate", {"temporal", "telemetry"}),
    ],
)
def test_a_local_pod_mounts_the_projected_token_of_each_service_it_calls(
    tmp_path: Path, kind: str, namespace: str, name: str, audiences: set[str]
) -> None:
    document = _in(_rendered(tmp_path), kind, namespace, name)
    assert document is not None
    workload = document["spec"]["jobTemplate"] if kind == "CronJob" else document
    spec = workload["spec"]["template"]["spec"]
    projected = {
        source["serviceAccountToken"]["audience"]
        for volume in spec["volumes"]
        for source in (volume.get("projected") or {}).get("sources", [])
        if "serviceAccountToken" in source
    }
    container = next(c for c in spec["containers"] if c["name"] == name)
    env = {variable["name"]: variable.get("value") for variable in container.get("env", [])}

    assert audiences <= projected
    assert env["TEMPORAL_TOKEN_FILE"] == "/var/run/secrets/temporal/token"
    assert env["TELEMETRY_TOKEN_FILE"] == "/var/run/secrets/telemetry/token"


def test_the_local_cluster_lets_the_compose_temporal_server_review_pod_tokens(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path)
    binding = _in(
        documents, "ClusterRoleBinding", None, "agentic-dev-platform-temporal-token-review"
    )

    assert _in(documents, "ClusterRole", None, "agentic-dev-platform-token-reviewers")
    assert _in(documents, "ServiceAccount", "agentic-dev-platform", "temporal-token-review")
    assert binding is not None
    assert binding["roleRef"]["name"] == "agentic-dev-platform-token-reviewers"


def test_a_tenant_token_set_in_env_replaces_the_derived_one_for_that_tenant_only(
    tmp_path: Path,
) -> None:
    env = {
        "REPO_INTELLIGENCE_TOKEN_KEY": TOKEN_KEY,
        "REPO_INTELLIGENCE_TOKEN_BETA": "beta-ris-token",
    }
    documents = _rendered(tmp_path, _beta_files(), env, adp=ADP_ENV)

    adp = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert beta["REPO_INTELLIGENCE_TOKEN"] == "beta-ris-token"
    assert adp["REPO_INTELLIGENCE_TOKEN"] == derive_token(TOKEN_KEY, "adp")
    assert "beta-ris-token" not in adp.values()
    assert "REPO_INTELLIGENCE_TOKEN_BETA" not in beta


def test_a_new_token_key_restarts_every_tenant_worker(tmp_path: Path) -> None:
    def settings_hashes(key: str, directory: str) -> dict[str, str]:
        env = {"REPO_INTELLIGENCE_TOKEN_KEY": key}
        documents = _rendered(tmp_path / directory, _beta_files(), env, adp=ADP_ENV)
        return {
            tenant: _worker(documents, tenant)["spec"]["template"]["metadata"]["annotations"][
                k8s_render.TENANT_SETTINGS_HASH
            ]
            for tenant in ("adp", "beta")
        }

    first = settings_hashes(TOKEN_KEY, "a")

    assert first == settings_hashes(TOKEN_KEY, "b")
    assert all(hashed != first[tenant] for tenant, hashed in settings_hashes("other", "c").items())


@pytest.mark.parametrize(
    "setting",
    [
        "TENANT_MODEL_BUDGET_USD",
        "RUN_MODEL_BUDGET_USD",
        "IMPLEMENTATION_MAX_COST_USD",
        "LIMIT_GRANT_PERIOD_PERCENT",
        "MAX_CONCURRENT_RUNS",
        "LITELLM_BASE_URL",
        "LOG_LEVEL",
        "REPO_INTELLIGENCE_TOKEN",
        "REPO_INTELLIGENCE_TOKEN_KEY",
        "REPO_INTELLIGENCE_TOKEN_ADP",
    ],
)
def test_a_tenant_settings_file_holds_only_the_tenants_own_settings(
    tmp_path: Path, setting: str
) -> None:
    files = _beta_files(**{"tenants/beta.env": f"{setting}=chosen-by-beta\n"})

    with pytest.raises(ValueError, match=f"beta.env sets {setting}, which only the platform"):
        _rendered(tmp_path, files, adp=ADP_ENV)


def test_a_second_tenant_must_name_its_own_repositories(tmp_path: Path) -> None:
    files = _beta_files()
    del files["tenants/beta/repositories.yaml"]

    with pytest.raises(ValueError, match="tenant beta names no repositories"):
        _rendered(tmp_path, files, adp=ADP_ENV)


@pytest.mark.parametrize(
    ("beta_tickets", "reason"),
    [
        (_beta_tickets(prefix="tenants/adp/tickets"), "outside its folder tenants/beta/"),
        (_beta_tickets(prefix="beta/tickets/"), "outside its folder tenants/beta/"),
        (_beta_tickets(prefix="tenants/beta"), "outside its folder tenants/beta/"),
        (_beta_tickets(repo_root="/tenants/adp/rebar-tickets"), "outside its workspace"),
        (None, "outside its workspace /tenants/beta"),
    ],
)
def test_each_rebar_tenant_keeps_its_own_ticket_store(
    tmp_path: Path, beta_tickets: str | None, reason: str
) -> None:
    files = _beta_files()
    if beta_tickets is None:
        del files["tenants/beta/tickets.yaml"]
    else:
        files["tenants/beta/tickets.yaml"] = beta_tickets

    with pytest.raises(ValueError, match=reason):
        _rendered(tmp_path, files, adp=ADP_ENV)


def test_a_jira_tenant_needs_no_ticket_store(tmp_path: Path) -> None:
    files = _beta_files(
        **{"tenants/beta.env": "TICKET_BACKEND=jira\nMCP_GATEWAY_TOKEN=beta-gateway-token\n"}
    )
    del files["tenants/beta/tickets.yaml"]

    documents = _rendered(tmp_path, files, adp=ADP_ENV)

    assert _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)["TICKET_BACKEND"] == (
        "jira"
    )


def test_two_tenants_may_not_share_a_platform_intake_schedule(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="share INTAKE_SCHEDULE_ID intake"):
        _rendered(tmp_path, _beta_files(), {"INTAKE_SCHEDULE_ID": "intake"}, adp=ADP_ENV)


def test_the_tenant_template_copied_as_a_second_tenant_renders(tmp_path: Path) -> None:
    files = {
        f"tenants/beta/{path.name}": path.read_text() for path in sorted(TENANT_TEMPLATE.iterdir())
    }
    files["tenants/beta.env"] = (
        TENANT_TEMPLATE.with_name("tenant.example.env").read_text()
    ).replace("change-me-locally", "beta-gateway-token")
    files["tickets.yaml"] = ADP_TICKETS

    documents = _rendered(tmp_path, files, adp=ADP_ENV)

    bundle = _in(documents, "ConfigMap", "tenant-beta", k8s_render.TENANT_BUNDLE)
    assert bundle is not None
    assert set(bundle["data"]) == {"checks.yaml", "github.yaml", "jira.yaml", "repositories.yaml"}


def test_the_tenant_escalation_template_renders_for_two_tenants(tmp_path: Path) -> None:
    template = (TENANT_TEMPLATE / "escalation.yaml.example").read_text()
    files = _beta_files(
        **{
            "escalation.yaml": template,
            "tenants/beta/escalation.yaml": template.replace("A0000000000", "A0000000001").replace(
                "C0000000000", "C0000000001"
            ),
        }
    )

    documents = _rendered(tmp_path, files, adp=ADP_ENV)

    bundle = _in(documents, "ConfigMap", "tenant-beta", k8s_render.TENANT_BUNDLE)
    assert bundle is not None and "escalation.yaml" in bundle["data"]


def _shared_slack(channel: str) -> str:
    return (
        "config_version: 1\nchannels: [slack]\nslack:\n  app: shared\n  transport: webhook\n"
        f"  channel: {channel}\n  profile: private\n"
    )


def _own_slack(channel: str, app_id: str) -> str:
    return (
        "config_version: 1\nchannels: [slack]\nslack:\n  transport: socket\n"
        f"  channel: {channel}\n  organization_id: T1\n  app_id: {app_id}\n  profile: private\n"
    )


@pytest.mark.parametrize(
    ("adp", "beta", "refusal"),
    [
        (
            {"tenants/adp/escalation.yaml": _shared_slack("C1")},
            _shared_slack("C1"),
            "tenants adp and beta both claim slack-channel C1",
        ),
        (
            {"escalation.yaml": _own_slack("C1", "A1")},
            _shared_slack("C1"),
            "tenant adp claims slack-own-channel C1 and tenant beta claims slack-channel C1",
        ),
        (
            {"escalation.yaml": _own_slack("C1", "A1")},
            _own_slack("C2", "A1"),
            "tenants adp and beta both claim slack-app A1",
        ),
    ],
    ids=["two-bundles", "own-and-shared", "one-app"],
)
def test_the_render_refuses_two_tenants_claiming_one_value(
    tmp_path: Path, adp: dict[str, str], beta: str, refusal: str
) -> None:
    files = _beta_files(**adp, **{"tenants/beta/escalation.yaml": beta})

    with pytest.raises(ValueError, match=refusal):
        _rendered(tmp_path, files, adp=ADP_ENV)


def test_the_render_refuses_a_tenant_only_file_in_the_platform_directory(tmp_path: Path) -> None:
    from services.integration.credentials import ConfigError

    with pytest.raises(ConfigError, match=r"escalation.yaml, which only a tenant's bundle holds"):
        _rendered(tmp_path, platform_files={"escalation.yaml": _shared_slack("C1")})


def test_tenants_on_their_own_apps_may_post_to_one_channel(tmp_path: Path) -> None:
    files = _beta_files(
        **{
            "escalation.yaml": _own_slack("C1", "A1"),
            "tenants/beta/escalation.yaml": _own_slack("C1", "A2"),
        }
    )

    assert _rendered(tmp_path, files, adp=ADP_ENV)


def test_each_tenant_runs_its_own_gateway_with_only_its_own_settings(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    assert not [
        d
        for d in documents
        if d["metadata"]["name"] == "mcp-gateway"
        and d["metadata"].get("namespace") == "agentic-dev-platform"
    ]
    for tenant in ("adp", "beta"):
        namespace = f"tenant-{tenant}"
        gateway = _gateway(documents, tenant)
        spec = gateway["spec"]["template"]["spec"]
        container = spec["containers"][0]
        values = {e["name"]: e["value"] for e in container["env"] if "value" in e}
        references = [e["valueFrom"] for e in container["env"] if "valueFrom" in e] + container[
            "envFrom"
        ]

        assert spec["serviceAccountName"] == "mcp-gateway"
        assert values["TENANT"] == tenant
        assert container["envFrom"] == [{"secretRef": {"name": k8s_render.PLATFORM_ENV}}]
        assert all(
            _in(documents, kind, namespace, ref.get("name", ""))
            for reference in references
            for kind, ref in (
                ("Secret", reference.get("secretKeyRef") or reference.get("secretRef") or {}),
                (
                    "ConfigMap",
                    reference.get("configMapKeyRef") or reference.get("configMapRef") or {},
                ),
            )
            if ref
        )
        assert _in(documents, "Service", namespace, "mcp-gateway") is not None
    adp = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert adp["MCP_GATEWAY_TOKEN"] == "gateway-token"
    assert beta["MCP_GATEWAY_TOKEN"] == "beta-gateway-token"
    assert "gateway-token" not in beta.values() and "adp-token" not in beta.values()
    assert "beta-gateway-token" not in adp.values() and "beta-token" not in adp.values()


def test_each_tenant_gateway_reads_only_its_own_bundle(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV)

    def sources(tenant: str) -> list[dict]:
        volumes = _gateway(documents, tenant)["spec"]["template"]["spec"]["volumes"]
        config = next(v for v in volumes if v["name"] == k8s_render.CONFIG_VOLUME)
        return [
            source["configMap"]
            for source in config["projected"]["sources"]
            if source.get("configMap", {}).get("name") == k8s_render.TENANT_BUNDLE
        ]

    assert sources("beta") == _bundle_sources(documents, "beta")
    assert sources("beta")[0]["items"][0]["path"].startswith("tenants/beta/")
    assert sources("adp") == _bundle_sources(documents, "adp")
    assert sources("adp")[0]["items"][0]["path"].startswith("tenants/adp/")


@pytest.mark.parametrize(
    ("beta_env", "adp", "tenant"),
    [
        ("GITHUB_TOKEN=beta-token\n", ADP_ENV, "beta"),
        ("", ADP_ENV, "beta"),
        ("MCP_GATEWAY_TOKEN=beta-gateway-token\n", {**ADP_ENV, "MCP_GATEWAY_TOKEN": ""}, "adp"),
    ],
)
def test_a_tenant_without_its_own_gateway_token_is_refused(
    tmp_path: Path, beta_env: str, adp: dict[str, str], tenant: str
) -> None:
    files = _beta_files(**{"tenants/beta.env": beta_env})

    with pytest.raises(
        ValueError, match=f"tenant {tenant} has no MCP_GATEWAY_TOKEN.*tenants/{tenant}.env"
    ):
        _rendered(tmp_path, files, adp=adp)


def test_two_tenants_may_not_share_a_gateway_token(tmp_path: Path) -> None:
    files = _beta_files(**{"tenants/beta.env": "MCP_GATEWAY_TOKEN=gateway-token\n"})

    with pytest.raises(ValueError, match="tenants adp, beta share one MCP_GATEWAY_TOKEN"):
        _rendered(tmp_path, files, adp=ADP_ENV)


def test_a_new_gateway_token_restarts_only_that_tenants_gateway(tmp_path: Path) -> None:
    def hashes(token: str, directory: str) -> dict[str, str | None]:
        files = _beta_files(**{"tenants/beta.env": f"MCP_GATEWAY_TOKEN={token}\n"})
        documents = _rendered(tmp_path / directory, files, adp=ADP_ENV)
        return {
            tenant: _gateway(documents, tenant)["spec"]["template"]["metadata"]["annotations"].get(
                k8s_render.TENANT_SETTINGS_HASH
            )
            for tenant in ("adp", "beta")
        }

    first, second = hashes("beta-one", "a"), hashes("beta-two", "b")

    assert first["adp"] == second["adp"]
    assert first["beta"] != second["beta"]


def test_apply_sends_each_workload_after_the_secrets_and_config_its_pods_read() -> None:
    sent: list[str] = []

    def run(argv, **kwargs):
        sent.append(kwargs["input"])
        return process.CompletedProcess(argv, 0, "", "")

    documents = [
        {"kind": "Namespace", "metadata": {"name": "platform"}},
        {"kind": "Deployment", "metadata": {"name": "inbound-webhook"}},
        {"kind": "Secret", "metadata": {"name": "inbound-webhook-tenants"}},
        {"kind": "ConfigMap", "metadata": {"name": "inbound-webhook-tenant-config"}},
    ]

    apply(hermetic_settings(), documents, run=run)

    kinds = [document["kind"] for document in yaml.safe_load_all(sent[0])]
    assert kinds == ["Namespace", "Secret", "ConfigMap", "Deployment"]


WEBHOOK_SECRETS = {
    "GITHUB_WEBHOOK_SECRET": "adp-github-signing",
    "JIRA_WEBHOOK_SECRET": "adp-jira-signing",
}


@pytest.mark.parametrize("tenants", [("adp",), ("adp", "beta")])
def test_no_tenant_pod_receives_a_webhook_signing_secret(
    tmp_path: Path, tenants: tuple[str, ...]
) -> None:
    files = _beta_files(
        **{
            "tenants/beta.env": "MCP_GATEWAY_TOKEN=beta-gateway-token\n"
            "GITHUB_WEBHOOK_SECRET=beta-github-signing\n"
        }
    )
    if "beta" not in tenants:
        files = {name: text for name, text in files.items() if not name.startswith("tenants/")}

    documents = _rendered(tmp_path, files, adp={**ADP_ENV, **WEBHOOK_SECRETS})

    for tenant in tenants:
        values = _secret_values(documents, f"tenant-{tenant}", k8s_render.PLATFORM_ENV)
        assert not any("WEBHOOK_SECRET" in key for key in values)
        assert not {*WEBHOOK_SECRETS.values(), "beta-github-signing"} & set(values.values())
    platform = _secret_values(documents, "agentic-dev-platform", "agentic-platform")
    assert not any("webhook" in key for key in platform)
    webhook = _secret_values(documents, "agentic-dev-platform", "inbound-webhook-tenants")
    assert webhook["GITHUB_WEBHOOK_SECRET_ADP"] == "adp-github-signing"
    assert webhook["JIRA_WEBHOOK_SECRET_ADP"] == "adp-jira-signing"
    assert ("GITHUB_WEBHOOK_SECRET_BETA" in webhook) == ("beta" in tenants)


def test_no_tenant_pod_receives_the_langfuse_keys(tmp_path: Path) -> None:
    langfuse = {"LANGFUSE_PUBLIC_KEY": "pk-lf-platform", "LANGFUSE_SECRET_KEY": "sk-lf-platform"}
    documents = _rendered(tmp_path, _beta_files(), langfuse, adp=ADP_ENV)

    for namespace in ("tenant-adp", "tenant-beta", "tenant-adp-review", "tenant-beta-review"):
        values = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert not set(langfuse) & set(values), namespace
        assert not set(langfuse.values()) & set(values.values()), namespace
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert {key: platform[key] for key in langfuse} == langfuse


def test_a_tenant_worker_reaches_litellm_by_the_name_its_header_propagation_matches(
    tmp_path: Path,
) -> None:
    env = {"REBAR_LLM_BASE_URL": "http://litellm:4000", "LITELLM_BASE_URL": "http://litellm:4000"}

    documents = _rendered(tmp_path, _beta_files(), env, adp=ADP_ENV, k8s_namespace="platform")

    for tenant in ("adp", "beta"):
        values = _secret_values(documents, f"tenant-{tenant}", k8s_render.PLATFORM_ENV)
        rebar = urlsplit(values["REBAR_LLM_BASE_URL"])
        assert rebar.hostname == "litellm.platform.svc.cluster.local"
        assert (
            rebar.hostname == urlsplit(_worker_env(documents, tenant)["LITELLM_BASE_URL"]).hostname
        )
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert beta["LITELLM_BASE_URL"] == "http://litellm.platform.svc.cluster.local:4000"
    platform = _secret_values(documents, "platform", k8s_render.PLATFORM_ENV)
    assert platform["REBAR_LLM_BASE_URL"] == "http://litellm:4000"


def test_every_pod_trusts_the_local_ca_that_issues_the_litellm_certificate(
    tmp_path: Path,
) -> None:
    from cryptography import x509

    documents = _rendered(tmp_path, _beta_files(), adp=ADP_ENV, k8s_namespace="platform")

    tls = _secret_values(documents, "platform", "litellm-tls")
    leaf = x509.load_pem_x509_certificate(tls["tls.crt"].encode())
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert {"litellm", "litellm.platform.svc.cluster.local", "localhost"} <= set(
        names.get_values_for_type(x509.DNSName)
    )
    adp_ca = _in(documents, "ConfigMap", "tenant-adp-sandbox", "litellm-ca")
    beta_ca = _in(documents, "ConfigMap", "tenant-beta-sandbox", "litellm-ca")
    assert adp_ca is not None
    assert beta_ca is not None
    ca = adp_ca["data"]["ca.pem"]
    assert beta_ca["data"]["ca.pem"] == ca
    assert leaf.issuer == x509.load_pem_x509_certificate(ca.encode()).subject
    for namespace in ("platform", "tenant-adp", "tenant-beta"):
        settings = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert ca.strip() in settings["PLATFORM_CA_PEM"]
        assert settings["TEMPORAL_TLS_CA"].strip() == ca.strip()
    local_ca = _in(documents, "ConfigMap", "platform", "local-ca")
    assert local_ca is not None
    assert local_ca["data"]["ca.pem"] == ca


def test_the_cluster_reaches_the_compose_services_over_tls(tmp_path: Path) -> None:
    documents = _rendered(
        tmp_path,
        adp=ADP_ENV,
        env={"SANDBOX_TRANSFER_ENDPOINT_URL": "https://minio:9000", "PGSSLMODE": "verify-full"},
    )

    endpoints = _named(documents, "ConfigMap", "agentic-platform")["data"]
    assert endpoints["repo_intelligence_url"] == "https://host.docker.internal:8120"
    tenant = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    assert tenant["SANDBOX_TRANSFER_ENDPOINT_URL"] == "https://host.docker.internal:9090"
    assert tenant["PGSSLMODE"] == "verify-full"
    webhook = _named(documents, "Deployment", "inbound-webhook")["spec"]["template"]["spec"]
    references = {
        e["name"]: e["valueFrom"]["secretKeyRef"]
        for e in webhook["containers"][0]["env"]
        if "secretKeyRef" in e.get("valueFrom", {})
    }
    for name in ("TEMPORAL_TLS_SERVER_NAME", "TEMPORAL_TLS_CA", "PGSSLMODE", "PLATFORM_CA_PEM"):
        assert references[name] == {"name": k8s_render.PLATFORM_ENV, "key": name}


def test_a_local_sandbox_admits_only_its_tenants_worker_on_the_tls_port(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, adp=ADP_ENV)

    ingress = _in(documents, "NetworkPolicy", "tenant-adp-sandbox", "openhands-sandbox-ingress")
    assert ingress is not None
    [rule] = ingress["spec"]["ingress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 8443}]
    [peer] = rule["from"]
    assert peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "tenant-adp"
    assert peer["podSelector"]["matchLabels"]["app.kubernetes.io/name"] == "activity-worker"


SLACK_ENV = {
    "SLACK_BOT_TOKEN": "xoxb-adp",
    "SLACK_APP_TOKEN": "xapp-adp",
    "ESCALATION_ACTION_KEY": "adp-action-key",
    "SLACK_SIGNING_SECRET": "adp-slack-signing",
}
BETA_SLACK = (
    "MCP_GATEWAY_TOKEN=beta-gateway-token\nSLACK_BOT_TOKEN=xoxb-beta\nSLACK_APP_TOKEN=xapp-beta\n"
    "ESCALATION_ACTION_KEY=beta-action-key\nSLACK_SIGNING_SECRET=beta-slack-signing\n"
)


def test_each_tenants_slack_credentials_reach_only_its_own_worker(tmp_path: Path) -> None:
    files = _beta_files(**{"tenants/beta.env": BETA_SLACK})

    documents = _rendered(tmp_path, files, adp={**ADP_ENV, **SLACK_ENV})

    adp = _secret_values(documents, "tenant-adp", k8s_render.PLATFORM_ENV)
    beta = _secret_values(documents, "tenant-beta", k8s_render.PLATFORM_ENV)
    assert (adp["SLACK_BOT_TOKEN"], adp["SLACK_APP_TOKEN"], adp["ESCALATION_ACTION_KEY"]) == (
        "xoxb-adp",
        "xapp-adp",
        "adp-action-key",
    )
    assert (beta["SLACK_BOT_TOKEN"], beta["SLACK_APP_TOKEN"], beta["ESCALATION_ACTION_KEY"]) == (
        "xoxb-beta",
        "xapp-beta",
        "beta-action-key",
    )
    for pod_env in (adp, beta):
        assert not any(key.startswith("SLACK_SIGNING_SECRET") for key in pod_env)
    platform = _secret_values(documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV)
    assert "SLACK_SIGNING_SECRET" not in platform


@pytest.mark.parametrize("setting", ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ESCALATION_ACTION_KEY"])
def test_two_tenants_may_not_share_a_slack_credential(tmp_path: Path, setting: str) -> None:
    beta = BETA_SLACK.replace(f"{setting}=", f"{setting}=shared-{setting}\n#")
    adp = {**ADP_ENV, **SLACK_ENV, setting: f"shared-{setting}"}
    files = _beta_files(**{"tenants/beta.env": beta})

    with pytest.raises(ValueError, match=f"share one {setting}"):
        _rendered(tmp_path, files, adp=adp)


EXTERNAL_REGISTRY = (
    "config_version: 1\nmode: external\ncredential:\n  username: platform-puller\n"
    "mirrors:\n  docker.io: registry.example/docker-remote\n"
)
BOT_TOKEN = {"REGISTRY_BOT_TOKEN": "registry-bot-token"}


def test_an_external_registry_without_the_broker_bot_token_fails_the_render(
    tmp_path: Path,
) -> None:
    files = {"registries.yaml": EXTERNAL_REGISTRY}

    with pytest.raises(ValueError, match="sets no REGISTRY_BOT_TOKEN"):
        _rendered(tmp_path / "a", files, adp=ADP_ENV)
    _rendered(tmp_path / "b", files, BOT_TOKEN, adp=ADP_ENV)


def test_a_tenant_registries_file_that_names_a_credential_fails_the_render(
    tmp_path: Path,
) -> None:
    files = {
        "registries.yaml": EXTERNAL_REGISTRY,
        "tenants/adp/registries.yaml": "config_version: 1\ncredential:\n  username: adp-reader\n",
    }

    with pytest.raises(ValueError, match="tenant adp: a tenant registries.yaml may not set"):
        _rendered(tmp_path, files, BOT_TOKEN, adp=ADP_ENV)


def test_no_tenant_pod_receives_a_registry_token(tmp_path: Path) -> None:
    files = _beta_files(**{"registries.yaml": EXTERNAL_REGISTRY})
    documents = _rendered(tmp_path, files, BOT_TOKEN, adp=ADP_ENV)

    for namespace in ("tenant-adp", "tenant-adp-review", "tenant-beta", "tenant-beta-review"):
        values = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert not {"REGISTRY_TOKEN", "REGISTRY_BOT_TOKEN"} & set(values), namespace
        assert BOT_TOKEN["REGISTRY_BOT_TOKEN"] not in values.values(), namespace
    config = _in(documents, "ConfigMap", "agentic-dev-platform", k8s_render.TENANT_BROKER_CONFIG)
    assert config is not None and "registries.yaml" in config["data"]


def _validation_pod(documents: list[dict], namespace: str = "agentic-dev-platform") -> dict:
    cronjob = next(
        d
        for d in documents
        if d["kind"] == "CronJob"
        and d["metadata"]["name"] == "deployment-validate"
        and d["metadata"]["namespace"] == namespace
    )
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def test_the_validation_cronjob_runs_every_tenant_daily_on_the_build_image(tmp_path: Path) -> None:
    documents = _rendered(tmp_path)

    cronjob = _named(documents, "CronJob", "deployment-validate")
    pod = _validation_pod(documents)
    container = pod["containers"][0]
    assert cronjob["spec"]["schedule"] == "0 14 * * *"
    assert container["image"] == "agentic-dev-platform-local:0.3.0.1"
    assert container["args"][-2:] == ["--all-tenants", "--alert-failures"]
    assert pod["serviceAccountName"] == "deployment-validate"
    assert _named(documents, "ServiceAccount", "deployment-validate")["metadata"]["namespace"] == (
        "agentic-dev-platform"
    )
    assert {
        "name": "AWS_CREDENTIALS_FILE",
        "value": "/var/run/aws-credentials/credentials.json",
    } in (container["env"])
    session = next(v for v in pod["volumes"] if v["name"] == "aws-credentials")
    assert session["secret"] == {"secretName": "aws-credentials", "optional": True}
    platform_env = _named(documents, "Secret", "agentic-platform-env")
    assert platform_env["metadata"]["namespace"] == "agentic-dev-platform"
    assert base64.b64decode(platform_env["data"]["TENANTS"]).decode() == "adp"


@pytest.mark.parametrize("smtp_host", ["mailpit", "host.docker.internal"])
def test_the_validation_cronjob_reaches_the_administrator_email_on_mailpit(
    tmp_path: Path, smtp_host: str
) -> None:
    env = {
        "SMTP_HOST": smtp_host,
        "SMTP_PORT": "1025",
        "ALERT_EMAIL_FROM": "adp@example.test",
        "ALERT_EMAIL_TO": "oncall@example.test",
    }
    documents = _rendered(tmp_path, env=env)

    container = _validation_pod(documents)["containers"][0]
    assert {"secretRef": {"name": "agentic-platform-env"}} in container["envFrom"]
    platform_env = _named(documents, "Secret", "agentic-platform-env")
    delivered = {
        key: base64.b64decode(platform_env["data"][key]).decode()
        for key in ("SMTP_HOST", "SMTP_PORT", "ALERT_EMAIL_FROM", "ALERT_EMAIL_TO")
    }
    assert delivered == {**env, "SMTP_HOST": "host.docker.internal"}


def test_the_validation_cronjob_follows_the_platform_namespace(tmp_path: Path) -> None:
    documents = _rendered(tmp_path, k8s_namespace="adp-platform")

    assert _validation_pod(documents, "adp-platform")["containers"][0]["image"].endswith(":0.3.0.1")


def test_the_webhook_and_the_validation_job_present_a_posting_service_token(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path)

    webhook = _named(documents, "Deployment", "inbound-webhook")["spec"]["template"]["spec"]
    for pod in (webhook, _validation_pod(documents)):
        env = {entry["name"]: entry.get("value") for entry in pod["containers"][0]["env"]}
        assert env["SLACK_POSTING_URL"] == "https://slack-poster:8160"
        mounts = {mount["name"] for mount in pod["containers"][0]["volumeMounts"]}
        assert {"slack-posting-token", "slack-poster-ca"} <= mounts


class _PruneDocker:
    """Records the Docker API calls of a prune against fixed host and node image listings."""

    def __init__(self, host: list[str], node_images: list[dict], used: list[str]) -> None:
        self.host, self.node_images, self.used = host, node_images, used
        self.calls: list[list[str]] = []

    def images(self):
        return [{"RepoTags": [reference]} for reference in self.host]

    def remove_image(self, reference, force=False):
        self.calls.append(["rm", reference])

    def exec(self, node, command):
        self.calls.append(["exec", node, *command])
        if command[-3:] == ["images", "-o", "json"]:
            out = json.dumps({"images": self.node_images})
        elif "ps" in command:
            out = json.dumps({"containers": [{"imageRef": ref} for ref in self.used]})
        else:
            out = ""
        return SimpleNamespace(exit_code=0, stdout=out, stderr="")

    def prune_images(self):
        self.calls.append(["prune"])

    def prune_build_cache(self, max_used_space=""):
        self.calls.append(["builder-prune", max_used_space])


def _prune(load: str, host: list[str], node_images: list[dict], used: list[str]) -> list[list]:
    node = {"metadata": {"name": "desktop-control-plane"}}
    kube = _Kube({("node", "", "desktop-control-plane"): node})
    docker = _PruneDocker(host, node_images, used)
    k8s_cluster.prune_build_images(
        hermetic_settings(k8s_image_load=load, k8s_image_load_target="desktop"),
        {"b3", "b2"},
        cast(Any, kube),
        cast(Any, docker),
    )
    return [list(call) for call in kube.calls] + docker.calls


def test_a_reload_removes_other_builds_images_and_the_build_cache_and_keeps_used_ones() -> None:
    lib = "docker.io/library"
    calls = _prune(
        "shared",
        [
            "agentic-dev-platform-local:b1",
            "agentic-dev-platform-local:b2",
            "agentic-dev-platform-litellm:b3",
            "agentic-dev-platform-opa:HEAD_c3ee640f",
            "agentic-dev-platform-workflow-worker:latest",
            "agent-server-go:0.3.0-255a47490865",
        ],
        [
            {"id": "sha256:old", "repoTags": [f"{lib}/agentic-dev-platform-local:b1"]},
            {"id": "sha256:kept", "repoTags": [f"{lib}/agentic-dev-platform-opa:b2"]},
            {"id": "sha256:busy", "repoTags": [f"{lib}/agentic-dev-platform-litellm:b0"]},
            {
                "id": "sha256:shared",
                "repoTags": [
                    f"{lib}/agentic-dev-platform-local:b0",
                    f"{lib}/agentic-dev-platform-local:b3",
                ],
            },
            {"id": "sha256:sandbox", "repoTags": [f"{lib}/agent-server-go:0.3.0-255a47490865"]},
            {"id": "sha256:digest-only", "repoTags": []},
        ],
        ["sha256:busy"],
    )

    removed = [call[1] for call in calls if call[0] == "rm"]
    assert removed == ["agentic-dev-platform-local:b1", "agentic-dev-platform-opa:HEAD_c3ee640f"]
    assert [
        "exec",
        "desktop-control-plane",
        "crictl",
        "--timeout",
        "120s",
        "rmi",
        "sha256:old",
    ] in calls
    assert calls[-2:] == [["prune"], ["builder-prune", "20GB"]]


def test_a_cluster_that_pulls_from_a_registry_prunes_only_the_host() -> None:
    calls = _prune("registry", ["agentic-dev-platform-local:b1"], [], [])

    assert not any("crictl" in call or "node" in call for call in calls)
    assert calls[-1][0] == "builder-prune"


def _pod_template(*images: str, init: str = "") -> dict:
    spec: dict = {"containers": [{"image": image} for image in images]}
    if init:
        spec["initContainers"] = [{"image": init}]
    return {"template": {"spec": spec}}


def test_the_builds_the_cluster_runs_are_read_from_its_deployments_and_cron_jobs() -> None:
    kube = _Kube(
        {
            ("deployment", "ns", "worker"): {
                "spec": _pod_template(
                    "agentic-dev-platform-local:b1",
                    "agentic-dev-platform-opa:b1",
                    init="docker.io/kindest/kindnetd:v2",
                )
            },
            ("deployment", "ns", "sandbox"): {
                "spec": _pod_template("agent-server-go@sha256:" + "a" * 64)
            },
            ("cronjob", "ns", "validate"): {
                "spec": {
                    "jobTemplate": {
                        "spec": _pod_template("registry.example/agentic-dev-platform-litellm:b0")
                    }
                }
            },
        }
    )

    assert k8s_cluster.live_builds(cast(Any, kube)) == {"b1", "b0"}


def test_a_cluster_that_cannot_be_read_names_no_running_build() -> None:
    assert k8s_cluster.live_builds(cast(Any, _Kube(unreachable=True))) == set()


def test_the_template_writer_reads_every_tenant_bundle_and_no_tenant_settings(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path, _beta_files())
    writer = _in(documents, "Deployment", "agentic-dev-platform", "sandbox-template-writer")
    assert writer is not None

    [volume] = [
        v for v in writer["spec"]["template"]["spec"]["volumes"] if v["name"] == "platform-config"
    ]
    sources = {s["configMap"]["name"]: s["configMap"] for s in volume["projected"]["sources"]}
    assert set(sources) == {
        "sandbox-template-writer-config",
        "tenant-config-adp",
        "tenant-config-beta",
    }
    beta = _in(documents, "ConfigMap", "agentic-dev-platform", "tenant-config-beta")
    assert beta is not None and "repositories.yaml" in beta["data"]
    assert {item["path"] for item in sources["tenant-config-beta"]["items"]} == {
        f"tenants/beta/{name}" for name in beta["data"]
    }
    platform = _in(documents, "ConfigMap", "agentic-dev-platform", "sandbox-template-writer-config")
    assert platform is not None and set(platform["data"]) <= {
        "image_policy.yaml",
        "registries.yaml",
    }
    container = writer["spec"]["template"]["spec"]["containers"][0]
    assert container["envFrom"] == [{"secretRef": {"name": "agentic-platform-env"}}]
    assert "GITHUB_TOKEN" not in _secret_values(
        documents, "agentic-dev-platform", k8s_render.PLATFORM_ENV
    )


def test_a_reload_builds_only_the_images_the_platform_ecr_does_not_supply(monkeypatch):
    from scripts import image_reuse, publish_platform_images

    built = []
    monkeypatch.setattr(image_reuse, "reuse_source", lambda arch, log: "ecr")
    monkeypatch.setattr(
        image_reuse,
        "reuse",
        lambda images, source: {name for name in images if source == "ecr"} - {"litellm"},
    )
    monkeypatch.setattr(
        publish_platform_images,
        "build_locally",
        lambda images, arch, root, run: built.extend(spec.name for spec, _, _ in images),
    )
    settings = hermetic_settings(k8s_image_load="shared")

    images = k8s_cluster.build_images(settings, "b1")

    assert built == ["platform", "litellm"]
    assert len(images) == 3


DATABASE_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://platform_app:platform-pw@postgres:5432/agent_platform",
    "ALEMBIC_DATABASE_URL": "postgresql+psycopg://platform:superuser-pw@postgres:5432/agent_platform",
    "POSTGRES_USER": "platform",
    "POSTGRES_PASSWORD": "superuser-pw",
}


def test_each_tenant_pod_connects_as_its_own_database_role_and_holds_no_platform_one(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path, env=DATABASE_ENV, adp={**ADP_ENV, "PGPASSWORD": "adp-db-pw"})

    for namespace, name in (
        ("tenant-adp", "activity-worker"),
        ("tenant-adp", "mcp-gateway"),
        ("tenant-adp-review", "review-worker"),
    ):
        deployment = _in(documents, "Deployment", namespace, name)
        assert deployment is not None, name
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        settings = _secret_values(documents, namespace, k8s_render.PLATFORM_ENV)
        assert env["PGUSER"] == "tenant_adp", name
        assert settings["PGPASSWORD"] == "adp-db-pw", name
        assert settings["DATABASE_URL"] == (
            "postgresql+asyncpg://host.docker.internal:5432/agent_platform"
        ), name
        assert not {"ALEMBIC_DATABASE_URL", "POSTGRES_USER", "POSTGRES_PASSWORD"} & set(settings)
        assert not {"platform-pw", "superuser-pw"} & {*settings.values(), *env.values()}, name


def test_the_platform_pods_connect_as_the_platform_login_and_litellm_as_its_database_owner(
    tmp_path: Path,
) -> None:
    documents = _rendered(tmp_path, env=DATABASE_ENV)
    workload = _secret_values(documents, "agentic-dev-platform", "agentic-platform")

    assert urlsplit(workload["database_url"]).username == "platform_app"
    assert urlsplit(workload["litellm_database_url"]).username == "platform"
    assert urlsplit(workload["litellm_database_url"]).password == "superuser-pw"


def test_tenant_workers_and_gateways_present_a_coordination_token_to_the_platform_service(
    tmp_path: Path,
) -> None:
    from cryptography import x509

    documents = _rendered(tmp_path, env={"COORDINATION_SHARED_SECRET": "retired"})

    for name in ("activity-worker", "mcp-gateway"):
        pod = _in(documents, "Deployment", "tenant-adp", name)
        assert pod is not None
        spec = pod["spec"]["template"]["spec"]
        [container] = [c for c in spec["containers"] if c["name"] == name]
        env = {variable["name"]: variable.get("value") for variable in container["env"]}
        mounts = {mount["name"]: mount["mountPath"] for mount in container["volumeMounts"]}
        [volume] = [v for v in spec["volumes"] if v["name"] == "coordination-token"]
        assert volume["projected"]["sources"] == [
            {
                "serviceAccountToken": {
                    "audience": "coordination",
                    "expirationSeconds": 600,
                    "path": "token",
                }
            }
        ]
        assert env["COORDINATION_TOKEN_FILE"] == f"{mounts['coordination-token']}/token"
    assert _in(documents, "Deployment", "agentic-dev-platform", "coordination") is not None
    pem = base64.b64decode(_named(documents, "Secret", "coordination-tls")["data"]["tls.crt"])
    names = x509.load_pem_x509_certificate(pem).extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    )
    assert "coordination.agentic-dev-platform.svc.cluster.local" in (
        names.value.get_values_for_type(x509.DNSName)
    )
    assert set(_secret_values(documents, "agentic-dev-platform", "agentic-platform")) == {
        "database_url",
        "litellm_database_url",
    }
    endpoints = _in(documents, "ConfigMap", "agentic-dev-platform", "agentic-platform")
    assert endpoints is not None
    assert endpoints["data"]["coordination_url"] == (
        "https://coordination.agentic-dev-platform.svc.cluster.local:8130"
    )
