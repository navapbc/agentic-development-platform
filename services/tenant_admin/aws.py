"""The tenant resources the management plane creates in AWS.

Every IAM role it creates carries the tenant permissions boundary and the tenant, tenant-role,
and tenant-config-reader tags, which the boundary forbids the role to change, and the
management plane's own role may create a role only with that boundary. The policies a tenant
role holds are the templates under policies/identity, each scoped to the tenant's own resources,
plus the shared policies the platform's Terraform attaches by class. The resource policies are
the templates under policies/resource. scripts.tenant_isolation_check checks the identity
templates against the tenant credentials the design allows. A role whose spec names no template,
the image verifier's, holds only the shared policies of its class.

Each backend finds the resource it would create before creating it, so a step that failed after
the create and before its registry write creates nothing new when it runs again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import string
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError
from scripts.tenant_registry import DEFAULT_SECRETS, WEBHOOK_SECRETS, Platform, error_code

from services.tenant_admin import model

POLICIES = Path(__file__).with_name("policies")
IDENTITY_POLICIES = POLICIES / "identity"
RESOURCE_POLICIES = POLICIES / "resource"
_PLACEHOLDER = re.compile(r"\$\{([a-z_]+)\}")
_MISSING = frozenset({"NoSuchEntity", "NotFoundException", "ResourceNotFoundException", "404"})
_ROLE_POLICY = "tenant"
SIGNING_PLATFORM = "Notation-OCI-SHA384-ECDSA"
# Signer caps a profile name at 64 letters, digits, and underscores, and never frees a name.
_SIGNING_NAME_LIMIT = 64
WORKLOAD_UID = 10001
GENERATED_TOKENS = ("repo_intelligence_token", "mcp_gateway_token")
ACTION_KEY = "escalation_action_key"
ACTION_KEY_FINGERPRINT = "escalation_action_key_sha256"
REVIEW_SIGNING_KEY = "review_signing_key"
REVIEW_PUBLIC_KEY = "review_public_key"
PLATFORM_READERS_SID = "DenyPlatformPrincipalsOutsideTheReaders"
SNS_MANAGED_KEY = "alias/aws/sns"


def render_policy(path: Path, values: Mapping[str, str]) -> str:
    """Fill each ${name} of a policy template, refusing a name the values lack.

    IAM's own variables, such as ${aws:PrincipalTag/tenant}, hold a colon and stay as written.
    """

    def fill(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise KeyError(f"{path.name} names ${{{name}}}, which no value fills")
        return values[name]

    document = _PLACEHOLDER.sub(fill, path.read_text(encoding="utf-8"))
    return json.dumps(json.loads(document), separators=(",", ":"))


@dataclass(frozen=True)
class RoleSpec:
    role_class: str
    suffix: str
    policy: str
    trust: str
    namespace: str = ""
    service_account: str = ""


ROLE_SPECS = {
    model.WORKER_ROLE: RoleSpec(
        "worker", "", "worker", "pod-identity-trust", "tenant-{tenant}", "activity-worker"
    ),
    model.REVIEW_ROLE: RoleSpec(
        "review",
        "-review",
        "review",
        "pod-identity-trust",
        "tenant-{tenant}-review",
        "review-worker",
    ),
    model.GATEWAY_ROLE: RoleSpec(
        "gateway", "-gateway", "gateway", "pod-identity-trust", "tenant-{tenant}", "mcp-gateway"
    ),
    model.IMAGE_CREATION_ROLE: RoleSpec(
        "image-creation", "-image-creation", "image-creation", "image-creation-trust"
    ),
    model.VERIFIER_ROLE: RoleSpec(
        "verifier",
        "-verifier",
        "",
        "pod-identity-trust",
        "tenant-{tenant}-sandbox",
        "image-verifier",
    ),
}
POD_IDENTITY_ROLES = (model.WORKER_ROLE, model.REVIEW_ROLE, model.GATEWAY_ROLE)
TICKET_STORE_CLASS = "ticket-store"


@dataclass(frozen=True)
class AwsFacts:
    """The deployment facts the AWS backends create a tenant's resources against, from the
    TENANT_ADMIN_AWS setting Terraform writes."""

    name_prefix: str
    cluster_name: str
    cluster_arn: str
    account_id: str
    partition: str
    region: str
    boundary_policy_arn: str
    config_bucket_arn: str
    role_policy_arns: Mapping[str, list[str]] = field(default_factory=dict)
    file_system_id: str = ""
    ticket_bucket_arn: str = ""
    ticket_kms_key_arn: str = ""
    platform_secrets: list[str] = field(default_factory=lambda: ["temporal_ca"])
    secret_recovery_window_days: int = 30
    untagged_image_expiry_days: int = 14
    namespace_retention_hours: int = 720
    deployer: Mapping[str, Any] = field(default_factory=dict)
    mcp_gateway_domain: str = ""
    github_oidc_provider_arn: str = ""
    secret_store_keys: list[str] = field(default_factory=list)
    management_role_arn: str = ""
    secret_readers: Mapping[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, values: Mapping[str, Any]) -> AwsFacts:
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(values) - known)
        if unknown:
            raise ValueError(f"TENANT_ADMIN_AWS names unknown facts: {', '.join(unknown)}")
        return cls(**dict(values))

    @property
    def namespace_retention(self) -> timedelta:
        return timedelta(hours=self.namespace_retention_hours)

    def platform(self) -> Platform:
        return Platform(
            name_prefix=self.name_prefix,
            cluster_name=self.cluster_name,
            mcp_gateway_domain=self.mcp_gateway_domain,
            secret_store_keys=frozenset(self.secret_store_keys),
            github_oidc_provider_arn=self.github_oidc_provider_arn,
        )

    def values(self, tenant: str, **extra: str) -> dict[str, str]:
        return {
            "partition": self.partition,
            "region": self.region,
            "account_id": self.account_id,
            "name_prefix": self.name_prefix,
            "cluster_name": self.cluster_name,
            "cluster_arn": self.cluster_arn,
            "config_bucket_arn": self.config_bucket_arn,
            "tenant": tenant,
            **extra,
        }

    def tags(self, tenant: str, role_class: str = "") -> list[dict[str, str]]:
        tags = {"tenant": tenant}
        if role_class:
            tags |= {"tenant-role": role_class, "tenant-config-reader": tenant}
        return [{"Key": key, "Value": value} for key, value in tags.items()]

    def role_name(self, tenant: str, suffix: str) -> str:
        return f"{self.cluster_name}-tenant-{tenant}{suffix}"

    def image_prefix(self, tenant: str) -> str:
        return f"{self.name_prefix}/tenants/{tenant}"

    def secret_name(self, tenant: str, key: str) -> str:
        return f"{self.name_prefix}/tenants/{tenant}/{key.replace('_', '-')}"

    @property
    def ticket_bucket(self) -> str:
        return self.ticket_bucket_arn.rsplit(":", 1)[-1]

    def ticket_values(self) -> dict[str, str]:
        """The platform ticket bucket and key a ticket store policy template names, refusing a
        deployment that names neither."""
        if not (self.ticket_bucket_arn and self.ticket_kms_key_arn):
            raise ValueError(
                "TENANT_ADMIN_AWS names no ticket_bucket_arn and ticket_kms_key_arn, the platform "
                "ticket bucket every tenant's rebar ticket store lives in"
            )
        return {
            "ticket_bucket_arn": self.ticket_bucket_arn,
            "ticket_kms_key_arn": self.ticket_kms_key_arn,
        }


def ticket_folder(tenant: str) -> str:
    return f"tenants/{tenant}/"


def ticket_prefix(tenant: str) -> str:
    """The key prefix of the tenant's rebar ticket store, the path of its s3:// remote URL."""
    return f"{ticket_folder(tenant)}tickets"


