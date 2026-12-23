"""The AWS overlay becomes one environment's manifests from the eks-deployer inputs."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import eks_render
from scripts.tenant_render import GATEWAY_INGRESS_GROUP, RETIRED
from services import process

REPOSITORY = Path(__file__).resolve().parents[2]
OVERLAY = REPOSITORY / "deploy" / "kubernetes" / "aws"
ECR = "999999999999.dkr.ecr.us-west-2.amazonaws.com/agentic-platform"

pytestmark = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl renders it")


PLATFORM_CA = "-----BEGIN CERTIFICATE-----\nplatform-ca\n-----END CERTIFICATE-----"


def _inputs() -> dict[str, Any]:
    keys = {
        "database_platform_app",
        "database_litellm",
        "coordination_tls",
        "litellm_master_key",
        "litellm_tls",
        "model_key_derivation_secret",
        "slack_platform_action_key",
        "tenant_broker_tls",
        "authorship_signing_key",
        "github_token",
        "jira_api_token",
        "jira_pat",
        "slack_webhook_url",
        "registry_token",
        "langfuse_public_key",
        "langfuse_secret_key",
        "temporal_ca",
    }
    return {
        "images": {
            "platform": f"{ECR}/platform:1@sha256:{'a' * 64}",
            "opa": f"{ECR}/opa:1@sha256:{'b' * 64}",
            "litellm": f"{ECR}/litellm:1@sha256:{'c' * 64}",
        },
        "image_settings": {
            name: f"{ECR}/{name.lower()}:1"
            for name in (
                "OPENHANDS_AGENT_SERVER_IMAGE",
                "SANDBOX_TLS_SIDECAR_IMAGE",
                "GATE_ENGINE_BUILDER_IMAGE",
                "SEMGREP_IMAGE",
                "TRIVY_IMAGE",
                "OSV_SCANNER_IMAGE",
            )
        },
        "settings": {
            "LANGFUSE_HOST": "https://langfuse.example.internal",
            "LITELLM_DATABASE_HOST": "aurora.cluster-x.us-west-2.rds.amazonaws.com",
            "LITELLM_DATABASE_PORT": "5432",
        },
        "platform_environment": {
            "DATABASE_URL": "postgresql+asyncpg://db:5432/agent_platform",
            "PLATFORM_CA_PEM": PLATFORM_CA,
        },
        "environment_config": {
            "repositories.yaml": "version: 1\n",
            "platform-escalation.yaml": "config_version: 1\n",
        },
        "security_groups": {
            "cluster": "sg-c",
            "temporal_client": "sg-t",
            "internal_client": "sg-i",
        },
        "secrets": {key: f"arn:aws:secretsmanager:us-west-2:9:secret:{key}" for key in keys},
        "tenants": [_tenant("adp")],
        "model_limits": {
            "monthly_budget_usd": 250,
            "rpm_limit": 0,
            "tpm_limit": 200000,
            "run_budget_usd": 2.5,
        },
        "sandbox_quota": {"requests.cpu": "8", "pods": "20"},
        "vpc_cidr": "10.42.0.0/16",
        "service_cidr": "10.100.0.0/16",
        "gate_egress_cidrs": ["10.42.1.0/24", "52.216.0.0/15"],
        "ingress": {
            "webhook_certificate_arn": "arn:aws:acm:us-west-2:9:certificate/webhook",
            "mcp_gateway_certificate_arn": "",
            "mcp_gateway_client_cidrs": [],
        },
    }


def _tenant(name: str) -> dict[str, Any]:
    own = (
        "github_token",
        "jira_api_token",
        "jira_pat",
        "authorship_signing_key",
        "registry_token",
        "mcp_gateway_token",
        "review_signing_key",
    )
    return {
        "name": name,
        "workspace_volume_handle": f"fs-1::fsap-{name}",
        "rebar_roles": {
            "reader": f"arn:aws:iam::9:role/{name}-r",
            "writer": f"arn:aws:iam::9:role/{name}-w",
        },
        "secrets": {
            key: f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{name}/{key}" for key in own
        },
        "platform_secrets": [
            "database_platform_app",
            "litellm_master_key",
            "temporal_ca",
        ],
        "settings": {"TICKET_BACKEND": "rebar"},
        "config_bucket": "agentic-platform-tenant-config-abc",
    }


@pytest.fixture(scope="module")
def overlay() -> list[dict[str, Any]]:
    rendered = process.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(OVERLAY)],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [document for document in yaml.safe_load_all(rendered) if document]


def _named(documents, kind: str, name: str, namespace: str | None = None) -> dict[str, Any]:
    return next(
        d
        for d in documents
        if d["kind"] == kind
        and d["metadata"]["name"] == name
        and (namespace is None or d["metadata"].get("namespace", "") == namespace)
    )


def test_every_synthetic_value_is_replaced(overlay) -> None:
    documents, skipped = eks_render.render(overlay, _inputs(), REPOSITORY)
    text = json.dumps(documents)

    assert skipped == []
    assert "123456789012" not in text
    assert "fs-00000000000000000" not in text
    assert "sg-0000000000000000" not in text
    assert "agentic-platform/external/" not in text
    assert '"10.0.0.0/16"' not in text and '"172.20.0.0/16"' not in text
    volume = _named(documents, "PersistentVolume", "tenant-adp-workspace")
    assert volume["spec"]["csi"]["volumeHandle"] == "fs-1::fsap-adp"
    groups = _named(documents, "SecurityGroupPolicy", "temporal-clients", "tenant-adp")["spec"]
    assert groups["securityGroups"]["groupIds"] == ["sg-c", "sg-t", "sg-i"]
    profiles = _named(documents, "ConfigMap", "rebar-store-aws-config", "tenant-adp")["data"]
    assert "role_arn = arn:aws:iam::9:role/adp-w" in profiles["config"]
    assert "credential_source = EcsContainer" in profiles["config"]


def test_each_container_runs_the_published_image(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    images = {
        container["name"]: container["image"]
        for document in documents
        if document["kind"] == "Deployment"
        for container in [
            *document["spec"]["template"]["spec"].get("initContainers", []),
            *document["spec"]["template"]["spec"]["containers"],
        ]
    }

    assert images["activity-worker"] == images["mcp-gateway"] == _inputs()["images"]["platform"]
    assert images["opa"] == _inputs()["images"]["opa"]
    assert images["litellm"] == _inputs()["images"]["litellm"]


def test_each_tls_health_probe_names_the_ca_it_trusts(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    probed = {
        container["name"]: {entry["name"] for entry in container.get("env", [])}
        for document in documents
        if document["kind"] == "Deployment"
        for container in document["spec"]["template"]["spec"]["containers"]
        if "--tls" in (container.get("livenessProbe", {}).get("exec", {}).get("command") or [])
    }

    assert {"tenant-broker", "coordination"} <= probed.keys()
    assert [name for name, env in probed.items() if "SERVER_TLS_CA_FILE" not in env] == []


def test_providers_name_the_secret_arns_and_leave_out_unset_ones(overlay) -> None:
    documents, skipped = eks_render.render(
        overlay, _inputs(), REPOSITORY, omit_secrets=["adp:github_token"]
    )
    provider = _named(documents, "SecretProviderClass", "activity-worker", "tenant-adp")
    activity = json.loads(provider["spec"]["parameters"]["objects"])
    names = [entry["objectName"] for entry in activity]

    assert skipped == ["tenant-adp:GITHUB_TOKEN"]
    assert "arn:aws:secretsmanager:us-west-2:9:secret:temporal_ca" in names
    assert "arn:aws:secretsmanager:us-west-2:9:secret:tenants/adp/jira_pat" in names
    assert not [name for name in names if name.endswith("github_token")]
    assert not [name for name in names if name.endswith("slack_webhook_url")]


def test_litellm_reads_its_own_database_credential_over_verified_tls(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    provider = _named(documents, "SecretProviderClass", "litellm")
    objects = json.loads(provider["spec"]["parameters"]["objects"])
    database = next(e for e in objects if e["objectName"].endswith("database_litellm"))
    litellm = _named(documents, "Deployment", "litellm")["spec"]["template"]["spec"]
    container = next(c for c in litellm["containers"] if c["name"] == "litellm")
    env = {e["name"]: e for e in container["env"]}
    eks = _named(documents, "ConfigMap", "agentic-platform-eks")["data"]

    assert [p["objectAlias"] for p in database["jmesPath"]] == [
        "DATABASE_USERNAME",
        "DATABASE_PASSWORD",
    ]
    assert not [e for e in objects if e["objectName"].endswith("database_platform_app")]
    assert "DATABASE_URL" not in env
    assert env["DATABASE_HOST"]["valueFrom"]["configMapKeyRef"]["key"] == "LITELLM_DATABASE_HOST"
    assert env["DATABASE_PORT"]["valueFrom"]["configMapKeyRef"]["key"] == "LITELLM_DATABASE_PORT"
    assert eks["LITELLM_DATABASE_HOST"] == "aurora.cluster-x.us-west-2.rds.amazonaws.com"
    assert eks["LITELLM_DATABASE_PORT"] == "5432"
    assert env["DATABASE_NAME"]["value"] == "litellm"
    assert env["DATABASE_SSLMODE"]["value"] == "verify-full"
    assert env["DATABASE_SSLROOTCERT"]["value"] == "/etc/ssl/rds-global-bundle.pem"


def test_an_ingress_without_a_certificate_is_left_out(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"][0]["mcp_gateway_host"] = "mcp-adp.mcp.example.internal"
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    ingresses = {d["metadata"]["name"]: d for d in documents if d["kind"] == "Ingress"}
    gateway = _named(documents, "Deployment", "mcp-gateway", "tenant-adp")
    env = {e["name"]: e.get("value") for e in _containers(gateway)[0]["env"]}

    assert list(ingresses) == ["inbound-webhook"]
    annotations = ingresses["inbound-webhook"]["metadata"]["annotations"]
    assert annotations["alb.ingress.kubernetes.io/certificate-arn"].endswith("/webhook")
    assert env["MCP_ALLOWED_HOSTS"] == ""
    assert "mcp.internal.example" not in json.dumps(documents)


def _exposed_gateways(*tenants: str) -> dict[str, Any]:
    inputs = _inputs()
    inputs["tenants"] = [_tenant(tenant) for tenant in tenants]
    for entry in inputs["tenants"]:
        entry["mcp_gateway_host"] = f"mcp-{entry['name']}.mcp.example.internal"
    inputs["ingress"]["mcp_gateway_certificate_arn"] = "arn:aws:acm:us-west-2:9:certificate/mcp"
    inputs["ingress"]["mcp_gateway_client_cidrs"] = ["10.42.21.0/24"]
    return inputs


def test_each_tenant_gateway_is_named_and_admits_only_its_own_host(overlay) -> None:
    documents, _ = eks_render.render(overlay, _exposed_gateways("adp", "payments"), REPOSITORY)

    for tenant in ("adp", "payments"):
        namespace = f"tenant-{tenant}"
        host = f"mcp-{tenant}.mcp.example.internal"
        gateway = _named(documents, "Deployment", "mcp-gateway", namespace)
        env = {e["name"]: e.get("value") for e in _containers(gateway)[0]["env"]}
        ingress = _named(documents, "Ingress", "mcp-gateway", namespace)
        annotations = ingress["metadata"]["annotations"]

        assert env["MCP_ALLOWED_HOSTS"] == f"{host},{host}:443"
        assert [rule["host"] for rule in ingress["spec"]["rules"]] == [host]
        assert annotations["alb.ingress.kubernetes.io/inbound-cidrs"] == "10.42.21.0/24"
        assert annotations["alb.ingress.kubernetes.io/certificate-arn"].endswith("/mcp")
        assert annotations["alb.ingress.kubernetes.io/group.name"] == GATEWAY_INGRESS_GROUP
        assert ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"] == {
            "name": "mcp-gateway",
            "port": {"name": "http"},
        }
    assert "mcp.internal.example" not in json.dumps(documents)
    assert "elb.amazonaws.com" not in json.dumps(documents)
    assert not [
        d
        for d in documents
        if d["metadata"]["name"] == "mcp-gateway"
        and d["metadata"].get("namespace") == "agentic-dev-platform"
    ]


def test_a_gateway_ingress_without_a_host_name_is_refused(overlay) -> None:
    inputs = _exposed_gateways("adp", "payments")
    del inputs["tenants"][1]["mcp_gateway_host"]

    with pytest.raises(eks_render.RenderError, match="payments mcp-gateway Ingress has no host"):
        eks_render.render(overlay, inputs, REPOSITORY)


def _containers(deployment: dict[str, Any]) -> list[dict[str, Any]]:
    return deployment["spec"]["template"]["spec"]["containers"]


def test_each_tenant_runs_its_own_gateway_as_the_gateway_service_account(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    gateways = [
        d for d in documents if d["kind"] == "Deployment" and d["metadata"]["name"] == "mcp-gateway"
    ]

    assert sorted(d["metadata"]["namespace"] for d in gateways) == ["tenant-adp", "tenant-payments"]
    for gateway in gateways:
        namespace = gateway["metadata"]["namespace"]
        tenant = namespace.removeprefix("tenant-")
        spec = gateway["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for e in _containers(gateway)[0]["env"]}
        volumes = {v["name"]: v for v in spec["volumes"]}
        service = _named(documents, "Service", "mcp-gateway", namespace)

        assert spec["serviceAccountName"] == "mcp-gateway"
        assert _named(documents, "ServiceAccount", "mcp-gateway", namespace)
        assert spec["automountServiceAccountToken"] is False
        assert env["TENANT"] == tenant
        assert (
            gateway["spec"]["template"]["metadata"]["labels"]["agentic-dev-platform/tenant"]
            == tenant
        )
        assert volumes["secrets"]["csi"]["volumeAttributes"]["secretProviderClass"] == "mcp-gateway"
        assert service["spec"]["selector"] == {"app.kubernetes.io/name": "mcp-gateway"}


def test_a_tenant_gateway_mounts_only_its_tenants_credentials(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    for tenant in inputs["tenants"]:
        tenant["secrets"]["repo_intelligence_token"] = (
            f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{tenant['name']}/repo_intelligence_token"
        )
    documents, skipped = eks_render.render(overlay, inputs, REPOSITORY)

    assert skipped == []
    for tenant, other in (("adp", "payments"), ("payments", "adp")):
        provider = _named(documents, "SecretProviderClass", "mcp-gateway", f"tenant-{tenant}")
        objects = {
            entry["objectAlias"]: entry["objectName"]
            for entry in json.loads(provider["spec"]["parameters"]["objects"])
        }
        own = f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{tenant}/"

        assert sorted(objects) == [
            "GITHUB_TOKEN",
            "JIRA_API_TOKEN",
            "JIRA_PAT",
            "MCP_GATEWAY_TOKEN",
            "REPO_INTELLIGENCE_TOKEN",
        ]
        assert objects["MCP_GATEWAY_TOKEN"] == f"{own}mcp_gateway_token"
        assert objects["REPO_INTELLIGENCE_TOKEN"] == f"{own}repo_intelligence_token"
        assert objects["GITHUB_TOKEN"] == f"{own}github_token"
        assert not [name for name in objects.values() if f"/{other}/" in name]


def test_a_tenant_gateway_is_admitted_from_the_vpc_and_reaches_the_platform(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    targets = _named(documents, "NetworkPolicy", "mcp-gateway-load-balancer-targets", "tenant-adp")
    groups = _named(documents, "SecurityGroupPolicy", "internal-clients", "tenant-adp")
    baseline = _named(documents, "NetworkPolicy", "platform-baseline", "tenant-adp")
    egress_ports = {
        port["port"] for rule in baseline["spec"]["egress"] for port in rule.get("ports", [])
    }

    assert targets["spec"]["podSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "mcp-gateway"}
    }
    assert targets["spec"]["ingress"] == [
        {
            "from": [{"ipBlock": {"cidr": "10.42.0.0/16"}}],
            "ports": [{"port": 8150, "protocol": "TCP"}],
        }
    ]
    assert groups["spec"]["podSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "mcp-gateway"}
    }
    assert groups["spec"]["securityGroups"]["groupIds"] == ["sg-c", "sg-i"]
    assert baseline["spec"]["podSelector"] == {}
    assert {5432, 443} <= egress_ports


def _broker_address_rules(documents) -> list[dict[str, Any]]:
    policy = _named(documents, "NetworkPolicy", "tenant-broker-ingress", "agentic-dev-platform")
    return [
        rule
        for rule in policy["spec"]["ingress"]
        if any("ipBlock" in peer for peer in rule["from"])
    ]


def test_the_broker_binding_names_its_target_group_and_admits_only_the_balancer_subnets(
    overlay,
) -> None:
    arn = "arn:aws:elasticloadbalancing:us-west-2:9:targetgroup/agentic-tenant-broker/abc"
    inputs = {
        **_inputs(),
        "tenant_broker_target_group_arn": arn,
        "tenant_broker_load_balancer_cidrs": ["10.42.1.0/24", "10.42.2.0/24"],
    }

    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    binding = _named(documents, "TargetGroupBinding", "tenant-broker", "agentic-dev-platform")
    assert binding["spec"]["targetGroupARN"] == arn
    assert _broker_address_rules(documents) == [
        {
            "from": [{"ipBlock": {"cidr": "10.42.1.0/24"}}, {"ipBlock": {"cidr": "10.42.2.0/24"}}],
            "ports": [{"protocol": "TCP", "port": 8170}],
        }
    ]


def test_without_a_target_group_the_broker_has_no_binding_and_admits_no_address_range(
    overlay,
) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    assert not [d for d in documents if d["kind"] == "TargetGroupBinding"]
    assert _broker_address_rules(documents) == []


def test_gate_pods_reach_only_the_listed_registry_ranges(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    egress = _named(documents, "NetworkPolicy", "gate-engine-egress", "tenant-adp-sandbox")
    registry = next(rule for rule in egress["spec"]["egress"] if rule["ports"][0]["port"] == 443)

    assert [peer["ipBlock"]["cidr"] for peer in registry["to"]] == _inputs()["gate_egress_cidrs"]


def test_the_deploy_retires_no_object_the_render_applies(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    rendered = {
        (d["kind"].lower(), d["metadata"].get("namespace", ""), d["metadata"]["name"])
        for d in documents
    }

    assert not rendered & set(RETIRED)


def test_every_rendered_policy_reaches_dns_in_the_coredns_namespace(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    dns_namespaces = {
        peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for document in documents
        if document["kind"] == "NetworkPolicy"
        for rule in document["spec"].get("egress", [])
        for peer in rule.get("to", [])
        if peer.get("podSelector", {}).get("matchLabels", {}).get("k8s-app") == "kube-dns"
    }

    assert dns_namespaces == {"coredns"}


def test_the_generated_config_maps_carry_the_environment(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    environment = _named(documents, "ConfigMap", "agentic-platform-env", "tenant-adp")["data"]
    assert environment["DATABASE_URL"].startswith("postgresql+asyncpg://")
    assert _named(documents, "ConfigMap", "platform-config", "tenant-adp")["data"] == {
        "repositories.yaml": "version: 1\n",
        "platform-escalation.yaml": "config_version: 1\n",
    }
    assert (
        "model_list"
        in _named(documents, "ConfigMap", "litellm-config")["data"]["litellm-config.yaml"]
    )
    assert _named(documents, "ConfigMap", "promotion-policies")["data"]
    eks = _named(documents, "ConfigMap", "agentic-platform-eks", "tenant-adp")["data"]
    assert eks["SEMGREP_IMAGE"] == f"{ECR}/semgrep_image:1"
    assert eks["LANGFUSE_HOST"] == "https://langfuse.example.internal"


def test_a_config_change_rolls_the_pods(overlay) -> None:
    def hashes(inputs):
        documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
        return {
            d["metadata"]["name"]: d["spec"]["template"]["metadata"]["annotations"][
                eks_render.CONFIG_HASH
            ]
            for d in documents
            if d["kind"] == "Deployment"
        }

    changed = _inputs()
    changed["platform_environment"]["LOG_LEVEL"] = "DEBUG"

    assert hashes(_inputs()) == hashes(_inputs())
    assert hashes(_inputs())["activity-worker"] != hashes(changed)["activity-worker"]


def test_an_image_outside_the_overlay_registry_is_refused(overlay) -> None:
    inputs = _inputs()
    del inputs["images"]["opa"]

    with pytest.raises(eks_render.RenderError, match="no published image for opa"):
        eks_render.render(overlay, inputs, REPOSITORY)


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("agentic-platform/database/platform-app", "database_platform_app"),
        ("agentic-platform/database/litellm", "database_litellm"),
        ("agentic-platform/generated/mcp-gateway-token", "mcp_gateway_token"),
        ("agentic-platform/external/github-token", "github_token"),
        ("agentic-platform/temporal/tls-ca", "temporal_ca"),
    ],
)
def test_object_names_map_to_secret_store_keys(name, key) -> None:
    assert eks_render.secret_key(name) == key


def test_an_image_setting_left_synthetic_is_refused(overlay) -> None:
    inputs = _inputs()
    del inputs["image_settings"]["TRIVY_IMAGE"]

    with pytest.raises(eks_render.RenderError, match="no published image for TRIVY_IMAGE"):
        eks_render.render(overlay, inputs, REPOSITORY)


def test_the_aws_registry_mode_opens_the_gate_pods_to_addresses_outside_the_vpc(overlay) -> None:
    inputs = _inputs()
    inputs["gate_egress_internet"] = True
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    policy = _named(documents, "NetworkPolicy", "gate-engine-egress", "tenant-adp-sandbox")
    egress = policy["spec"]["egress"]
    registry = next(rule for rule in egress if rule["ports"][0]["port"] == 443)

    assert {"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.42.0.0/16"]}} in registry["to"]
    assert [rule["ports"][0]["port"] for rule in egress] == [53, 4443, 443, 80]


def test_each_tenant_gets_a_worker_namespace_and_a_sandbox_namespace(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    namespaces = {
        d["metadata"]["name"]: d["metadata"]["labels"]
        for d in documents
        if d["kind"] == "Namespace"
    }
    workers = {
        d["metadata"]["namespace"]
        for d in documents
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "activity-worker"
    }

    assert {
        "tenant-adp",
        "tenant-adp-sandbox",
        "tenant-payments",
        "tenant-payments-sandbox",
    } <= set(namespaces)
    assert "agent-sandbox" not in namespaces
    assert namespaces["tenant-payments-sandbox"]["agentic-dev-platform/namespace-role"] == "sandbox"
    assert workers == {"tenant-adp", "tenant-payments"}
    assert not [d for d in documents if d["metadata"].get("namespace") == "agent-sandbox"]
    assert [d["kind"] for d in documents][: len(namespaces)] == ["Namespace"] * len(namespaces)


@pytest.mark.parametrize(
    ("namespace", "name"),
    [("tenant-adp", "activity-worker"), ("tenant-adp-review", "review-worker")],
)
def test_a_worker_pod_outlives_the_graceful_shutdown_of_its_activities(
    overlay, namespace, name
) -> None:
    from services.orchestration.worker import ACTIVITY_SHUTDOWN_GRACE

    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    pod = _named(documents, "Deployment", name, namespace)["spec"]["template"]["spec"]

    assert pod["terminationGracePeriodSeconds"] > ACTIVITY_SHUTDOWN_GRACE.total_seconds()


def test_each_tenant_worker_stops_its_old_pod_before_the_new_one_starts(overlay) -> None:
    inputs = {**_inputs(), "tenants": [_tenant("adp"), _tenant("beta")]}
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    for tenant in ("tenant-adp", "tenant-beta"):
        worker = _named(documents, "Deployment", "activity-worker", tenant)
        assert worker["spec"]["strategy"] == {"type": "Recreate"}


@pytest.mark.parametrize(
    ("namespace", "name"),
    [("tenant-adp", "activity-worker"), ("tenant-adp-review", "review-worker")],
)
def test_a_drain_slot_pod_keeps_its_workers_policies_and_leaves_the_current_selector(
    overlay, namespace, name
) -> None:
    from scripts.eks_deploy_task import _matches, drain_copy

    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    current = _named(documents, "Deployment", name, namespace)
    drain = drain_copy(current)
    current_pod = current["spec"]["template"]["metadata"]["labels"]
    drain_pod = drain["spec"]["template"]["metadata"]["labels"]
    policies = [
        d
        for d in documents
        if d["kind"] in ("NetworkPolicy", "SecurityGroupPolicy")
        and d["metadata"].get("namespace") == namespace
        and _matches(d["spec"]["podSelector"], current_pod)
    ]

    assert current_pod["agentic-dev-platform/slot"] == "current"
    assert _matches(current["spec"]["selector"], current_pod)
    assert not _matches(current["spec"]["selector"], drain_pod)
    assert _matches(drain["spec"]["selector"], drain_pod)
    assert not _matches(drain["spec"]["selector"], current_pod)
    assert policies
    assert all(_matches(policy["spec"]["podSelector"], drain_pod) for policy in policies)
    assert drain["spec"]["template"]["spec"]["serviceAccountName"] == name


def test_a_tenant_worker_runs_on_its_namespaces_paths_and_settings(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    worker = _named(documents, "Deployment", "activity-worker", "tenant-adp")["spec"]["template"]
    container = next(c for c in worker["spec"]["containers"] if c["name"] == "activity-worker")
    env = {e["name"]: e.get("value") for e in container["env"]}
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}

    assert env["TENANT"] == "adp"
    assert (
        env["OPENHANDS_SANDBOX_NAMESPACE"] == env["GATE_ENGINE_NAMESPACE"] == "tenant-adp-sandbox"
    )
    assert env["REPOSITORY_ROOT"] == "/tenants/adp/repositories"
    assert env["TENANT_CONFIG_BUCKET"] == "agentic-platform-tenant-config-abc"
    assert env["TICKET_BACKEND"] == "rebar"
    assert env["TENANT_MODEL_BUDGET_USD"] == "250"
    assert env["TENANT_MODEL_RPM_LIMIT"] == "0"
    assert env["TENANT_MODEL_TPM_LIMIT"] == "200000"
    assert env["RUN_MODEL_BUDGET_USD"] == "2.5"
    assert env["LITELLM_BASE_URL"] == "https://litellm.agentic-dev-platform.svc.cluster.local:4443"
    assert mounts["workspaces"] == "/tenants/adp"
    assert worker["metadata"]["labels"]["agentic-dev-platform/tenant"] == "adp"
    claim = _named(documents, "PersistentVolumeClaim", "workspaces", "tenant-adp")
    assert claim["spec"]["volumeName"] == "tenant-adp-workspace"


def test_every_tenant_runs_under_the_platform_limits_and_sandbox_quota(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("beta"))
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    for tenant in ("adp", "beta"):
        worker = _named(documents, "Deployment", "activity-worker", f"tenant-{tenant}")
        container = next(
            c
            for c in worker["spec"]["template"]["spec"]["containers"]
            if c["name"] == "activity-worker"
        )
        env = {e["name"]: e.get("value") for e in container["env"]}
        quota = _named(documents, "ResourceQuota", "sandbox", f"tenant-{tenant}-sandbox")

        assert {name: env[name] for name in eks_render.MODEL_LIMIT_ENV.values()} == {
            "TENANT_MODEL_BUDGET_USD": "250",
            "TENANT_MODEL_RPM_LIMIT": "0",
            "TENANT_MODEL_TPM_LIMIT": "200000",
            "RUN_MODEL_BUDGET_USD": "2.5",
        }
        assert quota["spec"]["hard"] == {"requests.cpu": "8", "pods": "20"}


@pytest.mark.parametrize("field", ["model_limits", "sandbox_quota"])
def test_a_tenant_may_not_set_a_platform_limit(overlay, field) -> None:
    inputs = _inputs()
    inputs["tenants"][0][field] = {"pods": "200"}

    with pytest.raises(eks_render.RenderError, match=f"tenant adp sets {field}"):
        eks_render.render(overlay, inputs, REPOSITORY)


def test_a_platform_without_model_limits_leaves_the_worker_defaults(overlay) -> None:
    inputs = _inputs()
    del inputs["model_limits"]
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    worker = _named(documents, "Deployment", "activity-worker", "tenant-adp")["spec"]["template"]
    container = next(c for c in worker["spec"]["containers"] if c["name"] == "activity-worker")
    names = {e["name"] for e in container["env"]}

    assert names.isdisjoint(eks_render.MODEL_LIMIT_ENV.values())


def test_the_platform_declares_each_model_limit_and_tenants_reserve_them() -> None:
    from scripts.tenant_registry import DERIVED_SETTINGS
    from scripts.tenant_settings import tenant_may_set

    variables = (REPOSITORY / "infra/terraform/examples/private-bedrock/variables.tf").read_text()
    platform = variables[variables.index('variable "model_limits"') :]
    platform = platform[: platform.index('\nvariable "')]
    match = re.search(r"type = object\(\{(.*?)\}\)", platform, re.S)
    assert match is not None
    limits = match.group(1)

    assert set(re.findall(r"^\s*(\w+)\s*=", limits, re.M)) == set(eks_render.MODEL_LIMIT_ENV)
    for name in eks_render.MODEL_LIMIT_ENV.values():
        assert name in DERIVED_SETTINGS and not tenant_may_set(name)


def test_a_tenants_worker_claims_sandboxes_and_only_the_writer_describes_them(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    worker = _named(documents, "Role", "activity-worker-sandbox", "tenant-adp-sandbox")
    writer = _named(documents, "RoleBinding", "sandbox-template-writer", "tenant-adp-sandbox")

    granted = {
        (resource, verb)
        for rule in worker["rules"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert ("sandboxclaims", "create") in granted
    assert not {("pods", "create"), ("pods", "delete"), ("pods/exec", "create")} & granted
    assert not {resource for resource, _ in granted} & {"sandboxtemplates", "pods/exec"}
    assert writer["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "sandbox-template-writer",
            "namespace": "agentic-dev-platform",
        }
    ]


def test_only_a_tenants_worker_reaches_its_sandboxes(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    ingress = _named(documents, "NetworkPolicy", "openhands-sandbox-ingress", "tenant-adp-sandbox")
    binding = _named(documents, "RoleBinding", "activity-worker-sandbox", "tenant-adp-sandbox")
    baseline = _named(documents, "NetworkPolicy", "platform-baseline", "tenant-adp")
    litellm = _named(documents, "NetworkPolicy", "litellm-ingress", "agentic-dev-platform")
    quota = _named(documents, "ResourceQuota", "sandbox", "tenant-adp-sandbox")

    peer = ingress["spec"]["ingress"][0]["from"][0]
    assert peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == "tenant-adp"
    assert ingress["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8443}]
    sandbox_ports = [
        port["port"]
        for rule in baseline["spec"]["egress"]
        for peer in rule.get("to", [])
        if peer.get("podSelector") == {"matchLabels": {"app": "openhands-sandbox"}}
        for port in rule["ports"]
    ]
    assert sandbox_ports == [8443]
    assert binding["subjects"][0]["namespace"] == "tenant-adp"
    reaches = [peer for rule in baseline["spec"]["egress"] for peer in rule.get("to", [])]
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "tenant-adp-sandbox"}},
        "podSelector": {"matchLabels": {"app": "openhands-sandbox"}},
    } in reaches
    assert {
        "namespaceSelector": {
            "matchLabels": {"kubernetes.io/metadata.name": "agentic-dev-platform"}
        },
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "litellm"}},
    } in reaches
    sources = litellm["spec"]["ingress"][0]["from"]
    assert {
        "namespaceSelector": {
            "matchExpressions": [{"key": "agentic-dev-platform/tenant", "operator": "Exists"}]
        }
    } in sources
    assert quota["spec"]["hard"] == {"requests.cpu": "8", "pods": "20"}


def test_a_tenant_mounts_no_other_tenants_secrets(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    provider = _named(documents, "SecretProviderClass", "activity-worker", "tenant-payments")
    names = [entry["objectName"] for entry in json.loads(provider["spec"]["parameters"]["objects"])]

    assert not [name for name in names if "/adp/" in name]
    assert "arn:aws:secretsmanager:us-west-2:9:secret:tenants/payments/github_token" in names


def test_each_tenant_runs_one_review_worker_with_its_own_secret_provider(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    reviewers = {
        d["metadata"]["namespace"]
        for d in documents
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "review-worker"
    }

    assert reviewers == {"tenant-adp-review", "tenant-payments-review"}
    for tenant, other in (("adp", "payments"), ("payments", "adp")):
        namespace = f"tenant-{tenant}-review"
        deployment = _named(documents, "Deployment", "review-worker", namespace)
        spec = deployment["spec"]["template"]["spec"]
        container = next(c for c in spec["containers"] if c["name"] == "review-worker")
        env = {e["name"]: e.get("value") for e in container["env"]}
        provider = _named(documents, "SecretProviderClass", "review-worker", namespace)
        objects = json.loads(provider["spec"]["parameters"]["objects"])
        secrets = {entry["objectAlias"]: entry["objectName"] for entry in objects}
        volume = next(v for v in spec["volumes"] if v["name"] == "secrets")
        claim = _named(documents, "PersistentVolumeClaim", "workspaces", namespace)
        binding = _named(
            documents, "RoleBinding", "review-worker-sandbox", f"tenant-{tenant}-sandbox"
        )
        activity = _named(documents, "SecretProviderClass", "activity-worker", f"tenant-{tenant}")

        assert env["TENANT"] == tenant
        assert env["GATE_ENGINE_NAMESPACE"] == f"tenant-{tenant}-sandbox"
        assert spec["serviceAccountName"] == "review-worker"
        assert _named(documents, "ServiceAccount", "review-worker", namespace)
        assert volume["csi"]["volumeAttributes"]["secretProviderClass"] == "review-worker"
        assert secrets["REVIEW_SIGNING_KEY"] == (
            f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{tenant}/review_signing_key"
        )
        assert not [name for name in secrets.values() if f"/{other}/" in name]
        assert "review_signing_key" not in activity["spec"]["parameters"]["objects"]
        review_volume = _named(documents, "PersistentVolume", f"tenant-{tenant}-review-workspace")
        assert claim["spec"]["accessModes"] == ["ReadWriteMany"]
        assert review_volume["spec"]["accessModes"] == ["ReadWriteMany"]
        assert review_volume["spec"]["csi"]["readOnly"] is True
        assert claim["spec"]["volumeName"] == f"tenant-{tenant}-review-workspace"
        assert binding["subjects"] == [
            {"kind": "ServiceAccount", "name": "review-worker", "namespace": namespace}
        ]
    assert not [
        d
        for d in documents
        if d["metadata"].get("namespace") == "agentic-dev-platform"
        and d["metadata"]["name"] == "review-worker"
    ]


def test_each_tenant_review_worker_reviews_through_litellm_with_its_run_key(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    deployment = _named(documents, "Deployment", "review-worker", "tenant-adp-review")
    containers = deployment["spec"]["template"]["spec"]["containers"]
    container = next(c for c in containers if c["name"] == "review-worker")
    env = {e["name"]: e.get("value") for e in container["env"]}

    assert env["REBAR_REVIEW_NATIVE"] == "false"
    assert env["REBAR_LLM_BASE_URL"] == env["LITELLM_BASE_URL"]


def test_the_review_worker_holds_no_langfuse_key_even_when_its_inputs_name_one(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"][0]["review_platform_secrets"] = [
        "database_platform_app",
        "temporal_ca",
        "langfuse_public_key",
        "langfuse_secret_key",
    ]
    documents, skipped = eks_render.render(overlay, inputs, REPOSITORY)
    assert skipped == []
    secrets = {
        entry["objectAlias"]: entry["objectName"]
        for namespace, name in (
            ("tenant-adp-review", "review-worker"),
            ("tenant-adp", "activity-worker"),
        )
        for entry in json.loads(
            _named(documents, "SecretProviderClass", name, namespace)["spec"]["parameters"][
                "objects"
            ]
        )
    }

    assert not [alias for alias in secrets if alias.startswith("LANGFUSE_")]


def test_a_deployment_without_tenants_renders_the_platform_without_the_worker_templates(
    overlay,
) -> None:
    from scripts.tenant_render import GATEWAY, REVIEW_WORKER, SANDBOX_NAMESPACE, WORKER

    inputs = _inputs()
    inputs["tenants"] = []

    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    deployments = {d["metadata"]["name"] for d in documents if d["kind"] == "Deployment"}
    assert deployments and not deployments & {WORKER, GATEWAY, REVIEW_WORKER}
    assert not [d for d in documents if d["metadata"].get("namespace") == SANDBOX_NAMESPACE]


def test_each_tenant_sandbox_namespace_admits_only_its_image_prefixes(overlay) -> None:
    from scripts.tenant_render import IMAGE_POLICY

    inputs = _inputs()
    inputs["image_prefixes"] = [
        "9.dkr.ecr.us-west-2.amazonaws.com/agentic-platform/semgrep",
        "docker.io/library/python",
    ]
    inputs["tenants"][0]["image_prefixes"] = [
        "9.dkr.ecr.us-west-2.amazonaws.com/agentic-platform/tenants/adp/",
    ]
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    policy = _named(documents, "ValidatingAdmissionPolicy", IMAGE_POLICY)
    assert policy["spec"]["failurePolicy"] == "Fail"
    binding = _named(documents, "ValidatingAdmissionPolicyBinding", "tenant-adp-sandbox-images")
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert binding["spec"]["paramRef"]["namespace"] == "tenant-adp-sandbox"
    params = next(
        d
        for d in documents
        if d["kind"] == "ConfigMap"
        and d["metadata"]["name"] == "image-policy"
        and d["metadata"]["namespace"] == "tenant-adp-sandbox"
    )
    prefixes = params["data"]["prefixes"].split("\n")
    assert "9.dkr.ecr.us-west-2.amazonaws.com/agentic-platform/tenants/adp/" in prefixes
    assert "9.dkr.ecr.us-west-2.amazonaws.com/agentic-platform/semgrep" in prefixes
    assert {"docker.io/library/python", "python", "library/python"} <= set(prefixes)


def test_a_tenant_worker_receives_its_repository_intelligence_token(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    for tenant in inputs["tenants"]:
        tenant["secrets"]["repo_intelligence_token"] = (
            f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{tenant['name']}/token"
        )
    documents, skipped = eks_render.render(overlay, inputs, REPOSITORY)

    assert skipped == []
    for name in ("adp", "payments"):
        provider = _named(documents, "SecretProviderClass", "activity-worker", f"tenant-{name}")
        objects = json.loads(provider["spec"]["parameters"]["objects"])
        tokens = [e for e in objects if e["objectAlias"] == "REPO_INTELLIGENCE_TOKEN"]
        assert tokens == [
            {
                "objectName": f"arn:aws:secretsmanager:us-west-2:9:secret:tenants/{name}/token",
                "objectType": "secretsmanager",
                "objectAlias": "REPO_INTELLIGENCE_TOKEN",
            }
        ]


def test_a_repository_intelligence_token_without_a_value_is_left_out(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"][0]["secrets"]["repo_intelligence_token"] = "arn:token"
    documents, skipped = eks_render.render(
        overlay, inputs, REPOSITORY, omit_secrets=["adp:repo_intelligence_token"]
    )
    provider = _named(documents, "SecretProviderClass", "activity-worker", "tenant-adp")
    aliases = [e["objectAlias"] for e in json.loads(provider["spec"]["parameters"]["objects"])]

    assert skipped == ["tenant-adp:REPO_INTELLIGENCE_TOKEN"]
    assert "REPO_INTELLIGENCE_TOKEN" not in aliases


def test_a_tenant_without_a_token_mounts_none(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    provider = _named(documents, "SecretProviderClass", "activity-worker", "tenant-adp")
    aliases = [e["objectAlias"] for e in json.loads(provider["spec"]["parameters"]["objects"])]

    assert "REPO_INTELLIGENCE_TOKEN" not in aliases


def test_a_tenants_slack_tokens_reach_only_its_own_worker(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"].append(_tenant("payments"))
    for tenant in inputs["tenants"]:
        for key in ("slack_bot_token", "slack_app_token"):
            tenant["secrets"][key] = (
                f"arn:aws:secretsmanager:us-west-2:9:secret:{tenant['name']}/{key}"
            )
    documents, skipped = eks_render.render(overlay, inputs, REPOSITORY)

    assert skipped == []
    for name in ("adp", "payments"):
        provider = _named(documents, "SecretProviderClass", "activity-worker", f"tenant-{name}")
        objects = json.loads(provider["spec"]["parameters"]["objects"])
        slack = {e["objectAlias"]: e["objectName"] for e in objects if "slack_" in e["objectName"]}
        assert slack == {
            "SLACK_BOT_TOKEN": f"arn:aws:secretsmanager:us-west-2:9:secret:{name}/slack_bot_token",
            "SLACK_APP_TOKEN": f"arn:aws:secretsmanager:us-west-2:9:secret:{name}/slack_app_token",
        }
    for provider in documents:
        if (
            provider["kind"] != "SecretProviderClass"
            or provider["metadata"]["name"] == "activity-worker"
        ):
            continue
        names = [e["objectName"] for e in json.loads(provider["spec"]["parameters"]["objects"])]
        assert not [
            name for name in names if "slack_bot_token" in name or "slack_app_token" in name
        ]


def test_a_tenant_worker_receives_its_escalation_action_key(overlay) -> None:
    inputs = _inputs()
    key = "arn:aws:secretsmanager:us-west-2:9:secret:tenants/adp/escalation-action-key"
    inputs["tenants"][0]["secrets"]["escalation_action_key"] = key
    documents, skipped = eks_render.render(overlay, inputs, REPOSITORY)
    provider = _named(documents, "SecretProviderClass", "activity-worker", "tenant-adp")
    objects = json.loads(provider["spec"]["parameters"]["objects"])

    assert skipped == []
    assert [e for e in objects if e["objectAlias"] == "ESCALATION_ACTION_KEY"] == [
        {
            "objectName": key,
            "objectType": "secretsmanager",
            "objectAlias": "ESCALATION_ACTION_KEY",
        }
    ]


def test_the_validation_cronjob_runs_the_published_image_with_its_own_identity(overlay) -> None:
    inputs = {**_inputs(), "tenants": [_tenant("adp"), _tenant("beta")]}
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    cronjob = _named(documents, "CronJob", "deployment-validate", "agentic-dev-platform")
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert container["image"] == inputs["images"]["platform"]
    assert {"name": "TENANTS", "value": "adp,beta"} in container["env"]
    assert all("secretRef" not in source for source in container["envFrom"])
    assert pod["serviceAccountName"] == "deployment-validate"
    secrets = next(v for v in pod["volumes"] if v["name"] == "secrets")
    assert secrets["csi"]["volumeAttributes"]["secretProviderClass"] == "deployment-validate"
    provider = _named(
        documents, "SecretProviderClass", "deployment-validate", "agentic-dev-platform"
    )
    names = sorted(e["objectName"] for e in json.loads(provider["spec"]["parameters"]["objects"]))
    assert names == [
        "arn:aws:secretsmanager:us-west-2:9:secret:database_platform_app",
        "arn:aws:secretsmanager:us-west-2:9:secret:litellm_master_key",
        "arn:aws:secretsmanager:us-west-2:9:secret:temporal_ca",
    ]
    groups = _named(documents, "SecurityGroupPolicy", "temporal-clients", "agentic-dev-platform")
    assert "deployment-validate" in groups["spec"]["podSelector"]["matchExpressions"][0]["values"]


def test_the_validation_cronjob_reads_the_administrator_email_settings(overlay) -> None:
    email = {
        "SMTP_HOST": "smtp.example.test",
        "SMTP_PORT": "587",
        "ALERT_EMAIL_FROM": "adp@example.test",
        "ALERT_EMAIL_TO": "oncall@example.test",
    }
    inputs = _inputs()
    inputs["platform_environment"] = {**(inputs.get("platform_environment") or {}), **email}
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    cronjob = _named(documents, "CronJob", "deployment-validate", "agentic-dev-platform")
    container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    assert {"configMapRef": {"name": "agentic-platform-env"}} in container["envFrom"]
    settings = _named(documents, "ConfigMap", "agentic-platform-env", "agentic-dev-platform")
    assert {key: settings["data"][key] for key in email} == email


def _smtp_ports(policy: dict[str, Any]) -> list[int]:
    return [
        port["port"]
        for rule in policy["spec"]["egress"]
        if any(peer.get("ipBlock", {}).get("cidr") == "0.0.0.0/0" for peer in rule["to"])
        for port in rule["ports"]
        if port["port"] != 443
    ]


@pytest.mark.parametrize(("setting", "port"), [({}, 587), ({"SMTP_PORT": "2525"}, 2525)])
def test_the_platform_and_tenant_baselines_admit_smtp_egress_on_the_smtp_port(
    overlay, setting, port
) -> None:
    inputs = _inputs()
    inputs["platform_environment"] = {**(inputs.get("platform_environment") or {}), **setting}
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    platform = _named(documents, "NetworkPolicy", "platform-baseline", "agentic-dev-platform")
    tenant = _named(documents, "NetworkPolicy", "platform-baseline", "tenant-adp")
    assert _smtp_ports(platform) == [port]
    assert _smtp_ports(tenant) == [port]


def test_a_render_refuses_an_smtp_port_that_is_not_a_tcp_port(overlay) -> None:
    inputs = _inputs()
    inputs["platform_environment"] = {
        **(inputs.get("platform_environment") or {}),
        "SMTP_PORT": "x",
    }

    with pytest.raises(eks_render.RenderError, match="SMTP_PORT"):
        eks_render.render(overlay, inputs, REPOSITORY)


def _posting_pod(documents, kind: str, name: str) -> dict[str, Any]:
    document = _named(documents, kind, name, "agentic-dev-platform")
    if kind == "CronJob":
        return document["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return document["spec"]["template"]["spec"]


@pytest.mark.parametrize(
    ("kind", "name"), [("Deployment", "inbound-webhook"), ("CronJob", "deployment-validate")]
)
def test_the_platform_callers_present_a_posting_service_token(overlay, kind, name) -> None:
    from scripts.slack_poster_certs import SERVER_NAME

    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    pod = _posting_pod(documents, kind, name)
    env = {entry["name"]: entry.get("value") for entry in pod["containers"][0]["env"]}
    assert env["SLACK_POSTING_URL"] == f"https://{SERVER_NAME}:8160"
    assert env["SLACK_POSTING_TOKEN_FILE"] == "/var/run/secrets/slack-posting/token"
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    [source] = volumes["slack-posting-token"]["projected"]["sources"]
    assert source["serviceAccountToken"]["audience"] == "slack-posting-service"


def test_an_environment_config_without_platform_escalation_is_refused(overlay) -> None:
    inputs = _inputs()
    del inputs["environment_config"]["platform-escalation.yaml"]

    with pytest.raises(eks_render.RenderError) as refused:
        eks_render.render(overlay, inputs, REPOSITORY)

    assert "platform-escalation.yaml" in str(refused.value)
    assert "config/platform/platform-escalation.yaml.example" in str(refused.value)


def test_every_pod_that_reads_platform_escalation_reads_it_from_the_environment_config(
    overlay,
) -> None:
    inputs = _inputs()
    inputs["environment_config"]["platform-escalation.yaml"] = "config_version: 1\n"
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    config = _named(documents, "ConfigMap", "platform-config", "agentic-dev-platform")
    assert config["data"]["platform-escalation.yaml"] == "config_version: 1\n"
    cronjob = _named(documents, "CronJob", "deployment-validate", "agentic-dev-platform")
    pods = [
        _named(documents, "Deployment", "activity-worker", "tenant-adp")["spec"]["template"],
        _named(documents, "Deployment", "inbound-webhook", "agentic-dev-platform")["spec"][
            "template"
        ],
        cronjob["spec"]["jobTemplate"]["spec"]["template"],
    ]
    for pod in pods:
        container = pod["spec"]["containers"][0]
        assert {"name": "PLATFORM_ENV_CONFIG_DIR", "value": "/app/config/env"} in container["env"]
        mount = next(m for m in container["volumeMounts"] if m["mountPath"] == "/app/config/env")
        volume = next(v for v in pod["spec"]["volumes"] if v["name"] == mount["name"])
        names = [volume.get("configMap", {}).get("name")] + [
            source.get("configMap", {}).get("name")
            for source in volume.get("projected", {}).get("sources", [])
        ]
        assert "platform-config" in names


def test_each_tenant_sandbox_namespace_trusts_the_platform_ca_for_litellm(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    sandboxes = [
        d["metadata"]["namespace"]
        for d in documents
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "litellm-ca"
    ]
    assert sandboxes and all(namespace.endswith("-sandbox") for namespace in sandboxes)
    assert all(
        d["data"]["ca.pem"] == PLATFORM_CA + "\n"
        for d in documents
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "litellm-ca"
    )


def test_a_platform_without_a_ca_cannot_serve_litellm_over_tls(overlay) -> None:
    inputs = _inputs()
    inputs["platform_environment"].pop("PLATFORM_CA_PEM")

    with pytest.raises(eks_render.RenderError, match="PLATFORM_CA_PEM is empty"):
        eks_render.render(overlay, inputs, REPOSITORY)


def test_a_disabled_tenant_renders_every_tenant_deployment_at_zero_replicas(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"] = [{**_tenant("adp"), "state": "disabled"}, _tenant("beta")]
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    deployments = (
        ("activity-worker", "tenant-{}"),
        ("mcp-gateway", "tenant-{}"),
        ("review-worker", "tenant-{}-review"),
    )
    for name, namespace in deployments:
        disabled = _named(documents, "Deployment", name, namespace.format("adp"))
        active = _named(documents, "Deployment", name, namespace.format("beta"))
        assert disabled["spec"]["replicas"] == 0
        assert active["spec"].get("replicas", 1) > 0
        assert "off-hours.agentic-dev-platform/replicas" not in (
            disabled["metadata"].get("annotations") or {}
        )


def test_an_active_state_renders_the_entry_unchanged(overlay) -> None:
    inputs = _inputs()
    stated = {**inputs, "tenants": [{**_tenant("adp"), "state": "active"}]}

    assert eks_render.render(overlay, stated, REPOSITORY) == eks_render.render(
        overlay, inputs, REPOSITORY
    )


def test_only_active_tenants_are_validated_and_served_by_the_slack_poster(overlay) -> None:
    inputs = _inputs()
    inputs["environment_config"]["slack-shared-app.yaml"] = "config_version: 1\n"
    for key in (
        "slack_shared_signing_secret",
        "slack_shared_app_token",
        "slack_shared_bot_token",
        "slack_poster_tls",
    ):
        inputs["secrets"][key] = f"arn:aws:secretsmanager:us-west-2:9:secret:{key}"
    inputs["tenants"] = [_tenant("adp"), {**_tenant("beta"), "state": "disabled"}]
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    cronjob = _named(documents, "CronJob", "deployment-validate", "agentic-dev-platform")
    validator = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
    poster = _named(documents, "Deployment", "slack-poster", "agentic-dev-platform")
    posting = next(
        c for c in poster["spec"]["template"]["spec"]["containers"] if c["name"] == "slack-poster"
    )
    assert {"name": "TENANTS", "value": "adp"} in validator["env"]
    assert {"name": "TENANTS", "value": "adp,beta"} in posting["env"]


def test_a_tenant_setting_outside_the_tenant_allowlist_is_refused_by_name(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"][0]["settings"] = {"TICKET_BACKEND": "rebar", "MAX_CONCURRENT_RUNS": "50"}

    with pytest.raises(eks_render.RenderError, match="MAX_CONCURRENT_RUNS"):
        eks_render.render(overlay, inputs, REPOSITORY)


def test_a_registry_tenant_worker_gets_the_signing_profile_its_record_names(overlay) -> None:
    profile = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_adp_record"
    inputs = _inputs()
    inputs["tenants"][0]["signing_profile"] = profile
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)
    worker = _named(documents, "Deployment", "activity-worker", "tenant-adp")["spec"]["template"]
    container = next(c for c in worker["spec"]["containers"] if c["name"] == "activity-worker")
    env = {e["name"]: e.get("value") for e in container["env"]}

    assert env["TENANT_SIGNING_PROFILE"] == profile


def test_each_tenant_writer_gets_the_kms_key_its_record_names(overlay) -> None:
    key = "arn:aws:kms:us-east-1:123456789012:key/adp"
    inputs = _inputs()
    inputs["tenants"][0]["kms_key_arn"] = key
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    for namespace, name in (
        ("tenant-adp", "activity-worker"),
        ("tenant-adp-review", "review-worker"),
    ):
        pod = _named(documents, "Deployment", name, namespace)["spec"]["template"]["spec"]
        container = next(c for c in pod["containers"] if c["name"] == name)
        env = {e["name"]: e.get("value") for e in container["env"]}
        assert env["TENANT_KMS_KEY_ARN"] == key


def test_each_tenant_worker_publishes_email_alerts_to_the_topic_its_record_names(overlay) -> None:
    topic = "arn:aws:sns:us-east-1:123456789012:agentic-platform-tenant-adp-alerts"
    inputs = _inputs()
    inputs["tenants"][0]["alert_topic_arn"] = topic
    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    worker = _named(documents, "Deployment", "activity-worker", "tenant-adp")["spec"]["template"]
    container = next(c for c in worker["spec"]["containers"] if c["name"] == "activity-worker")
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert env["ALERT_EMAIL_TOPIC_ARN"] == topic


def test_each_tenant_pod_connects_to_the_database_as_its_own_role_through_iam(overlay) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)

    for namespace, name in (
        ("tenant-adp", "activity-worker"),
        ("tenant-adp", "mcp-gateway"),
        ("tenant-adp-review", "review-worker"),
    ):
        pod = _named(documents, "Deployment", name, namespace)["spec"]["template"]["spec"]
        env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
        provider = _named(documents, "SecretProviderClass", name, namespace)
        objects = json.loads(provider["spec"]["parameters"]["objects"])
        assert env["PGUSER"] == "tenant_adp", name
        assert env["DATABASE_IAM_AUTH"] == "true", name
        assert not [e for e in objects if "database" in e["objectName"]], name


_MASTER_KEY_SETTINGS = {"LITELLM_MASTER_KEY", "REBAR_LLM_API_KEY"}


def _token_files(spec: dict[str, Any], container_name: str) -> dict[str, str]:
    """Map each projected token audience the container mounts to the file it reads."""
    container = next(c for c in spec["containers"] if c["name"] == container_name)
    mounts = {mount["name"]: mount["mountPath"] for mount in container.get("volumeMounts", [])}
    return {
        source["serviceAccountToken"]["audience"]: (
            f"{mounts[volume['name']]}/{source['serviceAccountToken']['path']}"
        )
        for volume in spec.get("volumes", [])
        if volume["name"] in mounts
        for source in (volume.get("projected") or {}).get("sources", [])
        if "serviceAccountToken" in source
    }


def test_a_rendered_tenant_worker_holds_no_master_key_even_when_its_inputs_name_it(
    overlay,
) -> None:
    inputs = _inputs()
    assert "litellm_master_key" in inputs["tenants"][0]["platform_secrets"]

    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    for namespace in ("tenant-adp", "tenant-adp-review"):
        tenant_documents = [d for d in documents if d["metadata"].get("namespace") == namespace]
        aliases = {
            entry["objectAlias"]
            for d in tenant_documents
            if d["kind"] == "SecretProviderClass"
            for entry in json.loads(d["spec"]["parameters"]["objects"])
        }
        names = {
            variable["name"]
            for d in tenant_documents
            if d["kind"] == "Deployment"
            for container in d["spec"]["template"]["spec"]["containers"]
            for variable in container.get("env", [])
        }
        assert not (aliases | names) & _MASTER_KEY_SETTINGS
        assert "litellm_master_key" not in json.dumps(
            [d for d in tenant_documents if d["kind"] == "SecretProviderClass"]
        )


def test_only_the_tenant_broker_mounts_the_registry_bot_token(overlay) -> None:
    inputs = _inputs()
    inputs["tenants"][0]["platform_secrets"].append("registry_token")
    assert "registry_token" in inputs["tenants"][0]["secrets"]

    documents, _ = eks_render.render(overlay, inputs, REPOSITORY)

    mounts = {
        (d["metadata"]["namespace"], d["metadata"]["name"]): {
            entry["objectAlias"]: entry["objectName"]
            for entry in json.loads(d["spec"]["parameters"]["objects"])
        }
        for d in documents
        if d["kind"] == "SecretProviderClass"
    }
    readers = [
        place
        for place, objects in mounts.items()
        if {"REGISTRY_TOKEN", "REGISTRY_BOT_TOKEN"} & set(objects)
        or inputs["secrets"]["registry_token"] in objects.values()
        or inputs["tenants"][0]["secrets"]["registry_token"] in objects.values()
    ]
    assert readers == [("agentic-dev-platform", "tenant-broker")]
    broker = mounts[("agentic-dev-platform", "tenant-broker")]
    assert broker["REGISTRY_BOT_TOKEN"] == inputs["secrets"]["registry_token"]


@pytest.mark.parametrize(
    ("kind", "name", "namespace", "audiences"),
    [
        (
            "Deployment",
            "activity-worker",
            "tenant-adp",
            {"tenant-broker", "temporal", "telemetry", "coordination"},
        ),
        (
            "Deployment",
            "mcp-gateway",
            "tenant-adp",
            {"tenant-broker", "temporal", "telemetry", "coordination"},
        ),
        (
            "Deployment",
            "review-worker",
            "tenant-adp-review",
            {"tenant-broker", "temporal", "telemetry"},
        ),
        ("Deployment", "inbound-webhook", "agentic-dev-platform", {"temporal", "telemetry"}),
        ("CronJob", "deployment-validate", "agentic-dev-platform", {"temporal", "telemetry"}),
        ("Deployment", "coordination", "agentic-dev-platform", {"temporal"}),
    ],
)
def test_a_pod_reads_the_projected_token_of_each_service_it_calls(
    overlay, kind, name, namespace, audiences
) -> None:
    documents, _ = eks_render.render(overlay, _inputs(), REPOSITORY)
    document = _named(documents, kind, name, namespace)
    workload = document["spec"]["jobTemplate"] if kind == "CronJob" else document
    spec = workload["spec"]["template"]["spec"]
    files = _token_files(spec, name)
    container = next(c for c in spec["containers"] if c["name"] == name)
    env = {variable["name"]: variable.get("value") for variable in container.get("env", [])}

    assert audiences <= set(files)
    assert env["TEMPORAL_TOKEN_FILE"] == files["temporal"]
    if "telemetry" in audiences:
        assert env["TELEMETRY_TOKEN_FILE"] == files["telemetry"]
    if "coordination" in audiences:
        assert env["COORDINATION_TOKEN_FILE"] == files["coordination"]
    else:
        assert "coordination" not in files
    if "tenant-broker" in audiences:
        assert files["tenant-broker"] == "/var/run/secrets/tenant-broker/token"


def test_the_coordination_service_runs_in_the_platform_namespace_for_tenant_callers_only(
    overlay,
) -> None:
    documents, skipped = eks_render.render(overlay, _inputs(), REPOSITORY)
    provider = _named(documents, "SecretProviderClass", "coordination", "agentic-dev-platform")
    objects = json.loads(provider["spec"]["parameters"]["objects"])
    ingress = _named(documents, "NetworkPolicy", "coordination-ingress", "agentic-dev-platform")
    [rule] = ingress["spec"]["ingress"]
    [peer] = rule["from"]
    tenant_providers = [
        d
        for d in documents
        if d["kind"] == "SecretProviderClass"
        and d["metadata"]["namespace"] != "agentic-dev-platform"
    ]

    assert skipped == []
    assert {entry["objectName"].rsplit(":", 1)[-1] for entry in objects} == {
        "database_platform_app",
        "temporal_ca",
        "coordination_tls",
    }
    assert _named(documents, "Deployment", "coordination", "agentic-dev-platform")
    assert {
        "key": "agentic-dev-platform/namespace-role",
        "operator": "In",
        "values": ["worker"],
    } in (peer["namespaceSelector"]["matchExpressions"])
    assert peer["podSelector"]["matchExpressions"] == [
        {
            "key": "app.kubernetes.io/name",
            "operator": "In",
            "values": ["activity-worker", "mcp-gateway"],
        }
    ]
    assert [port["port"] for port in rule["ports"]] == [8130]
    assert "coordination" not in json.dumps(tenant_providers)
    assert "attestation" not in json.dumps(tenant_providers)
