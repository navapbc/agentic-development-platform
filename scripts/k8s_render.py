"""Render the local cluster's manifests with the generated config, secrets, and build image.

The kustomize overlay holds the static shape. This adds what is derived from the workstation
at deploy time: the platform settings from config/local/platform.env with the compose addresses
rewritten for the pods, the operator config files, the promotion policies, the LiteLLM config,
the image of the current build, the Bedrock tunnel relay when the connectivity provider needs
one, each tenant's worker and sandbox namespaces, and the namespaces the settings name.

Each tenant's workspace is a hostPath directory on the node under TENANTS_HOST_ROOT, and the
tenant's review worker in tenant-<tenant>-review mounts only that tenant's directory, read-only at
/tenants/<tenant>, the layout the EFS access points give the workers in AWS.

Each tenant's review worker receives the tenant's bundle, the tenant's settings without its
integration credentials, and REVIEW_SIGNING_KEY of the tenant's settings file, which no other pod
receives. No pod receives a review signing key path, and the render refuses a platform
config/local/review-signing-key file.

The tenants are the folders of config/local/tenants/ with their settings files, as
scripts.local_tenants reads them, and every pod receives the list as TENANTS. The files of
<tenant>/ are that tenant's config bundle, which its activity worker, its MCP gateway, and the
sandbox template writer mount at the path their directory config source reads. <tenant>.env holds
the settings and credentials only that tenant's worker and gateway receive, applied over the
platform settings that carry no credential. The platform settings file holds none of the
TENANT_OWNED_SETTINGS, so one tenant's credentials never reach another tenant's pods.

Each tenant's worker receives its own repository intelligence token as REPO_INTELLIGENCE_TOKEN,
the token repository intelligence expects of that tenant, which it derives from
REPO_INTELLIGENCE_TOKEN_KEY unless the platform settings set REPO_INTELLIGENCE_TOKEN_<TENANT>. No
cluster pod receives the key, and no tenant's worker receives another tenant's token.

No tenant's worker receives a webhook signing secret, GITHUB_WEBHOOK_SECRET, JIRA_WEBHOOK_SECRET,
or a per-tenant variant of either, because only the inbound webhook reads them, from Secrets of
its own. A tenant's settings name an in-cluster service such as LiteLLM by its cluster DNS name in
the platform namespace, which the worker resolves from the tenant's namespace.

Only the tenant broker's Secret carries MODEL_KEY_DERIVATION_SECRET, LOCAL_IDENTITY_ISSUER_KEY, and
REGISTRY_BOT_TOKEN, and the broker serves a certificate of the local CA that the platform image
trusts. No tenant pod receives the LiteLLM master key, as LITELLM_MASTER_KEY or REBAR_LLM_API_KEY,
or the registry's bot token. A tenant pod makes its model calls with keys the broker issues, and
its gate, checks, and scanner pods pull with registry tokens the broker issues for each run.

The Slack posting service reads LOCAL_IDENTITY_ISSUER_KEY from the broker's Secret to verify the
local management plane's tokens on its management listener, which a LoadBalancer Service exposes
to Compose on MANAGEMENT_PORT. Only the inbound webhook's own Secret carries
SLACK_PLATFORM_ACTION_KEY, which signs the buttons of administrator posts.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from services import process
from services.integration.credentials import env_config_dir
from services.integration.tenant_config import refuse_platform_tenant_files
from services.orchestration.platform_escalation import PLATFORM_ESCALATION_FILE

from scripts.cluster_env import (
    LOCAL_CA,
    WORKSTATION_SETTINGS,
    ComposeNetwork,
    endpoint_values,
    qualify_in_cluster_services,
    rewrite_address,
    rewrite_env,
    workload_secret_values,
)
from scripts.config import TENANT_OWNED_SETTINGS, Settings, refuse_tenant_settings
from scripts.eks_render import (
    CONFIG_HASH,
    LITELLM_FILES,
    PLATFORM_NAMESPACE,
    _pod_spec,
    config_map,
)
from scripts.env_file import PLATFORM_ENV_FILE
from scripts.k8s_render_refusals import (
    REPO_INTELLIGENCE_CALLER_ENV,
    REVIEW_SIGNING_KEY_ENV,
    SHARED_SLACK_SECRETS,
    TicketStore,
    _refuse_claim_clashes,
    _refuse_gateway_tokens,
    _refuse_invalid_registries,
    _refuse_platform_review_signing_key,
    _refuse_review_signing_keys,
    _refuse_shared_schedules,
    _refuse_shared_slack_credentials,
    _repo_intelligence_credential,
    refuse_shared_stores,
    ticket_store,
)
from scripts.tenant_settings import NON_CREDENTIAL_SETTINGS

OVERLAY = Path("deploy/kubernetes/local")
SANDBOX_NAMESPACE = "agent-sandbox"
PLATFORM_IMAGE = "agentic-dev-platform-local"
OPA_IMAGE = "agentic-dev-platform-opa"
LITELLM_IMAGE = "agentic-dev-platform-litellm"
LOCAL_TAG = "local"
BEDROCK_CLIENT = "agentic-dev-platform/bedrock-client"
RELAY_PROVIDERS = frozenset({"jumphost", "ssh-bastion"})
RELAY_IMAGE = (
    "docker.io/alpine/socat:1.8.1.3"
    "@sha256:3ed1cd38741bd445ebffa3aecb9d80c46a83db45f5b5ef03332976c7ca9814af"
)
BUILD_WORKERS = frozenset({"activity-worker", "review-worker"})
REBAR_STORE_AWS_CONFIG = "rebar-store-aws-config"
TENANTS_HOST_ROOT = "/var/lib/agentic-dev-platform/tenants"
RETIRED_PLATFORM_REVIEW_OBJECTS = (
    ("persistentvolumeclaim", PLATFORM_NAMESPACE, "tenants"),
    ("persistentvolume", "", "agentic-platform-tenants"),
    ("configmap", PLATFORM_NAMESPACE, "platform-config"),
    ("secret", PLATFORM_NAMESPACE, "platform-config-secrets"),
)
APP_UID = 10001
PLATFORM_ENV = "agentic-platform-env"
CONFIG_VOLUME = "platform-config"
CONFIG_SECRETS = "platform-config-secrets"
TENANT_BUNDLE = "tenant-config"
WRITER_CONFIG = "sandbox-template-writer-config"
WRITER_PLATFORM_FILES = ("image_policy.yaml", "registries.yaml")
BUNDLE_STORE_SETTING = "TENANT_CONFIG_STORE_ROOT"
TENANT_SETTINGS_HASH = "agentic-dev-platform/tenant-settings-hash"
TENANT_OWNED_FILES = frozenset({"authorship-signing-key", "authorship-signing-key.pub"})
REVIEW_SIGNING_KEY_SETTINGS = frozenset({REVIEW_SIGNING_KEY_ENV, "REVIEW_SIGNING_KEY_PATH"})
REVIEW_WITHHELD_SETTINGS = TENANT_OWNED_SETTINGS | {REPO_INTELLIGENCE_CALLER_ENV}
WEBHOOK_SECRET_SETTINGS = ("GITHUB_WEBHOOK_SECRET", "JIRA_WEBHOOK_SECRET", "SLACK_SIGNING_SECRET")
TENANT_BROKER = "tenant-broker"
TENANT_BROKER_TLS = "tenant-broker-tls"
TENANT_BROKER_CONFIG = "tenant-broker-config"
TENANT_BROKER_PLATFORM_FILES = ("image_policy.yaml", "registries.yaml")
ISSUER_KEY_SETTING = "LOCAL_IDENTITY_ISSUER_KEY"
BROKER_ONLY_SETTINGS = ("MODEL_KEY_DERIVATION_SECRET", ISSUER_KEY_SETTING, "REGISTRY_BOT_TOKEN")
PLATFORM_ACTION_KEY_SETTING = "SLACK_PLATFORM_ACTION_KEY"
WEBHOOK_PLATFORM = "inbound-webhook-platform"
SLACK_POSTER_MANAGEMENT = "slack-poster-management"
COORDINATION = "coordination"
COORDINATION_TLS = "coordination-tls"
REBAR_REVIEW_NATIVE_SETTING = "REBAR_REVIEW_NATIVE"


@dataclass(frozen=True)
class RenderInputs:
    settings: Settings
    env: Mapping[str, str | None]
    network: ComposeNetwork
    build_id: str
    image_registry: str = ""
    root: Path = Path(".")


def kustomize(overlay: Path) -> list[dict[str, Any]]:
    rendered = process.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(overlay)],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [document for document in yaml.safe_load_all(rendered) if document]


def _metadata(name: str, namespace: str) -> dict[str, Any]:
    return {
        "name": name,
        "namespace": namespace,
        "labels": {"app.kubernetes.io/part-of": PLATFORM_NAMESPACE},
    }


def secret(name: str, data: Mapping[str, str]) -> dict[str, Any]:
    encoded = {key: base64.b64encode(value.encode()).decode() for key, value in data.items()}
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": _metadata(name, PLATFORM_NAMESPACE),
        "data": encoded,
    }


def settings_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def _files(directory: Path, names: Iterable[str]) -> dict[str, str]:
    return {name: (directory / name).read_text(encoding="utf-8") for name in names}


def operator_config(directory: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Split config/local into the YAML files a ConfigMap carries and the rest a Secret carries.

    The templates and the settings files are left out, because the render passes each setting
    to the pods that read it. Every other file, such as a signing key or the ticket store's AWS
    profiles, can hold a credential.
    """
    files = sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and not path.name.endswith(".example")
        and not path.name.startswith(".")
        and path.suffix != ".env"
    )
    yaml_files = {
        path.name: path.read_text(encoding="utf-8") for path in files if path.suffix == ".yaml"
    }
    other = {
        path.name: path.read_text(encoding="utf-8") for path in files if path.suffix != ".yaml"
    }
    return yaml_files, other