def _missing(exc: ClientError) -> bool:
    return error_code(exc) in _MISSING


def _key_arn(recorded: Mapping[str, Any]) -> str:
    return str((recorded.get(model.KMS_KEY) or {})["arn"])


def _role_arn(recorded: Mapping[str, Any], resource: str) -> str:
    return str((recorded.get(resource) or {})["arn"])


class _Aws:
    def __init__(self, facts: AwsFacts, clients: Callable[[str], Any]) -> None:
        self.facts = facts
        self._clients = clients

    def client(self, service: str) -> Any:
        return self._clients(service)

    def ensure_role(
        self,
        tenant: str,
        *,
        name: str,
        role_class: str,
        trust: str,
        policy: str,
        trust_values: Mapping[str, str],
        policy_values: Mapping[str, str],
        description: str,
    ) -> dict[str, str]:
        iam = self.client("iam")
        values = self.facts.values(tenant, **trust_values)
        try:
            role = iam.get_role(RoleName=name)["Role"]
        except ClientError as exc:
            if not _missing(exc):
                raise
            role = iam.create_role(
                RoleName=name,
                Description=description,
                AssumeRolePolicyDocument=render_policy(RESOURCE_POLICIES / f"{trust}.json", values),
                PermissionsBoundary=self.facts.boundary_policy_arn,
                Tags=self.facts.tags(tenant, role_class),
            )["Role"]
        if policy:
            iam.put_role_policy(
                RoleName=name,
                PolicyName=_ROLE_POLICY,
                PolicyDocument=render_policy(
                    IDENTITY_POLICIES / f"{policy}.json",
                    self.facts.values(tenant, **policy_values),
                ),
            )
        for arn in self.facts.role_policy_arns.get(role_class, []):
            iam.attach_role_policy(RoleName=name, PolicyArn=arn)
        return {"arn": role["Arn"], "name": name}

    def delete_role(self, name: str) -> None:
        iam = self.client("iam")
        try:
            for page in iam.get_paginator("list_attached_role_policies").paginate(RoleName=name):
                for attached in page.get("AttachedPolicies", []):
                    iam.detach_role_policy(RoleName=name, PolicyArn=attached["PolicyArn"])
            for page in iam.get_paginator("list_role_policies").paginate(RoleName=name):
                for policy in page.get("PolicyNames", []):
                    iam.delete_role_policy(RoleName=name, PolicyName=policy)
            iam.delete_role(RoleName=name)
        except ClientError as exc:
            if not _missing(exc):
                raise


