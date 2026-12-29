"""Default-deny inventory of the credentials and grants that reach tenant namespaces and roles.

The check lists every tenant credential the platform allows and reports anything else it finds in
five places:

- the AWS and local renders of a tenant's namespaces, every container env, envFrom source, Secret
  volume, and SecretProviderClass object
- the Terraform of the tenant-boundary, eks-cluster, secret-store, and private-bedrock modules,
  every statement of a tenant role's identity policies, every resource policy statement that
  admits a tenant role, every platform secret the secret store admits tenant roles to, and every
  Pod Identity binding of a tenant namespace, which only the management plane may create
- the database migrations, every grant to a tenant role
- the identity policy templates the management plane gives the tenant roles it creates, every
  statement of which must name only the tenant's own resources
- the ROLE_SPECS of services/tenant_admin/aws.py, from which the management plane creates the Pod
  Identity bindings of a tenant's roles, every one of which must bind a namespace of that tenant

Any finding fails the check.
"""

from __future__ import annotations

import argparse
import ast
import base64
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts.tenant_settings import NON_CREDENTIAL_SETTINGS

if TYPE_CHECKING:
    from services.tenant_admin.aws import RoleSpec

REPOSITORY = Path(__file__).resolve().parents[1]
NAME_PREFIX = "agentic-platform"
FIXTURE_TENANT = "adp"
ACCOUNT = "111111111111"
REGION = "us-east-1"


@dataclass(frozen=True, order=True)
class Finding:
    place: str
    subject: str
    detail: str

    def __str__(self) -> str:
        return f"{self.place} {self.subject} {self.detail}"


# Renders

# Platform secrets a tenant may read, because they hold a CA certificate and no authority.
PUBLIC_PLATFORM_SECRETS = frozenset({"temporal_ca"})
_EMBEDDED_PASSWORD = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
POD_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"})


def tenant_credential(name: str) -> bool:
    from scripts.k8s_render import TENANT_OWNED_FILES
    from scripts.k8s_render_refusals import REPO_INTELLIGENCE_CALLER_ENV
    from scripts.tenant_settings import tenant_may_set

    return (
        name in TENANT_OWNED_FILES
        or name == REPO_INTELLIGENCE_CALLER_ENV
        or tenant_may_set(_setting_name(name))
    )


def _setting_name(name: str) -> str:
    return name.upper().replace("-", "_").replace(".", "_")


def _setting_finding(name: str, value: str | None) -> str | None:
    """Return the finding detail of a setting a tenant pod receives, or None when it is allowed."""
    if tenant_credential(name):
        return None
    if _setting_name(name) not in NON_CREDENTIAL_SETTINGS:
        return name
    if value and _EMBEDDED_PASSWORD.search(value):
        return f"{name} with a password"
    return None


def tenant_namespaces(tenants: Iterable[str]) -> dict[str, str]:
    from scripts.tenant_render import review_namespace, sandbox_namespace, worker_namespace

    return {
        namespace(tenant): tenant
        for tenant in tenants
        for namespace in (worker_namespace, review_namespace, sandbox_namespace)
    }


def _pod_spec(document: Mapping[str, Any]) -> Mapping[str, Any] | None:
    kind = document.get("kind")
    if kind not in POD_KINDS:
        return None
    spec = document.get("spec") or {}
    if kind == "Pod":
        return spec
    if kind == "CronJob":
        spec = (spec.get("jobTemplate") or {}).get("spec") or {}
    return (spec.get("template") or {}).get("spec") or {}


def _values(document: Mapping[str, Any]) -> dict[str, str]:
    values = dict(document.get("stringData") or {})
    for key, encoded in (document.get("data") or {}).items():
        if document.get("kind") == "Secret":
            values[key] = base64.b64decode(encoded or "").decode(errors="replace")
        else:
            values[key] = encoded
    return values


def render_findings(
    place: str, documents: Iterable[Mapping[str, Any]], tenants: Iterable[str]
) -> list[Finding]:
    """Report every credential a render hands a tenant namespace beyond the tenant's own."""
    documents = list(documents)
    namespaces = tenant_namespaces(tenants)
    objects = {
        (
            d.get("kind"),
            d.get("metadata", {}).get("namespace"),
            d.get("metadata", {}).get("name"),
        ): d
        for d in documents
    }
    found: set[Finding] = set()
    for document in documents:
        metadata = document.get("metadata") or {}
        namespace = metadata.get("namespace")
        if namespace not in namespaces:
            continue
        subject = f"{namespace} {document['kind']}/{metadata.get('name')}"
        if document["kind"] == "SecretProviderClass":
            for detail in _provider_findings(document, namespaces[namespace]):
                found.add(Finding(place, subject, detail))
        spec = _pod_spec(document)
        if spec is None:
            continue
        for detail in _pod_findings(spec, namespace, objects):
            found.add(Finding(place, subject, detail))
    return sorted(found)


def _provider_findings(provider: Mapping[str, Any], tenant: str) -> Iterator[str]:
    own = f"{NAME_PREFIX}/tenants/{tenant}/"
    for entry in json.loads(provider["spec"]["parameters"]["objects"]):
        name = entry["objectName"].split(":secret:", 1)[-1]
        if name.startswith(own):
            continue
        key = name.rsplit("/", 1)[-1]
        if not name.startswith(f"{NAME_PREFIX}/tenants/") and key in PUBLIC_PLATFORM_SECRETS:
            continue
        yield f"secret {name.removeprefix(f'{NAME_PREFIX}/')}"