def platform_escalation_file(root: Path) -> dict[str, str]:
    """Return the platform-escalation.yaml of config/local, or else of config/platform."""
    for directory in (env_config_dir(root=root), root / "config" / "platform"):
        path = directory / PLATFORM_ESCALATION_FILE
        if path.is_file():
            return {PLATFORM_ESCALATION_FILE: path.read_text(encoding="utf-8")}
    return {}


def generated_objects(inputs: RenderInputs, names: Sequence[str]) -> list[dict[str, Any]]:
    """Return the platform's generated config, whose settings name every tenant in TENANTS."""
    settings, network, root = inputs.settings, inputs.network, inputs.root
    address = settings.k8s_compose_address
    present = {key: value for key, value in inputs.env.items() if value is not None}
    refuse_tenant_settings(present, PLATFORM_ENV_FILE)
    refuse_platform_tenant_files(env_config_dir(root=root))
    _refuse_platform_review_signing_key(env_config_dir(root=root))
    config_yaml, config_secret = operator_config(env_config_dir(root=root))
    config_yaml.update(platform_escalation_file(root))
    if REBAR_STORE_AWS_CONFIG in config_secret:
        config_secret[REBAR_STORE_AWS_CONFIG], _ = rewrite_address(
            config_secret[REBAR_STORE_AWS_CONFIG], network, address
        )
    policies = root / "config" / "policies"
    platform_env = {
        key: value
        for key, value in rewrite_env(inputs.env, network, address).values.items()
        if not _withheld_from_pods(key)
    }
    platform_env["TENANTS"] = ",".join(names)
    return [
        secret(PLATFORM_ENV, platform_env),
        secret("agentic-platform", workload_secret_values(present, network, address)),
        config_map("agentic-platform", endpoint_values(settings, network, address)),
        config_map("platform-config", config_yaml),
        secret("platform-config-secrets", config_secret),
        config_map(
            WRITER_CONFIG,
            {name: text for name, text in config_yaml.items() if name in WRITER_PLATFORM_FILES},
        ),
        config_map(
            "promotion-policies",
            _files(policies, sorted(path.name for path in policies.glob("*.rego"))),
        ),
        config_map("litellm-config", _files(root / "config" / "platform", LITELLM_FILES)),
    ]