class _Backend:
    def __init__(self, aws: _Aws) -> None:
        self.aws = aws
        self.facts = aws.facts

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        return await asyncio.to_thread(self._ensure, tenant, recorded)

    async def release(self, tenant: str, identifiers: Any) -> None:
        await asyncio.to_thread(self._release, tenant, identifiers)

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        raise NotImplementedError

    def _release(self, tenant: str, identifiers: Any) -> None:
        raise NotImplementedError


class TenantKey(_Backend):
    def _alias(self, tenant: str) -> str:
        return f"alias/{self.facts.name_prefix}-tenant-{tenant}"

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        kms = self.aws.client("kms")
        alias = self._alias(tenant)
        try:
            return {"arn": kms.describe_key(KeyId=alias)["KeyMetadata"]["Arn"], "alias": alias}
        except ClientError as exc:
            if not _missing(exc):
                raise
        if not self.facts.management_role_arn:
            raise ValueError(
                "TENANT_ADMIN_AWS names no management_role_arn. KMS creates a tenant key only when "
                "its policy lets the creating management role update that policy"
            )
        values = self.facts.values(tenant, management_role_arn=self.facts.management_role_arn)
        key = kms.create_key(
            Description=f"Encrypts the secrets, images, and config bundle of the {tenant} tenant.",
            Policy=render_policy(RESOURCE_POLICIES / "tenant-key.json", values),
            Tags=[{"TagKey": "tenant", "TagValue": tenant}],
        )["KeyMetadata"]
        kms.enable_key_rotation(KeyId=key["KeyId"])
        kms.create_alias(AliasName=alias, TargetKeyId=key["KeyId"])
        return {"arn": key["Arn"], "alias": alias}

    def _release(self, tenant: str, identifiers: Any) -> None:
        kms = self.aws.client("kms")
        try:
            kms.delete_alias(AliasName=identifiers["alias"])
            kms.schedule_key_deletion(KeyId=identifiers["arn"], PendingWindowInDays=30)
        except ClientError as exc:
            if not _missing(exc):
                raise