def _pod_findings(
    spec: Mapping[str, Any], namespace: str, objects: Mapping[tuple, Mapping[str, Any]]
) -> Iterator[str]:
    for container in [*spec.get("initContainers", []), *spec.get("containers", [])]:
        for entry in container.get("env") or []:
            reason = _setting_finding(entry["name"], _env_value(entry, namespace, objects))
            if reason:
                yield f"env {reason}"
        for source in container.get("envFrom") or []:
            for kind, reference in (("ConfigMap", "configMapRef"), ("Secret", "secretRef")):
                if reference not in source:
                    continue
                name = source[reference]["name"]
                held = objects.get((kind, namespace, name))
                if held is None:
                    if kind == "Secret":
                        yield f"envFrom Secret/{name} outside the render"
                    continue
                prefix = source.get("prefix", "")
                for key, value in _values(held).items():
                    reason = _setting_finding(f"{prefix}{key}", value)
                    if reason:
                        yield f"env {reason}"
    for volume in spec.get("volumes") or []:
        secrets = []
        if "secret" in volume:
            secrets.append(volume["secret"].get("secretName", ""))
        for source in (volume.get("projected") or {}).get("sources") or []:
            if "secret" in source:
                secrets.append(source["secret"].get("name", ""))
        for name in secrets:
            held = objects.get(("Secret", namespace, name))
            if held is None:
                yield f"volume Secret/{name} outside the render"
                continue
            for key, value in _values(held).items():
                reason = _setting_finding(key, value)
                if reason:
                    yield f"volume Secret/{name} {reason}"


def _env_value(
    entry: Mapping[str, Any], namespace: str, objects: Mapping[tuple, Mapping[str, Any]]
) -> str | None:
    if "value" in entry:
        return str(entry["value"])
    source = entry.get("valueFrom") or {}
    for kind, reference in (("ConfigMap", "configMapKeyRef"), ("Secret", "secretKeyRef")):
        if reference in source:
            held = objects.get((kind, namespace, source[reference]["name"]))
            return None if held is None else _values(held).get(source[reference]["key"])
    return None


def kustomize(overlay: Path) -> list[dict[str, Any]]:
    import yaml
    from services import process

    if shutil.which("kubectl") is None:
        raise SystemExit(
            "kubectl renders the tenant manifests the isolation check reads. Install kubectl and "
            "put it on PATH."
        )
    rendered = process.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(overlay)],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [document for document in yaml.safe_load_all(rendered) if document]


def _secret_arn(name: str) -> str:
    return f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{NAME_PREFIX}/{name}"


def aws_inputs(overlay: list[dict[str, Any]]) -> dict[str, Any]:
    """Return deployer inputs that grant the tenant every secret its overlay providers name.

    Every key the overlay lists stays in the render, so the check sees each object a tenant
    provider asks for, whichever of them the deployer's inputs would grant.
    """
    from scripts.eks_render import TENANT_ONLY_SECRETS, secret_key

    registry = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{NAME_PREFIX}"
    keys = {
        secret_key(entry["objectName"])
        for document in overlay
        if document.get("kind") == "SecretProviderClass"
        for entry in json.loads(document["spec"]["parameters"]["objects"])
    }
    own = sorted({key for key in keys if tenant_credential(key)} | set(TENANT_ONLY_SECRETS))
    granted = sorted(keys - set(own))
    return {
        "images": {
            "platform": f"{registry}/platform:1@sha256:{'a' * 64}",
            "opa": f"{registry}/opa:1@sha256:{'b' * 64}",
            "litellm": f"{registry}/litellm:1@sha256:{'c' * 64}",
        },
        "image_settings": {
            name: f"{registry}/{name.lower()}:1"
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
            "LITELLM_DATABASE_HOST": "aurora.cluster-x.us-east-1.rds.amazonaws.com",
            "LITELLM_DATABASE_PORT": "5432",
        },
        "platform_environment": {
            "DATABASE_URL": "postgresql+asyncpg://aurora:5432/agent_platform",
            "PLATFORM_CA_PEM": "-----BEGIN CERTIFICATE-----\nca\n-----END CERTIFICATE-----",
        },
        "environment_config": {
            "repositories.yaml": "version: 1\n",
            "platform-escalation.yaml": "config_version: 1\n",
        },
        "security_groups": {
            "cluster": "sg-cluster",
            "temporal_client": "sg-temporal",
            "internal_client": "sg-internal",
        },
        "secrets": {key: _secret_arn(key) for key in keys},
        "tenants": [
            {
                "name": FIXTURE_TENANT,
                "workspace_volume_handle": f"fs-1::fsap-{FIXTURE_TENANT}",
                "rebar_roles": {
                    "reader": f"arn:aws:iam::{ACCOUNT}:role/{FIXTURE_TENANT}-reader",
                    "writer": f"arn:aws:iam::{ACCOUNT}:role/{FIXTURE_TENANT}-writer",
                },
                "secrets": {key: _secret_arn(f"tenants/{FIXTURE_TENANT}/{key}") for key in own},
                "platform_secrets": granted,
                "review_platform_secrets": granted,
                "settings": {"TICKET_BACKEND": "rebar"},
                "config_bucket": f"{NAME_PREFIX}-tenant-config",
            }
        ],
        "model_limits": {
            "monthly_budget_usd": 250,
            "rpm_limit": 0,
            "tpm_limit": 200000,
            "run_budget_usd": 2.5,
        },
        "sandbox_quota": {"requests.cpu": "8", "pods": "20"},
        "vpc_cidr": "10.42.0.0/16",
        "service_cidr": "10.100.0.0/16",
        "gate_egress_cidrs": ["10.42.1.0/24"],
        "ingress": {
            "webhook_certificate_arn": f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/webhook",
            "mcp_gateway_certificate_arn": "",
            "mcp_gateway_client_cidrs": [],
        },
    }


def aws_render(root: Path = REPOSITORY) -> list[dict[str, Any]]:
    from scripts import eks_render

    overlay = kustomize(root / "deploy" / "kubernetes" / "aws")
    documents, _ = eks_render.render(overlay, aws_inputs(overlay), root)
    return documents


# The compose services whose published ports the local render's endpoints name.
LOCAL_SERVICES = {
    service: {"ports": [{"target": port, "published": str(port)}]}
    for service, port in (
        ("repo-intelligence", 8120),
        ("coordination-service", 8130),
        ("temporal", 7233),
    )
}
LOCAL_CHECKOUT_DIRECTORIES = ("deploy", "openhands/policies", "config/policies", "config/platform")