def set_images(documents: list[dict[str, Any]], tag: str, registry: str = "") -> None:
    prefix = f"{registry.rstrip('/')}/" if registry else ""
    for document in documents:
        spec = _pod_spec(document)
        if spec is None:
            continue
        for container in [*spec.get("initContainers", []), *spec.get("containers", [])]:
            for image in (PLATFORM_IMAGE, OPA_IMAGE, LITELLM_IMAGE):
                if container.get("image") == f"{image}:{LOCAL_TAG}":
                    container["image"] = f"{prefix}{image}:{tag}"


def set_build_id(documents: list[dict[str, Any]], build_id: str) -> None:
    for document in documents:
        spec = _pod_spec(document)
        if spec is None or document["metadata"]["name"] not in BUILD_WORKERS:
            continue
        for container in spec["containers"]:
            if container["name"] == document["metadata"]["name"]:
                container.setdefault("env", []).append(
                    {"name": "AGENT_BUILD_ID", "value": build_id}
                )


def relay_container(settings: Settings) -> dict[str, Any]:
    target = f"{settings.k8s_compose_address}:{settings.bedrock_tunnel_local_port}"
    return {
        "name": "bedrock-relay",
        "restartPolicy": "Always",
        "image": RELAY_IMAGE,
        "args": ["TCP-LISTEN:443,fork,reuseaddr", f"TCP:{target}"],
        "resources": {
            "requests": {"cpu": "10m", "memory": "16Mi"},
            "limits": {"cpu": "250m", "memory": "64Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "runAsGroup": 65534,
            "capabilities": {"drop": ["ALL"]},
        },
    }


def add_bedrock_relay(documents: list[dict[str, Any]], settings: Settings) -> None:
    """Relay the workstation's Bedrock tunnel into each pod that calls Bedrock.

    The pod resolves the Bedrock runtime hostname to loopback, where the relay listens on 443
    and forwards to the tunnel, so TLS still verifies against the Bedrock certificate. The relay
    is a sidecar init container, so it outlives a client that drains during shutdown.
    """
    if settings.bedrock_connectivity_provider not in RELAY_PROVIDERS:
        return
    for document in documents:
        spec = _pod_spec(document)
        annotations = (
            document["spec"]["template"].get("metadata", {}).get("annotations", {})
            if spec is not None
            else {}
        )
        if spec is None or annotations.get(BEDROCK_CLIENT) != "true":
            continue
        spec.setdefault("initContainers", []).append(relay_container(settings))
        spec.setdefault("hostAliases", []).append(
            {"ip": "127.0.0.1", "hostnames": [settings.bedrock_runtime_host]}
        )
        security = spec.setdefault("securityContext", {})
        security.setdefault("sysctls", []).append(
            {"name": "net.ipv4.ip_unprivileged_port_start", "value": "0"}
        )


def _retarget_url(value: str, namespaces: Mapping[str, str]) -> str:
    for old, new in namespaces.items():
        value = value.replace(f".{old}.svc", f".{new}.svc")
    return value


def _retarget(value: Any, namespaces: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return namespaces.get(value, _retarget_url(value, namespaces))
    if isinstance(value, list):
        return [_retarget(item, namespaces) for item in value]
    if isinstance(value, dict):
        return {key: _retarget(item, namespaces) for key, item in value.items()}
    return value


def retarget_namespaces(documents: list[dict[str, Any]], namespaces: Mapping[str, str]) -> list:
    """Move the platform and sandbox resources into the namespaces the settings name.

    Only the fields that name a namespace change, so a label value equal to a namespace name,
    such as app.kubernetes.io/part-of, is left alone.
    """
    changed = {old: new for old, new in namespaces.items() if old != new}
    if not changed:
        return documents
    result = []
    for document in documents:
        document = copy.deepcopy(document)
        metadata = document["metadata"]
        if document["kind"] == "Namespace":
            metadata["name"] = changed.get(metadata["name"], metadata["name"])
        if "namespace" in metadata:
            metadata["namespace"] = changed.get(metadata["namespace"], metadata["namespace"])
        for subject in document.get("subjects", []):
            if "namespace" in subject:
                subject["namespace"] = changed.get(subject["namespace"], subject["namespace"])
        if document["kind"] == "NetworkPolicy":
            document["spec"] = _retarget(document["spec"], changed)
        spec = _pod_spec(document)
        if spec is not None:
            for container in spec.get("containers", []):
                for variable in container.get("env", []):
                    if "value" in variable:
                        variable["value"] = _retarget_url(variable["value"], changed)
        result.append(document)
    return result


def namespaces(overlay: Path) -> list[dict[str, Any]]:
    text = (overlay / "namespaces.yaml").read_text(encoding="utf-8")
    return [document for document in yaml.safe_load_all(text) if document]


def stamp_config_hash(documents: list[dict[str, Any]], generated: list[dict[str, Any]]) -> None:
    """Annotate each pod template with a digest of the generated config and the images.

    A ConfigMap or Secret change leaves a Deployment's template unchanged, so the digest is what
    makes an apply roll the pods onto new config, and an unchanged apply rolls nothing.
    """
    config = json.dumps([document["data"] for document in generated], sort_keys=True)
    for document in documents:
        spec = _pod_spec(document)
        if spec is None:
            continue
        images = json.dumps(
            [c.get("image") for c in [*spec.get("initContainers", []), *spec["containers"]]]
        )
        digest = hashlib.sha256(f"{config}{images}".encode()).hexdigest()[:16]
        template = document["spec"]["template"].setdefault("metadata", {})
        template.setdefault("annotations", {})[CONFIG_HASH] = digest


def _host_volume(name: str, path: str, access: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {"name": name, "labels": {"app.kubernetes.io/part-of": PLATFORM_NAMESPACE}},
        "spec": {
            "capacity": {"storage": "50Gi"},
            "accessModes": [access],
            "persistentVolumeReclaimPolicy": "Retain",
            "storageClassName": "",
            "hostPath": {"path": path, "type": "DirectoryOrCreate"},
        },
    }


def _claim(name: str, namespace: str, volume: str, access: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": _metadata(name, namespace),
        "spec": {
            "accessModes": [access],
            "storageClassName": "",
            "volumeName": volume,
            "resources": {"requests": {"storage": "50Gi"}},
        },
    }


def _volume_owner(image: str, mount_path: str) -> dict[str, Any]:
    """Return the init container that hands the new hostPath directory to the platform user.

    The kubelet creates a DirectoryOrCreate hostPath owned by root with mode 0755.
    """
    return {
        "name": "workspace-owner",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["chown", f"{APP_UID}:{APP_UID}", mount_path],
        "securityContext": {
            "runAsUser": 0,
            "runAsNonRoot": False,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"], "add": ["CHOWN"]},
        },
        "volumeMounts": [{"name": "workspaces", "mountPath": mount_path}],
    }


def local_tenants(
    names: Sequence[str], documents: list[dict[str, Any]], root: Path = Path(".")
) -> list[Any]:
    """Return each named tenant with its workspace and its review worker's read-only workspace."""
    from scripts.tenant_render import (
        WORKER,
        WORKSPACE_CLAIM,
        Tenant,
        review_namespace,
        tenant_root,
        worker_env,
    )

    if not names:
        raise ValueError(
            "config/local/tenants/ holds no tenant, and every activity worker serves one. Copy "
            "config/local/tenants/tenant.example/ to config/local/tenants/<tenant>/ and "
            "config/local/tenants/tenant.example.env to config/local/tenants/<tenant>.env"
        )
    worker = next(
        d for d in documents if d["kind"] == "Deployment" and d["metadata"]["name"] == WORKER
    )
    image = worker["spec"]["template"]["spec"]["containers"][0]["image"]
    from services.integration.image_policy import load_policy

    policy = load_policy(root=root)
    tenants = []
    for name in names:
        volume = f"tenant-{name}-workspace"
        review_volume = f"tenant-{name}-review-workspace"
        host_path = f"{TENANTS_HOST_ROOT}/{name}"
        tenants.append(
            Tenant(
                name=name,
                env=worker_env(name),
                workspace=(
                    _host_volume(volume, host_path, "ReadWriteOnce"),
                    _claim(WORKSPACE_CLAIM, f"tenant-{name}", volume, "ReadWriteOnce"),
                ),
                init_containers=(_volume_owner(image, tenant_root(name)),),
                image_prefixes=tuple(entry for entry, _ in policy.entries(name)),
                review_workspace=(
                    _host_volume(review_volume, host_path, "ReadOnlyMany"),
                    _claim(WORKSPACE_CLAIM, review_namespace(name), review_volume, "ReadOnlyMany"),
                ),
            )
        )
    return tenants


def tenant_bundle(directory: Path) -> dict[str, str]:
    """Return the YAML files of a tenant's bundle directory, the files its config source reads."""
    if not directory.is_dir():
        return {}
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(directory.iterdir())
        if path.is_file() and path.suffix == ".yaml"
    }


def _pod_settings(
    values: Mapping[str, str], network: ComposeNetwork, address: str
) -> dict[str, str]:
    return {
        key: rewrite_address(value, network, address)[0]
        for key, value in values.items()
        if key not in WORKSTATION_SETTINGS
    }


def _matching(
    documents: Iterable[dict[str, Any]], kind: str, namespace: str, name: str
) -> Iterator[dict[str, Any]]:
    return (
        d
        for d in documents
        if d["kind"] == kind
        and d["metadata"].get("namespace") == namespace
        and d["metadata"]["name"] == name
    )


def _document(documents: Iterable[dict[str, Any]], kind: str, namespace: str, name: str) -> dict:
    return next(_matching(documents, kind, namespace, name))


def _project_bundle(
    worker: dict[str, Any], tenant: str, files: Iterable[str], source: str = TENANT_BUNDLE
) -> None:
    """Add the bundle to the pod's operator config volume under tenants/<tenant>/.

    Explicit items keep the bundle files out of the volume root, where they would replace the
    platform's files of the same name.
    """
    items = [{"key": name, "path": f"tenants/{tenant}/{name}"} for name in files]
    for volume in worker["spec"]["template"]["spec"]["volumes"]:
        if volume["name"] == CONFIG_VOLUME:
            volume["projected"]["sources"].append({"configMap": {"name": source, "items": items}})


def _persist_bundle_store(worker: dict[str, Any], tenant: str) -> None:
    """Keep the worker's bundle store in the tenant's workspace, so pins outlive the pod.

    A directory source serves only its current content, so a run pinned to a bundle the
    directory no longer holds reads the store's copy. The gateway mounts no workspace and keeps
    its store under $TMPDIR.
    """
    from scripts.tenant_render import WORKER, tenant_root

    container = next(
        c for c in worker["spec"]["template"]["spec"]["containers"] if c["name"] == WORKER
    )
    container.setdefault("env", []).append(
        {"name": BUNDLE_STORE_SETTING, "value": f"{tenant_root(tenant)}/.tenant-config"}
    )


def without_credentials(url: str) -> str:
    """Return the URL without its user and password, which a tenant pod takes from its own role."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def _webhook_secret(name: str) -> bool:
    return any(
        name == setting or name.startswith(f"{setting}_") for setting in WEBHOOK_SECRET_SETTINGS
    )


def _withheld_from_pods(name: str) -> bool:
    """Return whether no pod's settings Secret may carry the setting.

    The inbound webhook reads the webhook signing secrets, SLACK_SHARED_SIGNING_SECRET,
    SLACK_SHARED_APP_TOKEN, SLACK_PLATFORM_ACTION_KEY, and each tenant's action key from Secrets
    of its own, and the Slack
    posting service reads SLACK_SHARED_BOT_TOKEN from one. The tenant broker reads
    BROKER_ONLY_SETTINGS from its own Secret. Only a tenant's review worker receives a review
    signing key, its own, which the render adds to its Secret alone.
    """
    from services.integration.tenant_secrets import ESCALATION_ACTION_KEY_ENV_PREFIX

    return (
        _repo_intelligence_credential(name)
        or _webhook_secret(name)
        or name.startswith(ESCALATION_ACTION_KEY_ENV_PREFIX)
        or name in SHARED_SLACK_SECRETS
        or name in REVIEW_SIGNING_KEY_SETTINGS
        or name in BROKER_ONLY_SETTINGS
        or name == PLATFORM_ACTION_KEY_SETTING
    )


def tenant_broker_objects(inputs: RenderInputs) -> list[dict[str, Any]]:
    """Return the tenant broker's Secret of BROKER_ONLY_SETTINGS, its local certificate, the
    platform image policy it admits images under, and the platform registries.yaml it issues
    registry tokens for."""
    from services.server_tls import LOOPBACK

    from scripts.slack_poster_tls import local_material

    names = [
        TENANT_BROKER,
        f"{TENANT_BROKER}.{inputs.settings.k8s_namespace}.svc.cluster.local",
        inputs.settings.k8s_compose_address,
        LOOPBACK,
    ]
    material = local_material(names, leaf=TENANT_BROKER)
    config_yaml, _ = operator_config(env_config_dir(root=inputs.root))
    return [
        secret(TENANT_BROKER, {name: inputs.env.get(name) or "" for name in BROKER_ONLY_SETTINGS}),
        secret(TENANT_BROKER_TLS, {"tls.crt": material.certificate, "tls.key": material.key}),
        config_map(
            TENANT_BROKER_CONFIG,
            {
                name: text
                for name, text in config_yaml.items()
                if name in TENANT_BROKER_PLATFORM_FILES
            },
        ),
    ]


def webhook_platform_objects(inputs: RenderInputs) -> list[dict[str, Any]]:
    """Return the inbound webhook's Secret of SLACK_PLATFORM_ACTION_KEY."""
    key = inputs.env.get(PLATFORM_ACTION_KEY_SETTING) or ""
    return [secret(WEBHOOK_PLATFORM, {PLATFORM_ACTION_KEY_SETTING: key})]


def _secret_env(name: str, secret_name: str) -> dict[str, Any]:
    return {"name": name, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": name}}}


def admit_platform_actions(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give the inbound webhook SLACK_PLATFORM_ACTION_KEY, and expose the Slack posting service's
    management listener to the local management plane in Compose.

    The posting service verifies the management plane's local issuer tokens with
    LOCAL_IDENTITY_ISSUER_KEY of the tenant broker's Secret. Its management listener admits any
    source, as the tenant broker's does, and verifies each caller's token.
    """
    from services.slack_poster import MANAGEMENT_PORT

    from scripts.webhook_eks_render import SLACK_POSTER, WEBHOOK

    webhook = _find_document(documents, "Deployment", PLATFORM_NAMESPACE, WEBHOOK)
    if webhook is not None:
        container = next(
            c for c in webhook["spec"]["template"]["spec"]["containers"] if c["name"] == WEBHOOK
        )
        container.setdefault("env", []).append(
            _secret_env(PLATFORM_ACTION_KEY_SETTING, WEBHOOK_PLATFORM)
        )
    poster = _find_document(documents, "Deployment", PLATFORM_NAMESPACE, SLACK_POSTER)
    if poster is None:
        return documents
    container = next(
        c for c in poster["spec"]["template"]["spec"]["containers"] if c["name"] == SLACK_POSTER
    )
    container.setdefault("env", []).append(_secret_env(ISSUER_KEY_SETTING, TENANT_BROKER))
    selector = {"app.kubernetes.io/name": SLACK_POSTER}
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": _metadata(SLACK_POSTER_MANAGEMENT, PLATFORM_NAMESPACE),
        "spec": {
            "type": "LoadBalancer",
            "selector": selector,
            "ports": [{"name": "management", "port": MANAGEMENT_PORT, "targetPort": "management"}],
        },
    }
    policy = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": _metadata(f"{SLACK_POSTER_MANAGEMENT}-ingress", PLATFORM_NAMESPACE),
        "spec": {
            "podSelector": {"matchLabels": selector},
            "policyTypes": ["Ingress"],
            "ingress": [{"ports": [{"protocol": "TCP", "port": MANAGEMENT_PORT}]}],
        },
    }
    return [*documents, service, policy]


def coordination_objects(inputs: RenderInputs) -> list[dict[str, Any]]:
    """Return the coordination service's certificate, issued from the local CA for the name the
    tenant pods reach it by and the loopback address its health probe connects to."""
    from services.server_tls import LOOPBACK

    from scripts.slack_poster_tls import local_material

    names = [
        COORDINATION,
        f"{COORDINATION}.{inputs.settings.k8s_namespace}.svc.cluster.local",
        LOOPBACK,
    ]
    material = local_material(names, leaf=COORDINATION)
    return [secret(COORDINATION_TLS, {"tls.crt": material.certificate, "tls.key": material.key})]


def _find_document(
    documents: list[dict[str, Any]], kind: str, namespace: str, name: str
) -> dict[str, Any] | None:
    return next(_matching(documents, kind, namespace, name), None)


def _localize_review_worker(
    documents: list[dict[str, Any]],
    review: dict[str, Any],
    tenant: str,
    bundle: Mapping[str, str],
    tenant_env: Mapping[str, str],
    signing_key: str | None,
) -> None:
    """Give the tenant's review worker the tenant's bundle, settings, and review signing key."""
    namespace = review["metadata"]["namespace"]
    bundle_map = config_map(TENANT_BUNDLE, bundle)
    bundle_map["metadata"]["namespace"] = namespace
    documents.append(bundle_map)
    _project_bundle(review, tenant, sorted(bundle))
    values = {
        key: value for key, value in tenant_env.items() if key not in REVIEW_WITHHELD_SETTINGS
    }
    if signing_key:
        values[REVIEW_SIGNING_KEY_ENV] = signing_key
    _document(documents, "Secret", namespace, PLATFORM_ENV)["data"] = secret(PLATFORM_ENV, values)[
        "data"
    ]
    files = _document(documents, "Secret", namespace, CONFIG_SECRETS)
    files["data"] = {
        key: value for key, value in files["data"].items() if key not in TENANT_OWNED_FILES
    }
    digest = settings_digest(values)
    template = review["spec"]["template"].setdefault("metadata", {})
    template.setdefault("annotations", {})[TENANT_SETTINGS_HASH] = digest


def localize_tenants(
    documents: list[dict[str, Any]], inputs: RenderInputs, names: Iterable[str]
) -> list[dict[str, Any]]:
    """Give each tenant's worker its own config bundle and its own settings.

    Each tenant receives the platform settings that NON_CREDENTIAL_SETTINGS names, with its own
    settings file applied over them, and TENANTS, the list of every tenant. No other platform
    setting reaches a tenant pod, so a setting added to config/local/platform.env stays out of the
    tenant namespaces until NON_CREDENTIAL_SETTINGS names it. Each tenant must name its own
    repositories, and with more than one tenant, each rebar tenant's store must lie in its own
    workspace and sync to its own bucket location. No two tenants may claim one value only one
    tenant may hold, such as the channel of a tenant on the shared Slack app, a Slack app ID, or a
    Jira project and intake label.

    Each tenant's MCP gateway reads the same settings and bundle as its worker, so each tenant
    must hold an MCP_GATEWAY_TOKEN of its own, which no other tenant shares.

    Every tenant's worker receives its own repository intelligence token and none of the
    repository intelligence tokens or the key of the platform settings. A tenant's settings file
    may not set them. The worker's settings hash covers its settings file and the token, so a
    change to either restarts the worker.

    Each tenant's review worker reads the same bundle and settings without the tenant's
    integration credentials and repository intelligence token, and with the tenant's
    REVIEW_SIGNING_KEY, which no other pod receives. While review signing is enabled for the
    tenant, the tenant must hold a review signing key of its own, which no other tenant shares.

    No tenant pod receives the platform Langfuse keys, the LiteLLM master key, or a credential of
    the Langfuse datastores or MinIO. Tenant pods export telemetry only to the collector.

    No tenant pod receives a platform database credential. Each connects to DATABASE_URL without
    its user and password, as the tenant's own login role PGUSER, with the PGPASSWORD of the
    tenant's settings file. Each reaches the evidence and sandbox transfer buckets with the
    tenant's own MinIO login of its settings file, whose policy admits only the tenant's prefix.

    Every tenant pod receives REBAR_REVIEW_NATIVE=false, so the tenant's review worker makes its
    model calls through LiteLLM with the run's key, as every other tenant model call does.

    The sandbox template writer mounts a platform-namespace copy of every tenant's bundle, and none
    of their settings.

    The bundle is left out of the config hash, so an apply that changes only bundle contents
    reaches the running worker through the kubelet's ConfigMap sync without a restart.
    """
    from services.integration.tickets.backend import REBAR
    from services.repository_intelligence.tenant_tokens import tenant_tokens

    from scripts.tenant_config import apply_tenant_settings, read_tenant_settings
    from scripts.tenant_render import (
        GATEWAY,
        REVIEW_WORKER,
        TEMPLATE_WRITER,
        WORKER,
        review_namespace,
        worker_namespace,
    )

    settings, network = inputs.settings, inputs.network
    address = settings.k8s_compose_address
    platform_dir = env_config_dir(root=inputs.root)
    directory = platform_dir / "tenants"
    names = list(names)
    own: dict[str, dict[str, str]] = {}
    for name in names:
        values = read_tenant_settings(directory, name)
        if values is None:
            raise ValueError(
                f"tenant {name} has no settings file. Copy "
                f"config/local/tenants/tenant.example.env to config/local/tenants/{name}.env"
            )
        own[name] = values
    signing = {
        name: apply_tenant_settings(settings, values).review_signing_enabled
        for name, values in own.items()
    }
    platform = {
        key: value
        for key, value in rewrite_env(inputs.env, network, address).values.items()
        if key.upper() in NON_CREDENTIAL_SETTINGS
    }
    platform[REBAR_REVIEW_NATIVE_SETTING] = "false"
    if "DATABASE_URL" in platform:
        platform["DATABASE_URL"] = without_credentials(platform["DATABASE_URL"])
    present = {key: value for key, value in inputs.env.items() if value is not None}
    tokens = tenant_tokens(
        names, key=present.get("REPO_INTELLIGENCE_TOKEN_KEY", "").strip(), environ=present
    )
    listed = ",".join(names)
    default_backend = str(Settings.model_fields["ticket_backend"].default)
    result = list(documents)
    writer = _find_document(result, "Deployment", settings.k8s_namespace, TEMPLATE_WRITER)
    pod_env: dict[str, dict[str, str]] = {}
    stores: dict[str, TicketStore] = {}
    backends: dict[str, str] = {}
    review_keys: dict[str, str] = {}
    for name in names:
        namespace = worker_namespace(name)
        bundle = tenant_bundle(directory / name)
        if "repositories.yaml" not in bundle:
            raise ValueError(
                f"tenant {name} names no repositories. Copy "
                "config/local/tenants/tenant.example/ to "
                f"config/local/tenants/{name}/ and edit its repositories.yaml"
            )
        worker = _document(result, "Deployment", namespace, WORKER)
        _persist_bundle_store(worker, name)
        gateway = _find_document(result, "Deployment", namespace, GATEWAY)
        pods = [worker] if gateway is None else [worker, gateway]
        bundle_map = config_map(TENANT_BUNDLE, bundle)
        bundle_map["metadata"]["namespace"] = namespace
        result.append(bundle_map)
        for pod in pods:
            _project_bundle(pod, name, sorted(bundle))
        if writer is not None:
            writer_map = config_map(f"{TENANT_BUNDLE}-{name}", bundle)
            writer_map["metadata"]["namespace"] = settings.k8s_namespace
            result.append(writer_map)
            _project_bundle(writer, name, sorted(bundle), writer_map["metadata"]["name"])
        files = _document(result, "Secret", namespace, CONFIG_SECRETS)
        hashed = {
            key: value
            for key, value in own[name].items()
            if not _webhook_secret(key) and key not in REVIEW_SIGNING_KEY_SETTINGS
        }
        pod_env[name] = {
            key: qualify_in_cluster_services(value, settings.k8s_namespace)
            for key, value in {
                **platform,
                **_pod_settings(hashed, network, address),
                "TENANTS": listed,
            }.items()
        }
        if name in tokens:
            pod_env[name][REPO_INTELLIGENCE_CALLER_ENV] = tokens[name]
            hashed[REPO_INTELLIGENCE_CALLER_ENV] = tokens[name]
        env = _document(result, "Secret", namespace, PLATFORM_ENV)
        env["data"] = secret(PLATFORM_ENV, pod_env[name])["data"]
        digest = settings_digest(hashed)
        for pod in pods:
            template = pod["spec"]["template"].setdefault("metadata", {})
            template.setdefault("annotations", {})[TENANT_SETTINGS_HASH] = digest
        files["data"] = {
            key: value for key, value in files["data"].items() if key not in TENANT_OWNED_FILES
        }
        review = _find_document(result, "Deployment", review_namespace(name), REVIEW_WORKER)
        if review is not None:
            review_keys[name] = (own[name].get(REVIEW_SIGNING_KEY_ENV) or "").strip()
            _localize_review_worker(
                result, review, name, bundle, pod_env[name], own[name].get(REVIEW_SIGNING_KEY_ENV)
            )
        backend = pod_env[name].get("TICKET_BACKEND") or default_backend
        backends[name] = backend
        if backend.strip().lower() == REBAR:
            stores[name] = ticket_store(bundle)
        _refuse_invalid_registries(platform_dir, name, bundle, inputs.env)
    if len(names) > 1:
        refuse_shared_stores(stores)
        _refuse_shared_schedules(pod_env)
        _refuse_shared_slack_credentials(pod_env)
        _refuse_claim_clashes(platform_dir, backends)
    if any(_find_document(result, "Deployment", worker_namespace(n), GATEWAY) for n in names):
        _refuse_gateway_tokens(pod_env)
    _refuse_review_signing_keys(review_keys, signing)
    return result


def trust_local_ca(documents: list[dict[str, Any]], ca: str) -> None:
    """Add the local CA to PLATFORM_CA_PEM of every platform settings Secret, and make it the
    TEMPORAL_TLS_CA each pod verifies the Temporal frontend with.

    The platform image trusts PLATFORM_CA_PEM beside the system roots, so its pods verify LiteLLM
    and the Compose services, whose certificates the local CA issues. A PEM spans lines, which
    the env file the settings come from cannot hold, so it is set here.
    """
    encoded_ca = base64.b64encode(f"{ca.strip()}\n".encode()).decode()
    for document in documents:
        if document.get("kind") != "Secret" or document["metadata"]["name"] != PLATFORM_ENV:
            continue
        data = document.setdefault("data", {})
        existing = base64.b64decode(data.get("PLATFORM_CA_PEM", "")).decode().strip()
        combined = existing if ca.strip() in existing else f"{existing}\n{ca.strip()}".strip()
        data["PLATFORM_CA_PEM"] = base64.b64encode(f"{combined}\n".encode()).decode()
        data["TEMPORAL_TLS_CA"] = encoded_ca


def render(inputs: RenderInputs, overlay: Path = OVERLAY) -> list[dict[str, Any]]:
    """Return the namespaces, then the overlay, then the generated config, ready to apply."""
    from scripts.litellm_tls import local_objects
    from scripts.local_tenants import local_tenant_names
    from scripts.tenant_render import SANDBOX_NAMESPACE, tenantize
    from scripts.validation_job import set_validation_image
    from scripts.webhook_render import localize_webhook, slack_poster_tls_objects

    directory = inputs.root / overlay
    names = local_tenant_names(env_config_dir(root=inputs.root))
    ca, litellm_objects = local_objects(inputs.settings.k8s_namespace, SANDBOX_NAMESPACE)
    generated = [
        *generated_objects(inputs, names),
        *slack_poster_tls_objects(inputs),
        *litellm_objects,
        config_map(LOCAL_CA, {"ca.pem": ca}),
        *tenant_broker_objects(inputs),
        *webhook_platform_objects(inputs),
        *coordination_objects(inputs),
    ]
    documents = namespaces(directory) + kustomize(directory) + generated
    set_images(documents, inputs.build_id, inputs.image_registry)
    registry = f"{inputs.image_registry.rstrip('/')}/" if inputs.image_registry else ""
    set_validation_image(documents, f"{registry}{PLATFORM_IMAGE}:{inputs.build_id}")
    set_build_id(documents, inputs.build_id)
    add_bedrock_relay(documents, inputs.settings)
    tenants = local_tenants(names, documents, inputs.root)
    documents = localize_tenants(
        tenantize(documents, tenants),
        inputs,
        [tenant.name for tenant in tenants],
    )
    documents = localize_webhook(documents, inputs, [tenant.name for tenant in tenants])
    documents = admit_platform_actions(documents)
    trust_local_ca(documents, ca)
    stamp_config_hash(documents, generated)
    return retarget_namespaces(
        documents,
        {
            PLATFORM_NAMESPACE: inputs.settings.k8s_namespace,
            SANDBOX_NAMESPACE: inputs.settings.openhands_sandbox_namespace,
        },
    )


def dump(documents: Iterable[Mapping[str, Any]]) -> str:
    return yaml.safe_dump_all(list(documents), sort_keys=False)


def main(argv: list[str] | None = None) -> int:
    import argparse

    from dotenv import dotenv_values

    from scripts.cluster_env import compose_config, compose_network
    from scripts.config import get_settings
    from scripts.env_file import platform_env_path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--compose-file", action="append", default=[], dest="compose_files")
    parser.add_argument("--env-file", type=Path, default=platform_env_path())
    args = parser.parse_args(argv)

    settings = get_settings()
    inputs = RenderInputs(
        settings=settings,
        env=dotenv_values(args.env_file),
        network=compose_network(compose_config(args.compose_files)),
        build_id=args.build_id,
    )
    sys.stdout.write(dump(render(inputs)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