class TenantRole(_Backend):
    def __init__(self, aws: _Aws, spec: RoleSpec) -> None:
        super().__init__(aws)
        self.spec = spec

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        spec = self.spec
        return self.aws.ensure_role(
            tenant,
            name=self.facts.role_name(tenant, spec.suffix),
            role_class=spec.role_class,
            trust=spec.trust,
            policy=spec.policy,
            trust_values={
                "namespace": spec.namespace.format(tenant=tenant),
                "service_account": spec.service_account,
            },
            policy_values={"tenant_kms_key_arn": _key_arn(recorded)},
            description=f"The {spec.role_class} role of the {tenant} tenant.",
        )

    def _release(self, tenant: str, identifiers: Any) -> None:
        self.aws.delete_role(identifiers["name"])


def _review_signing_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return (
        Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
        .decode()
    )


def review_public_key(private_key: str, tenant: str) -> str:
    """Return the OpenSSH public key line of a review signing key, under the tenant's signer."""
    from cryptography.hazmat.primitives import serialization

    loaded = serialization.load_ssh_private_key(private_key.encode(), password=None)
    public = loaded.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return f"{public.decode()} review-signer@{tenant}"


def tenant_secret_policy(facts: AwsFacts, tenant: str, key: str) -> str:
    """Render the resource policy of one tenant secret.

    The tenant's own roles read it under their identity policies, every other tenant's roles are
    denied, and of the principals without a tenant tag only the platform readers facts name for
    this key are not denied.
    """
    document = json.loads(
        render_policy(RESOURCE_POLICIES / "tenant-secret.json", facts.values(tenant))
    )
    readers = sorted(set(facts.secret_readers.get(key, [])))
    if readers:
        for statement in document["Statement"]:
            if statement["Sid"] == PLATFORM_READERS_SID:
                statement["Condition"]["ArnNotEquals"] = {"aws:PrincipalArn": readers}
    return json.dumps(document, separators=(",", ":"))


def generated_values() -> dict[str, str]:
    """The values of the secrets the platform generates for every tenant."""
    action_key = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(48))
    return {
        **{name: secrets.token_urlsafe(32) for name in GENERATED_TOKENS},
        ACTION_KEY: action_key,
        ACTION_KEY_FINGERPRINT: hashlib.sha256(action_key.encode()).hexdigest(),
        REVIEW_SIGNING_KEY: _review_signing_key(),
    }