def local_render(root: Path = REPOSITORY) -> list[dict[str, Any]]:
    """Render the local stack for one tenant under the example platform settings."""
    from dotenv import dotenv_values

    from scripts.cluster_env import compose_network
    from scripts.config import settings_from
    from scripts.k8s_render import RenderInputs, render

    local = root / "config" / "local"
    template = local / "tenants" / "tenant.example"
    with tempfile.TemporaryDirectory() as directory:
        checkout = Path(directory)
        for name in LOCAL_CHECKOUT_DIRECTORIES:
            shutil.copytree(root / name, checkout / name)
        config = checkout / "config" / "local"
        tenant = config / "tenants" / FIXTURE_TENANT
        tenant.mkdir(parents=True)
        for name in ("integrations.yaml", "image_policy.yaml", "rebar-store-aws-config"):
            shutil.copyfile(local / f"{name}.example", config / name)
        for name in ("github.yaml", "jira.yaml", "repositories.yaml"):
            shutil.copyfile(template / name, tenant / name)
        (config / "tenants" / f"{FIXTURE_TENANT}.env").write_text(
            f"MCP_GATEWAY_TOKEN={FIXTURE_TENANT}-gateway-token\n"
            f"REVIEW_SIGNING_KEY={FIXTURE_TENANT}-review-key\n"
        )
        settings = settings_from(
            None,
            sandbox_tls_sidecar_image=f"registry.example/tls-sidecar@sha256:{'e' * 64}",
        )
        return render(
            RenderInputs(
                settings=settings,
                env=dict(dotenv_values(local / "platform.env.example")),
                network=compose_network({"services": LOCAL_SERVICES}),
                build_id="0.0.0.1",
                root=checkout,
            )
        )


# Terraform

TERRAFORM = Path("infra") / "terraform"
TERRAFORM_ROOTS = (
    "tenant-boundary",
    "eks-cluster",
    "secret-store",
    "examples/private-bedrock",
)
# Modules whose every identity policy belongs to a role tagged for one tenant, with their children.
TENANT_MODULES = ("tenant-boundary",)
# A permissions boundary caps a tenant role's grants and grants nothing itself.
PERMISSIONS_BOUNDARIES = frozenset({("tenant-boundary", "aws_iam_policy.boundary")})
IDENTITY_POLICIES = {
    "aws_iam_policy": "policy",
    "aws_iam_role_policy": "policy",
    "aws_ssoadmin_permission_set_inline_policy": "inline_policy",
}
RESOURCE_POLICIES = dict.fromkeys(
    (
        "aws_secretsmanager_secret_policy",
        "aws_kms_key",
        "aws_kms_key_policy",
        "aws_s3_bucket_policy",
        "aws_ecr_repository_policy",
        "aws_ecr_registry_policy",
        "aws_sqs_queue_policy",
        "aws_sns_topic_policy",
    ),
    "policy",
) | {"aws_iam_role": "assume_role_policy"}
OWN = "own"
ANY = "any"
# The actions a tenant role may hold. An own action must name only the tenant's own resources.
TENANT_ACTIONS = {
    "secretsmanager:GetSecretValue": OWN,
    "secretsmanager:DescribeSecret": OWN,
    "kms:Decrypt": OWN,
    "kms:Encrypt": OWN,
    "kms:GenerateDataKey": OWN,
    "kms:DescribeKey": OWN,
    "kms:CreateGrant": OWN,
    "kms:RetireGrant": OWN,
    "s3:ListBucket": OWN,
    "s3:ListBucketVersions": OWN,
    "s3:GetObject": OWN,
    "s3:GetObjectVersion": OWN,
    "s3:PutObject": OWN,
    "s3:PutObjectTagging": OWN,
    "s3:DeleteObject": OWN,
    "s3:GetObjectRetention": OWN,
    "s3:PutObjectRetention": OWN,
    "sts:AssumeRole": OWN,
    "sts:TagSession": OWN,
    "ecr:CreateRepository": OWN,
    "ecr:TagResource": OWN,
    "ecr:InitiateLayerUpload": OWN,
    "ecr:UploadLayerPart": OWN,
    "ecr:CompleteLayerUpload": OWN,
    "ecr:PutImage": OWN,
    "signer:SignPayload": OWN,
    "signer:GetSigningProfile": OWN,
    "rds-db:connect": OWN,
    "sns:Publish": OWN,
    "sns:ListSubscriptionsByTopic": OWN,
    "ecr:BatchGetImage": ANY,
    "ecr:GetDownloadUrlForLayer": ANY,
    "ecr:BatchCheckLayerAvailability": ANY,
    "ecr:DescribeImages": ANY,
    "ecr:GetAuthorizationToken": ANY,
    "signer:GetRevocationStatus": ANY,
    # A bucket's Object Lock configuration holds its lock mode and default retention, and no
    # object or tenant data.
    "s3:GetBucketObjectLockConfiguration": ANY,
}
# The Terraform expressions that name the ARN of a PUBLIC_PLATFORM_SECRETS secret. A decrypt of a
# platform key whose encryption context names only these secrets, or the tenant's own, reaches no
# other secret of that key.
PUBLIC_PLATFORM_SECRET_ARNS = frozenset({"module.temporal_control_plane.client_ca_secret_arn"})
_ENCRYPTION_CONTEXT_ARN = "kms:EncryptionContext:SecretARN"
_MATCHING_OPERATORS = frozenset({"ArnEquals", "ArnLike", "StringEquals", "StringLike"})
_TENANT_ROLE = re.compile(r'pod_identity_role_arns\[\s*"tenant_|-tenant-\$\{')
_TENANT_PRINCIPAL = re.compile(r"tenant")
_TENANT_VARIABLE = re.compile(r"\bvar\.tenant\b")
_PRINCIPAL_TAG_VALUE = re.compile(r"\$\$?\{aws:PrincipalTag/")
_RESOURCE_REFERENCE = re.compile(r"\b(aws_[a-z0-9_]+\.[A-Za-z0-9_-]+)")
_MODULE_REFERENCE = re.compile(r"\bmodule\.([A-Za-z0-9_-]+)(?:\[[^\]]*\])?(?:\.([A-Za-z0-9_-]+))?")
_POLICY_REFERENCE = re.compile(r"\baws_iam_policy\.([A-Za-z0-9_-]+)")
_LOCAL_REFERENCE = re.compile(r"\blocal\.([A-Za-z_][A-Za-z0-9_-]*)")
_POLICY_DOCUMENT = re.compile(r"\bdata\.aws_iam_policy_document\.([A-Za-z0-9_-]+)")
_MANAGED_POLICY = re.compile(r"arn:[^\"]*:iam::aws:policy/[^\"]+")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_HEREDOC = re.compile(r"<<-?([A-Za-z_][A-Za-z0-9_]*)\r?\n")