class TenantSecrets(_Backend):
    """The secrets the tenant fills, created empty, and the secrets the platform generates."""

    def _secret(self, tenant: str, key: str, key_arn: str, value: str | None) -> tuple[str, bool]:
        """Create the tenant secret unless it exists, set its resource policy, and return its ARN
        and whether this call created it."""
        manager = self.aws.client("secretsmanager")
        name = self.facts.secret_name(tenant, key)
        created = False
        try:
            arn = manager.describe_secret(SecretId=name)["ARN"]
        except ClientError as exc:
            if not _missing(exc):
                raise
            secret: dict[str, Any] = {
                "Name": name,
                "Description": f"{key} of the {tenant} tenant.",
                "KmsKeyId": key_arn,
                "Tags": self.facts.tags(tenant),
            }
            if value is not None:
                secret["SecretString"] = value
            arn = manager.create_secret(**secret)["ARN"]
            created = True
        self._put_policy(tenant, key, arn)
        return arn, created

    def _put_policy(self, tenant: str, key: str, arn: str) -> None:
        self.aws.client("secretsmanager").put_resource_policy(
            SecretId=arn,
            ResourcePolicy=tenant_secret_policy(self.facts, tenant, key),
            BlockPublicPolicy=True,
        )

    async def refresh_policy(self, tenant: str, identifiers: Any) -> None:
        """Put the current resource policy on every recorded secret of the resource."""

        def refresh() -> None:
            for key, arn in identifiers["arns"].items():
                self._put_policy(tenant, key, arn)

        await asyncio.to_thread(refresh)

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        manager = self.aws.client("secretsmanager")
        key_arn = _key_arn(recorded)
        generated = generated_values()
        arns: dict[str, str] = {}
        created: set[str] = set()
        for key in (*DEFAULT_SECRETS, *generated):
            arns[key], new = self._secret(tenant, key, key_arn, generated.get(key))
            if new:
                created.add(key)
        # A step that stopped between the two creates left an action key whose fingerprint
        # this run generated, so both take this run's pair.
        if len(created & {ACTION_KEY, ACTION_KEY_FINGERPRINT}) == 1:
            for key in (ACTION_KEY, ACTION_KEY_FINGERPRINT):
                manager.put_secret_value(SecretId=arns[key], SecretString=generated[key])
        # The record names no review key yet, so nothing trusts a key an earlier attempt wrote,
        # and the public key recorded below matches the key the secret holds.
        if REVIEW_SIGNING_KEY not in created:
            manager.put_secret_value(
                SecretId=arns[REVIEW_SIGNING_KEY], SecretString=generated[REVIEW_SIGNING_KEY]
            )
        return {
            "arns": arns,
            REVIEW_PUBLIC_KEY: review_public_key(generated[REVIEW_SIGNING_KEY], tenant),
        }

    def _release(self, tenant: str, identifiers: Any) -> None:
        manager = self.aws.client("secretsmanager")
        window = self.facts.secret_recovery_window_days
        deletion: dict[str, Any] = (
            {"RecoveryWindowInDays": window} if window else {"ForceDeleteWithoutRecovery": True}
        )
        for arn in identifiers["arns"].values():
            try:
                manager.delete_secret(SecretId=arn, **deletion)
            except ClientError as exc:
                if not _missing(exc):
                    raise


class WebhookSecrets(TenantSecrets):
    """The secrets the inbound webhook verifies the tenant's GitHub and Jira deliveries with,
    created empty for the tenant's people to fill through an upload."""

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        key_arn = _key_arn(recorded)
        return {
            "arns": {key: self._secret(tenant, key, key_arn, None)[0] for key in WEBHOOK_SECRETS}
        }


class ImageRepositories(_Backend):
    """The ECR creation template that the tenant's CI creates its repositories from."""

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        ecr = self.aws.client("ecr")
        prefix = self.facts.image_prefix(tenant)
        lifecycle = {
            "rules": [
                {
                    "rulePriority": 1,
                    "description": "Expire untagged images.",
                    "selection": {
                        "tagStatus": "untagged",
                        "countType": "sinceImagePushed",
                        "countUnit": "days",
                        "countNumber": self.facts.untagged_image_expiry_days,
                    },
                    "action": {"type": "expire"},
                }
            ]
        }
        try:
            ecr.create_repository_creation_template(
                prefix=prefix,
                description=f"Repositories the {tenant} tenant's CI creates on its first push.",
                appliedFor=["CREATE_ON_PUSH"],
                imageTagMutability="IMMUTABLE",
                customRoleArn=_role_arn(recorded, model.IMAGE_CREATION_ROLE),
                resourceTags=self.facts.tags(tenant),
                encryptionConfiguration={"encryptionType": "KMS", "kmsKey": _key_arn(recorded)},
                lifecyclePolicy=json.dumps(lifecycle),
            )
        except ClientError as exc:
            if error_code(exc) != "TemplateAlreadyExistsException":
                raise
        return {"prefix": prefix}

    def _release(self, tenant: str, identifiers: Any) -> None:
        try:
            self.aws.client("ecr").delete_repository_creation_template(prefix=identifiers["prefix"])
        except ClientError as exc:
            if error_code(exc) != "TemplateNotFoundException":
                raise