class HclError(ValueError):
    pass


def _skip(text: str, i: int) -> int | None:
    """Return the index after the string, heredoc, or comment at i, or None when none starts."""
    if text.startswith('"', i):
        i += 1
        while i < len(text):
            if text[i] == "\\":
                i += 2
            elif text.startswith(("$${", "%%{"), i):
                i += 3
            elif text.startswith(("${", "%{"), i):
                i = _matching(text, i + 1) + 1
            elif text[i] == '"':
                return i + 1
            else:
                i += 1
        raise HclError("unterminated string")
    if text.startswith("#", i) or text.startswith("//", i):
        end = text.find("\n", i)
        return len(text) if end < 0 else end
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return len(text) if end < 0 else end + 2
    heredoc = _HEREDOC.match(text, i)
    if heredoc:
        marker = re.compile(rf"^[ \t]*{re.escape(heredoc[1])}[ \t]*$", re.MULTILINE)
        end = marker.search(text, heredoc.end())
        return len(text) if end is None else end.end()
    return None


def _matching(text: str, i: int) -> int:
    depth = 0
    while i < len(text):
        after = _skip(text, i)
        if after is not None:
            i = after
            continue
        if text[i] in "([{":
            depth += 1
        elif text[i] in ")]}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise HclError("unbalanced brackets")


def _expression_end(text: str, i: int, *, at_comma: bool = False) -> int:
    while i < len(text):
        if text[i] == "\n" or (at_comma and text[i] == ","):
            return i
        if text.startswith(("#", "//"), i):
            return i
        after = _skip(text, i)
        if after is not None:
            i = after
        elif text[i] in "([{":
            i = _matching(text, i) + 1
        else:
            i += 1
    return i


def _skip_space(text: str, i: int, *, newlines: bool = True, commas: bool = False) -> int:
    while i < len(text):
        if text[i] in " \t\r" or (newlines and text[i] == "\n") or (commas and text[i] == ","):
            i += 1
        elif newlines and text.startswith(("#", "//", "/*"), i):
            i = _skip(text, i) or i + 1
        else:
            break
    return i


@dataclass
class Block:
    kind: str
    labels: tuple[str, ...]
    attributes: dict[str, str]
    blocks: list[Block]

    @property
    def address(self) -> str:
        return ".".join(self.labels)


def parse_body(text: str) -> tuple[dict[str, str], list[Block]]:
    attributes: dict[str, str] = {}
    blocks: list[Block] = []
    i = _skip_space(text, 0)
    while i < len(text):
        name = _IDENTIFIER.match(text, i)
        if name is None:
            raise HclError(f"unexpected {text[i : i + 20]!r}")
        i = _skip_space(text, name.end(), newlines=False)
        if text.startswith("=", i) and not text.startswith("==", i):
            end = _expression_end(text, i + 1)
            attributes[name[0]] = text[i + 1 : end].strip()
            i = _skip_space(text, end)
            continue
        labels = []
        while not text.startswith("{", i):
            if text.startswith('"', i):
                end = _skip(text, i) or i + 1
                labels.append(text[i + 1 : end - 1])
                i = end
            else:
                label = _IDENTIFIER.match(text, i)
                if label is None:
                    raise HclError(f"unexpected {text[i : i + 20]!r}")
                labels.append(label[0])
                i = label.end()
            i = _skip_space(text, i, newlines=False)
        end = _matching(text, i)
        inner_attributes, inner_blocks = parse_body(text[i + 1 : end])
        blocks.append(Block(name[0], tuple(labels), inner_attributes, inner_blocks))
        i = _skip_space(text, end + 1)
    return attributes, blocks


def object_items(text: str) -> dict[str, str] | None:
    """Return the items of an object literal's body, or None for an object for-expression."""
    items: dict[str, str] = {}
    i = _skip_space(text, 0, commas=True)
    if re.match(r"for\s", text[i:]):
        return None
    while i < len(text):
        if text.startswith('"', i):
            end = _skip(text, i) or i + 1
            key = text[i + 1 : end - 1]
        elif text.startswith("(", i):
            end = _matching(text, i) + 1
            key = text[i + 1 : end - 1].strip()
        else:
            name = _IDENTIFIER.match(text, i)
            if name is None:
                return None
            key, end = name[0], name.end()
        i = _skip_space(text, end, newlines=False)
        if not text.startswith(("=", ":"), i):
            return None
        end = _expression_end(text, i + 1, at_comma=True)
        items[key] = text[i + 1 : end].strip()
        i = _skip_space(text, end, commas=True)
    return items


def split_top(text: str) -> list[str]:
    """Split an argument or element list on its top-level commas."""
    parts, start, i = [], 0, 0
    while i < len(text):
        after = _skip(text, i)
        if after is not None:
            i = after
        elif text[i] in "([{":
            i = _matching(text, i) + 1
        elif text[i] == ",":
            parts.append(text[start:i])
            start = i = i + 1
        else:
            i += 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def statements(text: str) -> list[dict[str, str]]:
    """Return every IAM statement object literal in an expression."""
    found = []
    i = 0
    while i < len(text):
        after = _skip(text, i)
        if after is not None:
            i = after
            continue
        if text[i] == "{":
            items = object_items(text[i + 1 : _matching(text, i)])
            if items and "Effect" in items:
                found.append(items)
        i += 1
    return found


def strings(text: str) -> Iterator[str]:
    """Yield every string literal of an expression that holds no interpolation."""
    i = 0
    while i < len(text):
        end = _skip(text, i)
        if end is None:
            i += 1
            continue
        if text.startswith('"', i) and "${" not in text[i:end]:
            yield text[i + 1 : end - 1]
        i = end


def literal(value: str) -> str | None:
    match = re.fullmatch(r'"([^"$]*)"', value.strip())
    return match[1] if match else None


def leaves(text: str) -> list[str]:
    """Split a list expression built with concat and list literals into its elements."""
    text = text.strip()
    while text.startswith("(") and _matching(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    if text.startswith("concat(") and _matching(text, 6) == len(text) - 1:
        return [leaf for part in split_top(text[7:-1]) for leaf in leaves(part)]
    if (
        text.startswith("[")
        and _matching(text, 0) == len(text) - 1
        and not re.match(r"\[\s*for\s", text)
    ):
        return [leaf for part in split_top(text[1:-1]) for leaf in leaves(part)]
    return [text]


@dataclass(eq=False)
class TerraformModule:
    path: Path
    name: str
    resources: dict[str, Block] = field(default_factory=dict)
    locals: dict[str, str] = field(default_factory=dict)
    calls: dict[str, Block] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    _expanded: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path, terraform: Path) -> TerraformModule:
        module = cls(path=path, name=path.relative_to(terraform).as_posix())
        for source in sorted(path.glob("*.tf")):
            try:
                _, blocks = parse_body(source.read_text(encoding="utf-8"))
            except HclError as exc:
                raise HclError(f"{source}: {exc}") from None
            for block in blocks:
                if block.kind in ("resource", "data") and len(block.labels) == 2:
                    prefix = "" if block.kind == "resource" else "data."
                    module.resources[prefix + block.address] = block
                elif block.kind == "locals":
                    module.locals.update(block.attributes)
                elif block.kind == "module" and block.labels:
                    module.calls[block.labels[0]] = block
                elif block.kind == "output" and block.labels:
                    module.outputs[block.labels[0]] = block.attributes.get("value", "")
        return module

    def expand(self, text: str, depth: int = 0) -> str:
        """Inline every local the text names, so the text names what the locals hold."""
        if depth > 30:
            return text

        def inline(match: re.Match[str]) -> str:
            name = match[1]
            if name not in self.locals:
                return match[0]
            if name not in self._expanded:
                self._expanded[name] = self.expand(self.locals[name], depth + 1)
            return f"({self._expanded[name]})"

        return _LOCAL_REFERENCE.sub(inline, text)

    def statements(self, text: str) -> list[dict[str, str]]:
        """Return the statements of a policy expression, with those of the documents it names."""
        found = statements(self.expand(text))
        for name in _POLICY_DOCUMENT.findall(text):
            document = self.resources.get(f"data.aws_iam_policy_document.{name}")
            for block in document.blocks if document else []:
                found.extend(self._document_statements(block))
        return found

    def _document_statements(self, block: Block) -> Iterator[dict[str, str]]:
        substitute = ""
        if block.kind == "dynamic" and block.labels == ("statement",):
            substitute = block.attributes.get("for_each", "")
            block = next((inner for inner in block.blocks if inner.kind == "content"), block)
        elif block.kind != "statement":
            return

        def text(value: str) -> str:
            return self.expand(value.replace("statement.value", f"({substitute})"))

        attributes = block.attributes
        inner = {
            kind: [b for b in block.blocks if b.kind == kind]
            for kind in ("principals", "condition")
        }
        statement = {
            "Effect": text(attributes.get("effect", '"Allow"')),
            "Sid": attributes.get("sid", '""'),
            "Action": text(attributes.get("actions", "")),
            "Resource": text(
                attributes.get("resources", "") or attributes.get("not_resources", "")
            ),
            "Principal": text(
                " ".join(v for b in inner["principals"] for v in b.attributes.values())
            ),
            "Condition": text(
                " ".join(v for b in inner["condition"] for v in b.attributes.values())
            ),
        }
        if "not_actions" in attributes:
            statement["NotAction"] = text(attributes["not_actions"])
        yield statement

    def local_references(self, text: str) -> set[str]:
        """Return every local the text names, directly or through another local."""
        found: set[str] = set()
        pending = [text]
        while pending:
            for name in _LOCAL_REFERENCE.findall(pending.pop()):
                if name in self.locals and name not in found:
                    found.add(name)
                    pending.append(self.locals[name])
        return found

    def source(self, call: str) -> Path | None:
        block = self.calls.get(call)
        source = literal(block.attributes.get("source", "")) if block else None
        return (self.path / source).resolve() if source and source.startswith(".") else None


class Terraform:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.modules: dict[Path, TerraformModule] = {}

    def module(self, path: Path) -> TerraformModule:
        path = path.resolve()
        if path not in self.modules:
            self.modules[path] = TerraformModule.load(path, (self.root / TERRAFORM).resolve())
        return self.modules[path]

    def named(self, name: str) -> TerraformModule:
        return self.module(self.root / TERRAFORM / name)

    def children(self, module: TerraformModule) -> Iterator[TerraformModule]:
        for call in module.calls:
            source = module.source(call)
            if source is not None and source.is_dir():
                child = self.module(source)
                yield child
                yield from self.children(child)

    def policies(
        self, module: TerraformModule, text: str, depth: int = 0
    ) -> set[tuple[TerraformModule, str]]:
        """Return the identity policies an expression names, through module outputs too."""
        found = {
            (module, f"aws_iam_policy.{name}")
            for name in _POLICY_REFERENCE.findall(text)
            if f"aws_iam_policy.{name}" in module.resources
        }
        if depth > 3:
            return found
        for call, output in _MODULE_REFERENCE.findall(text):
            source = module.source(call)
            if source is None or not source.is_dir():
                continue
            child = self.module(source)
            outputs = [child.outputs[output]] if output in child.outputs else []
            for value in outputs or child.outputs.values():
                found |= self.policies(child, child.expand(value), depth + 1)
        return found

    @cached_property
    def platform_secret_keys(self) -> frozenset[str]:
        """Return the keys of the platform secret store, from its catalog locals."""
        store = self.named("secret-store")
        catalog = {}
        for name in ("generated_secrets", "external_secrets", "database_roles"):
            text = store.locals.get(name, "").strip()
            items = object_items(text[1:-1]) if text.startswith("{") else None
            if not items:
                raise HclError(f"secret-store defines no {name} object, which the check reads")
            catalog[name] = items
        return frozenset(
            {*catalog["generated_secrets"], *catalog["external_secrets"]}
            | {f"database_{role}" for role in catalog["database_roles"]}
        )