class SigningProfile(_Backend):
    """The tenant's own Signer profile, recorded as its ARN, which the image policy trusts for
    the tenant's image prefix only."""

    def _prefix(self, tenant: str) -> str:
        base = re.sub(r"[^0-9A-Za-z_]", "_", self.facts.name_prefix)
        return f"{base}_tenant_{tenant}_"[: _SIGNING_NAME_LIMIT - 9]

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        signer = self.aws.client("signer")
        prefix = self._prefix(tenant)
        for page in signer.get_paginator("list_signing_profiles").paginate(statuses=["Active"]):
            for profile in page.get("profiles", []):
                if (
                    profile["profileName"].startswith(prefix)
                    and (profile.get("tags") or {}).get("tenant") == tenant
                ):
                    return str(profile["arn"])
        created = signer.put_signing_profile(
            profileName=f"{prefix}{secrets.token_hex(4)}",
            platformId=SIGNING_PLATFORM,
            tags={"tenant": tenant},
        )
        return str(created["arn"])

    def _release(self, tenant: str, identifiers: Any) -> None:
        name = str(identifiers).rsplit("/", 1)[-1]
        try:
            self.aws.client("signer").cancel_signing_profile(profileName=name)
        except ClientError as exc:
            if not _missing(exc):
                raise


TICKET_ACCESSES = ("reader", "writer")


def ticket_role_name(facts: AwsFacts, tenant: str, access: str) -> str:
    return facts.role_name(tenant, f"-tickets-{access}")


class TicketStore(_Backend):
    """The tenant's reader and writer roles of its folder of the platform ticket bucket, which
    only the tenant's worker role assumes, recorded with the bucket and the store's prefix. The
    bucket and its key admit the roles by their names and tags. A removal deletes the roles and
    keeps the tenant's objects until a purge."""

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        values = {
            "tenant_worker_role_arn": _role_arn(recorded, model.WORKER_ROLE),
            **self.facts.ticket_values(),
        }
        roles = {
            access: self.aws.ensure_role(
                tenant,
                name=ticket_role_name(self.facts, tenant, access),
                role_class=TICKET_STORE_CLASS,
                trust="ticket-store-trust",
                policy=f"ticket-store-{access}",
                trust_values=values,
                policy_values=values,
                description=f"The ticket store {access} role of the {tenant} tenant.",
            )
            for access in TICKET_ACCESSES
        }
        return {
            "bucket": self.facts.ticket_bucket,
            "prefix": ticket_prefix(tenant),
            "reader_role_arn": roles["reader"]["arn"],
            "writer_role_arn": roles["writer"]["arn"],
        }

    def _release(self, tenant: str, identifiers: Any) -> None:
        for access in TICKET_ACCESSES:
            self.aws.delete_role(ticket_role_name(self.facts, tenant, access))


class TicketFolder(_Backend):
    """The tenant's folder tenants/<tenant>/ of the platform ticket bucket. Onboarding records it
    and creates no object. A purge deletes every object version and delete marker under it, and
    the ticket store roles when a removal left them."""

    _BATCH = 1000

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        self.facts.ticket_values()
        return {"bucket": self.facts.ticket_bucket, "prefix": ticket_folder(tenant)}

    def _release(self, tenant: str, identifiers: Any) -> None:
        s3 = self.aws.client("s3")
        bucket, prefix = identifiers["bucket"], identifiers["prefix"]
        if prefix != ticket_folder(tenant):
            raise ValueError(f"the ticket folder {prefix} is not the folder of tenant {tenant}")
        versions: list[dict[str, str]] = []
        for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
            for entry in (*page.get("Versions", []), *page.get("DeleteMarkers", [])):
                versions.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
        for start in range(0, len(versions), self._BATCH):
            answer = s3.delete_objects(
                Bucket=bucket,
                Delete={"Objects": versions[start : start + self._BATCH], "Quiet": True},
            )
            errors = answer.get("Errors") or []
            if errors:
                first = errors[0]
                raise RuntimeError(
                    f"deleting {len(errors)} object versions under s3://{bucket}/{prefix} "
                    f"failed, the first {first.get('Key')} with {first.get('Code')}"
                )
        for access in TICKET_ACCESSES:
            self.aws.delete_role(ticket_role_name(self.facts, tenant, access))