def _tenant_scoped(module: TerraformModule, text: str, owns: bool) -> bool:
    if _TENANT_VARIABLE.search(text) or _PRINCIPAL_TAG_VALUE.search(text):
        return True
    if not owns:
        return False
    return any(name in module.resources for name in _RESOURCE_REFERENCE.findall(text)) or any(
        call in module.calls for call, _ in _MODULE_REFERENCE.findall(text)
    )


def _actions(text: str) -> list[str]:
    return sorted(set(strings(text)))


def _object(text: str) -> dict[str, str] | None:
    text = text.strip()
    while text.startswith("(") and _matching(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    if not (text.startswith("{") and _matching(text, 0) == len(text) - 1):
        return None
    return object_items(text[1:-1])


def _decrypts_readable_secrets_only(
    module: TerraformModule, own: list[str], condition: str, owns: bool
) -> bool:
    """Return whether a decrypt-only statement limits its encryption context to the secrets a
    tenant may read, a public platform secret or the tenant's own."""
    if own != ["kms:Decrypt"]:
        return False
    secrets: list[str] = []
    for operator, body in (_object(condition) or {}).items():
        context = (_object(body) or {}).get(_ENCRYPTION_CONTEXT_ARN)
        if context is None:
            continue
        if operator not in _MATCHING_OPERATORS:
            return False
        secrets.extend(leaves(context))
    return bool(secrets) and all(
        secret in PUBLIC_PLATFORM_SECRET_ARNS or _tenant_scoped(module, secret, owns)
        for secret in secrets
    )


def identity_findings(
    module: TerraformModule, address: str, policy: str, owns: bool
) -> Iterator[Finding]:
    """Check each statement of a tenant role's identity policy against the tenant actions."""
    subject = f"{module.name} {address}"
    found = module.statements(policy)
    if not found:
        yield Finding("terraform", subject, "holds a policy the check cannot read")
    for index, statement in enumerate(found, 1):
        if literal(statement["Effect"]) == "Deny":
            continue
        sid = literal(statement.get("Sid", "")) or f"statement {index}"
        actions = _actions(statement.get("Action", "") + statement.get("NotAction", ""))
        if "NotAction" in statement:
            yield Finding("terraform", subject, f"{sid} grants NotAction")
        unlisted = [action for action in actions if action not in TENANT_ACTIONS]
        if unlisted:
            yield Finding("terraform", subject, f"{sid} grants {', '.join(unlisted)}")
        own = [action for action in actions if TENANT_ACTIONS.get(action) == OWN]
        if not own:
            continue
        condition = statement.get("Condition", "")
        resources = leaves(statement.get("Resource", "") or statement.get("NotResource", '"*"'))
        if not all(
            _tenant_scoped(module, f"{leaf} {condition}", owns) for leaf in resources
        ) and not _decrypts_readable_secrets_only(module, own, condition, owns):
            yield Finding(
                "terraform", subject, f"{sid} grants {', '.join(own)} beyond the tenant's own"
            )


def terraform_findings(root: Path = REPOSITORY) -> list[Finding]:
    terraform = Terraform(root)
    found: set[Finding] = set()
    tenant_scope: set[Path] = set()
    for name in TENANT_MODULES:
        module = terraform.named(name)
        for each in (module, *terraform.children(module)):
            tenant_scope.add(each.path)
            for address, block in each.resources.items():
                attribute = (
                    IDENTITY_POLICIES.get(block.labels[0]) if block.kind == "resource" else None
                )
                if attribute and (each.name, address) not in PERMISSIONS_BOUNDARIES:
                    policy = block.attributes.get(attribute, "")
                    found.update(identity_findings(each, address, policy, owns=True))
    for name in TERRAFORM_ROOTS:
        module = terraform.named(name)
        if module.path in tenant_scope:
            continue
        found.update(_attached_findings(terraform, module, tenant_scope))
        found.update(_admission_findings(module))
        found.update(_secret_store_findings(terraform, module))
        found.update(_pod_identity_findings(module))
    return sorted(found)


def _attached_findings(
    terraform: Terraform, module: TerraformModule, tenant_scope: set[Path]
) -> Iterator[Finding]:
    """Check the identity policies the module attaches to a tenant role."""
    attached: set[tuple[TerraformModule, str]] = set()
    for address, block in module.resources.items():
        kind = block.labels[0] if block.kind == "resource" else ""
        attributes = block.attributes
        if kind == "aws_ssoadmin_permission_set_inline_policy":
            attached.add((module, address))
            continue
        if kind not in ("aws_iam_role_policy_attachment", "aws_iam_role_policy"):
            continue
        role = module.expand(f"{attributes.get('role', '')} {attributes.get('for_each', '')}")
        if not _TENANT_ROLE.search(role):
            continue
        if kind == "aws_iam_role_policy":
            attached.add((module, address))
            continue
        arns = module.expand(f"{attributes.get('policy_arn', '')} {attributes.get('for_each', '')}")
        for policy in _MANAGED_POLICY.findall(arns):
            yield Finding("terraform", f"{module.name} {address}", f"attaches {policy}")
        attached |= terraform.policies(module, arns)
    for owner, address in attached:
        if owner.path in tenant_scope:
            continue
        block = owner.resources[address]
        attribute = IDENTITY_POLICIES[block.labels[0]]
        yield from identity_findings(
            owner, address, block.attributes.get(attribute, ""), owns=False
        )


def _admission_findings(module: TerraformModule) -> Iterator[Finding]:
    """Report each platform resource policy statement that admits a tenant role."""
    for address, block in module.resources.items():
        attribute = RESOURCE_POLICIES.get(block.labels[0]) if block.kind == "resource" else None
        if attribute is None:
            continue
        for index, statement in enumerate(
            module.statements(block.attributes.get(attribute, "")), 1
        ):
            if literal(statement["Effect"]) == "Deny":
                continue
            admitted = f"{statement.get('Principal', '')} {statement.get('Condition', '')}"
            if _TENANT_PRINCIPAL.search(admitted):
                sid = literal(statement.get("Sid", "")) or f"statement {index}"
                yield Finding("terraform", f"{module.name} {address}", f"{sid} admits tenant roles")


def _secret_store_findings(terraform: Terraform, module: TerraformModule) -> Iterator[Finding]:
    """Report each platform secret a secret store call admits tenant roles to."""
    for call, block in module.calls.items():
        source = module.source(call)
        if source is None or source.name != "secret-store":
            continue
        texts = [
            module.expand(module.locals[name])
            for name in sorted(module.local_references(block.attributes.get("secret_readers", "")))
            if _TENANT_ROLE.search(module.locals[name])
        ]
        keys = {key for text in texts for key in strings(text)}
        for key in sorted(keys & terraform.platform_secret_keys - PUBLIC_PLATFORM_SECRETS):
            yield Finding(
                "terraform", f"{module.name} module.{call}", f"admits tenant roles to {key}"
            )


def _pod_identity_findings(module: TerraformModule) -> Iterator[Finding]:
    for address, block in module.resources.items():
        if block.kind != "resource" or block.labels[0] != "aws_eks_pod_identity_association":
            continue
        namespace = block.attributes.get("namespace", "")
        role = re.search(
            r"\baws_iam_role\.([A-Za-z0-9_-]+)(\[each\.key\])?",
            block.attributes.get("role_arn", ""),
        )
        held = module.resources.get(f"aws_iam_role.{role[1]}") if role else None
        tags = module.expand(held.attributes.get("tags", "")) if held else ""
        if namespace == "each.value.namespace" and role and role[2] and "each.value.tags" in tags:
            continue
        if not namespace.startswith('"'):
            yield Finding(
                "terraform", f"{module.name} {address}", "binds a namespace the check cannot read"
            )
        elif namespace.startswith('"tenant-'):
            yield Finding("terraform", f"{module.name} {address}", _tenant_binding(namespace))
    for call, block in module.calls.items():
        workloads = module.expand(block.attributes.get("workloads", ""))
        for items in _objects(workloads):
            namespace = items.get("namespace", "")
            if namespace.startswith('"tenant-'):
                yield Finding(
                    "terraform", f"{module.name} module.{call}", _tenant_binding(namespace)
                )


def _tenant_binding(namespace: str) -> str:
    return f"binds tenant namespace {namespace.strip('"')}, which only the management plane binds"


def _objects(text: str) -> Iterator[dict[str, str]]:
    i = 0
    while i < len(text):
        after = _skip(text, i)
        if after is not None:
            i = after
            continue
        if text[i] == "{":
            items = object_items(text[i + 1 : _matching(text, i)])
            if items:
                yield items
        i += 1


# Migrations

MIGRATIONS = Path("database") / "migrations" / "versions"
# The tables whose rows a tenant role reads and writes, each under a policy that admits only the
# rows of the tenant tenant_db_roles maps the role to.
TENANT_OWNED_TABLES = (
    "executions",
    "task_snapshots",
    "evidence_artifacts",
    "work_claims",
    "sequence_gate",
    "orphan_artifacts",
    "side_effects",
    "suspended_flows",
    "usage_metrics",
    "run_file_impact",
    "slack_approver_groups",
    "model_path_health",
    "tenant_pauses",
    "parked_run_caps",
    "tenant_bundle_activations",
)
# Platform-owned tables a tenant role reads only its own rows of, and its own role's mapping.
TENANT_READABLE_TABLES = (
    "limit_grants",
    "tenant_disables",
    "platform_audit_events",
    "admin_posts",
    "tenant_db_roles",
)
# The grants a tenant role may hold, as (privilege, object) pairs. A tenant appends its own audit
# events and never rewrites them, and inserts only requested limit grants, which a policy checks.
# The policies call current_tenant(), and the startup schema check reads alembic_version.
TENANT_DATABASE_GRANTS: frozenset[tuple[str, str]] = frozenset(
    {
        *(
            (privilege, table)
            for table in TENANT_OWNED_TABLES
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
        ),
        *(("SELECT", table) for table in TENANT_READABLE_TABLES),
        ("SELECT", "audit_events"),
        ("INSERT", "audit_events"),
        ("INSERT", "limit_grants"),
        ("SELECT", "alembic_version"),
        ("USAGE", "SCHEMA agent_platform"),
        ("EXECUTE", "FUNCTION agent_platform.current_tenant()"),
    }
)
_GRANT = re.compile(
    r"\bGRANT\s+(?P<what>.+?)\s+TO\s+(?P<to>[\w\s,\"]+?)\s*(?:\bWITH\b|;|$)",
    re.IGNORECASE | re.DOTALL,
)


def _evaluate(node: ast.AST, names: Mapping[str, object]) -> object:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Tuple | ast.List):
        items: list[object] = []
        for element in node.elts:
            value = _evaluate(element.value if isinstance(element, ast.Starred) else element, names)
            if isinstance(element, ast.Starred) and isinstance(value, tuple):
                items.extend(value)
            else:
                items.append(value)
        return None if any(item is None for item in items) else tuple(items)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            value = _evaluate(part.value if isinstance(part, ast.FormattedValue) else part, names)
            parts.append(", ".join(map(str, value)) if isinstance(value, tuple) else str(value))
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _evaluate(node.left, names), _evaluate(node.right, names)
        return left + right if isinstance(left, str) and isinstance(right, str) else None
    if isinstance(node, ast.Call) and len(node.args) == 1:
        argument = _evaluate(node.args[0], names)
        separator = (
            node.func.value.value
            if isinstance(node.func, ast.Attribute)
            and node.func.attr == "join"
            and isinstance(node.func.value, ast.Constant)
            and isinstance(node.func.value.value, str)
            else ", "
        )
        return separator.join(map(str, argument)) if isinstance(argument, tuple) else argument
    return None


def _sql(tree: ast.AST) -> Iterator[str]:
    names: dict[str, object] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    value = _evaluate(node.value, names)
                    if value is not None:
                        names[target.id] = value
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
        ):
            value = _evaluate(node.args[0], names)
            if isinstance(value, str):
                yield value


def migration_findings(root: Path = REPOSITORY) -> list[Finding]:
    found: set[Finding] = set()
    for path in sorted((root / MIGRATIONS).glob("*.py")):
        for statement in _sql(ast.parse(path.read_text(encoding="utf-8"))):
            for grant in _GRANT.finditer(statement):
                found.update(_grant_findings(path.stem, grant["what"], grant["to"]))
    return sorted(found)


def _grant_findings(migration: str, what: str, grantees: str) -> Iterator[Finding]:
    names = (grantee.strip().strip('"') for grantee in grantees.split(","))
    tenants = [name for name in names if name.startswith("tenant")]
    parts = re.split(r"\s+ON\s+", " ".join(what.split()), maxsplit=1, flags=re.IGNORECASE)
    privileges, objects = parts[0], parts[1] if len(parts) == 2 else ""
    for tenant in tenants:
        if not objects:
            yield Finding("migration", migration, f"grants role {privileges} to {tenant}")
            continue
        qualifier = re.match(
            r"(?i)(TABLE|SCHEMA|FUNCTION|SEQUENCE|ALL TABLES IN SCHEMA)\s+", objects
        )
        kind = f"{qualifier[1].upper()} " if qualifier else ""
        targets = objects[qualifier.end() :] if qualifier else objects
        for name in split_top(targets):
            denied = [
                privilege
                for privilege in (p.strip().upper() for p in privileges.split(","))
                if (privilege, f"{kind}{name}") not in TENANT_DATABASE_GRANTS
            ]
            if denied:
                yield Finding(
                    "migration",
                    migration,
                    f"grants {', '.join(denied)} on {kind}{name} to {tenant}",
                )