class Workspace(_Backend):
    """The tenant's EFS access point, rooted at /tenants/<tenant> as uid 10001."""

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        point = self.aws.client("efs").create_access_point(
            ClientToken=f"{self.facts.name_prefix}-tenant-{tenant}"[:64],
            FileSystemId=self.facts.file_system_id,
            PosixUser={"Uid": WORKLOAD_UID, "Gid": WORKLOAD_UID},
            RootDirectory={
                "Path": f"/tenants/{tenant}",
                "CreationInfo": {
                    "OwnerUid": WORKLOAD_UID,
                    "OwnerGid": WORKLOAD_UID,
                    "Permissions": "0750",
                },
            },
            Tags=[
                {"Key": "Name", "Value": f"{self.facts.name_prefix}-workspace-tenant-{tenant}"},
                *self.facts.tags(tenant),
            ],
        )
        return {
            "access_point_id": point["AccessPointId"],
            "volume_handle": f"{self.facts.file_system_id}::{point['AccessPointId']}",
        }

    def _release(self, tenant: str, identifiers: Any) -> None:
        try:
            self.aws.client("efs").delete_access_point(AccessPointId=identifiers["access_point_id"])
        except ClientError as exc:
            if error_code(exc) != "AccessPointNotFound":
                raise


class PodIdentity(_Backend):
    """The Pod Identity associations of the service accounts of the tenant roles it names, by
    default the worker, review worker, and MCP gateway."""

    def __init__(self, aws: _Aws, roles: tuple[str, ...] = POD_IDENTITY_ROLES) -> None:
        super().__init__(aws)
        self.roles = roles

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        eks = self.aws.client("eks")
        associations = []
        for resource in self.roles:
            spec = ROLE_SPECS[resource]
            namespace = spec.namespace.format(tenant=tenant)
            found = eks.list_pod_identity_associations(
                clusterName=self.facts.cluster_name,
                namespace=namespace,
                serviceAccount=spec.service_account,
            ).get("associations", [])
            if found:
                associations.append(found[0]["associationId"])
                continue
            created = eks.create_pod_identity_association(
                clusterName=self.facts.cluster_name,
                namespace=namespace,
                serviceAccount=spec.service_account,
                roleArn=_role_arn(recorded, resource),
                tags={"tenant": tenant},
            )
            associations.append(created["association"]["associationId"])
        return {"associations": associations}

    def _release(self, tenant: str, identifiers: Any) -> None:
        eks = self.aws.client("eks")
        for association in identifiers["associations"]:
            try:
                eks.delete_pod_identity_association(
                    clusterName=self.facts.cluster_name, associationId=association
                )
            except ClientError as exc:
                if not _missing(exc):
                    raise


def alert_addresses(settings: Mapping[str, str]) -> list[str]:
    """Return the distinct addresses of the tenant's ALERT_EMAIL_TO, a comma-separated list."""
    raw = settings.get("ALERT_EMAIL_TO") or ""
    return sorted({address.strip() for address in raw.split(",") if address.strip()})


class AlertTopic(_Backend):
    """The SNS topic the tenant's email alerts publish to, subscribed to its ALERT_EMAIL_TO."""

    def _name(self, tenant: str) -> str:
        return f"{self.facts.name_prefix}-tenant-{tenant}-alerts"

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        sns = self.aws.client("sns")
        arn = sns.create_topic(
            Name=self._name(tenant),
            Attributes={"KmsMasterKeyId": SNS_MANAGED_KEY},
            Tags=self.facts.tags(tenant),
        )["TopicArn"]
        sns.set_topic_attributes(
            TopicArn=arn,
            AttributeName="Policy",
            AttributeValue=render_policy(
                RESOURCE_POLICIES / "tenant-alert-topic.json", self.facts.values(tenant)
            ),
        )
        return {"arn": arn}

    def _release(self, tenant: str, identifiers: Any) -> None:
        try:
            self.aws.client("sns").delete_topic(TopicArn=identifiers["arn"])
        except ClientError as exc:
            if not _missing(exc):
                raise

    async def sync_subscriptions(
        self, tenant: str, identifiers: Any, addresses: list[str]
    ) -> dict[str, list[str]]:
        return await asyncio.to_thread(self._sync, identifiers["arn"], addresses)

    def _sync(self, arn: str, addresses: list[str]) -> dict[str, list[str]]:
        """Subscribe each address the topic lacks and unsubscribe each confirmed address the
        tenant no longer names. A pending subscription expires on its own after three days, and
        SNS refuses to unsubscribe it."""
        sns = self.aws.client("sns")
        current: dict[str, str] = {}
        for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=arn):
            for entry in page.get("Subscriptions") or []:
                if entry.get("Protocol") == "email":
                    current[entry["Endpoint"]] = entry["SubscriptionArn"]
        subscribed = [address for address in addresses if address not in current]
        for address in subscribed:
            sns.subscribe(TopicArn=arn, Protocol="email", Endpoint=address)
        unsubscribed = [
            address
            for address, subscription in sorted(current.items())
            if address not in addresses and subscription.startswith("arn:")
        ]
        for address in unsubscribed:
            sns.unsubscribe(SubscriptionArn=current[address])
        return {"subscribed": subscribed, "unsubscribed": unsubscribed}


class DeployEntry(_Backend):
    """The tenant's entry of the eks-deployer inputs, which the deployer reads from the record."""

    def _ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        arns = dict(recorded[model.SECRETS]["arns"])
        ticket_store = recorded[model.TICKET_STORE]
        return {
            "workspace_volume_handle": recorded[model.WORKSPACE]["volume_handle"],
            "rebar_roles": {
                "reader": ticket_store["reader_role_arn"],
                "writer": ticket_store["writer_role_arn"],
            },
            "secrets": {key: arn for key, arn in arns.items() if key != ACTION_KEY_FINGERPRINT},
            "platform_secrets": list(self.facts.platform_secrets),
            "review_platform_secrets": list(self.facts.platform_secrets),
            "image_prefixes": [self.facts.image_prefix(tenant)],
            "action_key_fingerprint": arns[ACTION_KEY_FINGERPRINT],
        }

    def _release(self, tenant: str, identifiers: Any) -> None:
        return None


class AwsBackends:
    def __init__(self, facts: AwsFacts, clients: Callable[[str], Any]) -> None:
        self._aws = _Aws(facts, clients)

    def backends(self) -> dict[str, Any]:
        aws = self._aws
        return {
            model.KMS_KEY: TenantKey(aws),
            **{resource: TenantRole(aws, spec) for resource, spec in ROLE_SPECS.items()},
            model.SECRETS: TenantSecrets(aws),
            model.IMAGE_REPOSITORIES: ImageRepositories(aws),
            model.SIGNING_PROFILE: SigningProfile(aws),
            model.TICKET_STORE: TicketStore(aws),
            model.TICKET_FOLDER: TicketFolder(aws),
            model.WORKSPACE: Workspace(aws),
            model.POD_IDENTITY: PodIdentity(aws),
            model.VERIFIER_POD_IDENTITY: PodIdentity(aws, (model.VERIFIER_ROLE,)),
            model.WEBHOOK_SECRETS: WebhookSecrets(aws),
            model.ALERT_TOPIC: AlertTopic(aws),
            model.DEPLOY: DeployEntry(aws),
        }


def boto3_clients(region: str) -> Callable[[str], Any]:
    """Return one boto3 client per service, made on first use with the task role's credentials.

    botocore resolves a FIPS endpoint when AWS_USE_FIPS_ENDPOINT is set in the environment.
    """
    import threading

    import boto3

    lock = threading.Lock()
    made: dict[str, Any] = {}

    def client(service: str) -> Any:
        with lock:
            if service not in made:
                made[service] = boto3.client(service, region_name=region)
            return made[service]

    return client