# Check


# Management plane

MANAGEMENT_PLANE_POLICIES = Path("services") / "tenant_admin" / "policies" / "identity"
# A template names a tenant-owned value only through a placeholder that starts with tenant, which
# the management plane fills with the tenant's own name or resource.
_TEMPLATE_TENANT = re.compile(r"\$\{tenant[a-z_]*\}|\$\{aws:PrincipalTag/tenant\}")


def _listed(value: object) -> list[str]:
    if value is None:
        return []
    return [str(item) for item in value] if isinstance(value, list) else [str(value)]


def management_plane_findings(root: Path = REPOSITORY) -> list[Finding]:
    """Check each statement of the management plane's tenant role templates against the tenant
    actions."""
    found: list[Finding] = []
    for path in sorted((root / MANAGEMENT_PLANE_POLICIES).glob("*.json")):
        subject = path.relative_to(root).as_posix()
        try:
            statements = _listed_statements(json.loads(path.read_text(encoding="utf-8")))
        except ValueError, KeyError, TypeError:
            found.append(
                Finding("management-plane", subject, "holds a policy the check cannot read")
            )
            continue
        for index, statement in enumerate(statements, 1):
            if statement.get("Effect") == "Deny":
                continue
            sid = statement.get("Sid") or f"statement {index}"
            if "NotAction" in statement:
                found.append(Finding("management-plane", subject, f"{sid} grants NotAction"))
            actions = sorted(set(_listed(statement.get("Action"))))
            unlisted = [action for action in actions if action not in TENANT_ACTIONS]
            if unlisted:
                found.append(
                    Finding("management-plane", subject, f"{sid} grants {', '.join(unlisted)}")
                )
            own = [action for action in actions if TENANT_ACTIONS.get(action) == OWN]
            if not own:
                continue
            condition = json.dumps(statement.get("Condition") or {})
            resources = _listed(statement.get("Resource")) if "Resource" in statement else ["*"]
            if not all(_TEMPLATE_TENANT.search(f"{leaf} {condition}") for leaf in resources):
                found.append(
                    Finding(
                        "management-plane",
                        subject,
                        f"{sid} grants {', '.join(own)} beyond the tenant's own",
                    )
                )
    return sorted(found)


def _listed_statements(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    statements = document["Statement"]
    if isinstance(statements, Mapping):
        return [statements]
    if not isinstance(statements, list) or not all(isinstance(s, Mapping) for s in statements):
        raise TypeError("Statement is neither an object nor a list of objects")
    return statements


SAMPLE_TENANTS = (FIXTURE_TENANT, "beta")


def role_spec_findings(specs: Mapping[str, RoleSpec] | None = None) -> list[Finding]:
    if specs is None:
        from services.tenant_admin.aws import ROLE_SPECS

        specs = ROLE_SPECS
    owned = {tenant: tenant_namespaces([tenant]) for tenant in SAMPLE_TENANTS}
    found: list[Finding] = []
    for resource, spec in specs.items():
        if not (spec.namespace or spec.service_account):
            continue
        for tenant in SAMPLE_TENANTS:
            namespace = spec.namespace.format(tenant=tenant)
            if namespace not in owned[tenant]:
                found.append(
                    Finding(
                        "role-spec",
                        f"ROLE_SPECS[{resource}]",
                        f"binds {namespace}/{spec.service_account} for tenant {tenant}, outside "
                        "that tenant's namespaces",
                    )
                )
    return sorted(found)


def findings(root: Path = REPOSITORY) -> list[Finding]:
    found = [
        *render_findings("aws-render", aws_render(root), [FIXTURE_TENANT]),
        *render_findings("local-render", local_render(root), [FIXTURE_TENANT]),
        *terraform_findings(root),
        *migration_findings(root),
        *management_plane_findings(root),
        *role_spec_findings(),
    ]
    return sorted(set(found))


def check(found: Iterable[Finding]) -> int:
    """Print the outcome of the check and return its exit status."""
    lines = sorted({str(finding) for finding in found})
    if not lines:
        print("No credential or grant outside the tenant credentials reaches a tenant.")
        return 0
    print(
        "These credentials or grants reach a tenant namespace or tenant role, and no tenant "
        "credential allows them. Remove them, or classify them in "
        "scripts/tenant_isolation_check.py when the design allows them."
    )
    print("\n".join(f"  {line}" for line in lines))
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.parse_args(argv)
    return check(findings())


if __name__ == "__main__":
    sys.exit(main())
