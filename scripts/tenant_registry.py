"""The tenant registry, one versioned record per tenant in the tenant config bucket.

A record lives at platform/tenants/<tenant>.json and carries the tenant's desired and observed
lifecycle state, a generation, an administrator lease, its inputs, and the identifiers of the
resources the provisioner created. A create writes with IfNoneMatch and an update with IfMatch on
the ETag the writer read, and only the administrator holding the record's lease may update it.

A value only one tenant may hold, its config repository, MCP gateway host, or ticket store
bucket, is claimed by the marker platform/tenant-claims/<kind>/<sha256 of the value>, whose body
names the owning tenant. A marker is never deleted, so a value a tenant once held stays reserved
to it. A record whose desired state is removed or purged is a tombstone. It stays in place,
keeps its markers, and keeps its name from ever being reused.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, TypedDict

from scripts.tenant_settings import PlatformSettingError, refuse_platform_settings

if TYPE_CHECKING:
    from scripts.config import Settings

RECORD_PREFIX = "platform/tenants/"
CLAIM_PREFIX = "platform/tenant-claims/"
SCHEMA_VERSION = 1
LEASE_SECONDS = 3600

TENANT_NAME = re.compile(r"^[a-z][a-z0-9]{1,15}$")
SETTING_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
SECRET_SETTING_WORDS = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PAT")
SECRET_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
GITHUB_REPOSITORY = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
HOST_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
ROLE_NAME = re.compile(
    r"^arn:[^:]+:(?:iam::[0-9]{12}:role/(?:.*/)?|sts::[0-9]{12}:assumed-role/)([^/]+)"
)

DEFAULT_SECRETS = (
    "github_token",
    "jira_api_token",
    "jira_pat",
    "authorship_signing_key",
    "slack_webhook_url",
    "slack_bot_token",
    "slack_app_token",
)
# The secrets the inbound webhook verifies the tenant's GitHub and Jira deliveries with, which
# onboarding creates empty and the tenant's people fill through an upload.
WEBHOOK_SECRETS = ("github_webhook_secret", "jira_webhook_secret")
GENERATED_SECRETS = frozenset(
    {"repo_intelligence_token", "mcp_gateway_token", "escalation_action_key", "review_signing_key"}
)
DERIVED_SETTINGS = frozenset(
    {
        "TENANT",
        "TENANTS",
        "TENANT_CONFIG_BUCKET",
        "OPENHANDS_SANDBOX_NAMESPACE",
        "GATE_ENGINE_NAMESPACE",
        "REPOSITORY_ROOT",
        "EXECUTION_WORKSPACE_ROOT",
        "GATE_ENGINE_ROOT",
        "TENANT_MODEL_BUDGET_USD",
        "TENANT_MODEL_RPM_LIMIT",
        "TENANT_MODEL_TPM_LIMIT",
        "RUN_MODEL_BUDGET_USD",
        "ALERT_EMAIL_TOPIC_ARN",
    }
)
PLATFORM_ONLY_FIELDS = frozenset({"model_limits", "sandbox_quota"})
RUNNER_ENVIRONMENTS = ("github-hosted", "self-hosted")
S3_MISSING_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
S3_CONFLICT_CODES = frozenset({"412", "409", "PreconditionFailed", "ConditionalRequestConflict"})
FIPS_ENV_VAR = "AWS_USE_FIPS_ENDPOINT"


class State(StrEnum):
    PROVISIONING = "provisioning"
    ACTIVE = "active"
    DISABLED = "disabled"
    REMOVING = "removing"
    REMOVED = "removed"
    PURGED = "purged"


DESIRED_STATES = frozenset({State.ACTIVE, State.DISABLED, State.REMOVED, State.PURGED})
TOMBSTONE_STATES = frozenset({State.REMOVED, State.PURGED})


class ClaimKind(StrEnum):
    CONFIG_REPOSITORY = "config-repository"
    MCP_GATEWAY_HOST = "mcp-gateway-host"
    TICKET_STORE_BUCKET = "ticket-store-bucket"


class RegistryError(Exception):
    """A registry read or write the registry refuses."""


class InvalidRecordError(RegistryError, ValueError):
    """A tenant record breaks one or more of the rules a tenant entry follows."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = list(dict.fromkeys(problems))
        reasons = "\n".join(f"- {problem}" for problem in self.problems)
        super().__init__(f"the tenant record is refused for these reasons:\n{reasons}")


class RecordExistsError(RegistryError):
    """A create found a record, a tombstone among them, under the tenant's name."""


class RecordMissingError(RegistryError):
    """The registry holds no record for the tenant."""


class StaleRecordError(RegistryError):
    """The record changed after the writer read it."""


class LeaseError(RegistryError):
    """The writer does not hold the record's lease."""


class LeaseHeldError(LeaseError):
    """Another administrator holds the record's lease and it has not expired."""


class TombstoneError(RegistryError):
    """A write would move a removed tenant out of the removed or purged state."""


class ClaimHeldError(RegistryError):
    """Another tenant holds or once held a value only one tenant may hold."""


class PurgeRefusedError(RegistryError):
    """A purge was asked for a tenant whose removal has not completed."""


class RepositoryIds(TypedDict):
    owner_id: int
    repository_id: int


class CustomizedSubject(TypedDict):
    job_workflow_refs: list[str]
    pull_request_job_workflow_ref: str
    runner_environment: str


class ConfigRepository(TypedDict):
    github_repository: str
    allowed_refs: list[str]
    github_repository_ids: RepositoryIds | None
    oidc_provider_arn: str
    environments: list[str]
    customized_subject: CustomizedSubject | None


class WriterOidcTrust(TypedDict):
    provider_arn: str
    subjects: list[str]
    job_workflow_refs: list[str]
    audience: str


class TicketStore(TypedDict):
    bucket_name: str
    operators: list[str]
    admins: list[str]
    writer_github_oidc_trust: WriterOidcTrust | None


_REQUIRED = object()


@dataclass(frozen=True)
class _Field:
    kind: str | Mapping[str, _Field]
    default: Any = _REQUIRED


_REPOSITORY_IDS = {"owner_id": _Field("int"), "repository_id": _Field("int")}
_CUSTOMIZED_SUBJECT = {
    "job_workflow_refs": _Field("strs"),
    "pull_request_job_workflow_ref": _Field("str", ""),
    "runner_environment": _Field("str", "github-hosted"),
}
_CONFIG_REPOSITORY = {
    "github_repository": _Field("str"),
    "allowed_refs": _Field("strs", ["refs/heads/main"]),
    "github_repository_ids": _Field(_REPOSITORY_IDS, None),
    "oidc_provider_arn": _Field("str", ""),
    "environments": _Field("strs", []),
    "customized_subject": _Field(_CUSTOMIZED_SUBJECT, None),
}
_WRITER_OIDC_TRUST = {
    "provider_arn": _Field("str"),
    "subjects": _Field("strs"),
    "job_workflow_refs": _Field("strs", []),
    "audience": _Field("str", "sts.amazonaws.com"),
}
_TICKET_STORE = {
    "bucket_name": _Field("str", ""),
    "operators": _Field("strs", []),
    "admins": _Field("strs", []),
    "writer_github_oidc_trust": _Field(_WRITER_OIDC_TRUST, None),
}
_LEASE = {"holder": _Field("str"), "expires_at": _Field("str")}
_RECORD = {
    "schema_version": _Field("int", SCHEMA_VERSION),
    "name": _Field("str"),
    "description": _Field("str"),
    "desired_state": _Field("str", State.ACTIVE.value),
    "observed_state": _Field("str", State.PROVISIONING.value),
    "generation": _Field("int", 0),
    "lease": _Field(_LEASE, None),
    "secrets": _Field("strs", list(DEFAULT_SECRETS)),
    "shared_secrets": _Field("strs", []),
    "config_repository": _Field(_CONFIG_REPOSITORY, None),
    "ticket_store": _Field(_TICKET_STORE, {}),
    "mcp_gateway_token_readers": _Field("strs", []),
    "mcp_gateway_host": _Field("str", ""),
    "settings": _Field("str_map", {}),
    "escalation_action_key_version": _Field("int", 1),
    "resources": _Field("json_object", {}),
}


def _unknown_field(path: str, key: str) -> str:
    if not path and key in PLATFORM_ONLY_FIELDS:
        return (
            f"{key} is a platform-only limit. Spend, rate, and capacity limits come from the "
            f"platform configuration, so a tenant record may not set {key}"
        )
    return f"{path}{key} is not a field of a tenant record"


def _parse_value(value: Any, spec: _Field, path: str, problems: list[str]) -> Any:
    kind = spec.kind
    if isinstance(kind, Mapping):
        return _parse_object(value, kind, f"{path}.", problems)
    valid = {
        "str": isinstance(value, str),
        "int": isinstance(value, int) and not isinstance(value, bool),
        "strs": isinstance(value, list) and all(isinstance(item, str) for item in value),
        "str_map": isinstance(value, Mapping)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()),
        "json_object": isinstance(value, Mapping) and all(isinstance(k, str) for k in value),
    }[kind]
    if not valid:
        problems.append(f"{path} has the wrong type, and it must be of kind {kind}")
        return None
    return copy.deepcopy(dict(value) if isinstance(value, Mapping) else value)


def _parse_object(
    value: Any, spec: Mapping[str, _Field], prefix: str, problems: list[str]
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        problems.append(f"{prefix.rstrip('.') or 'the record'} must be an object")
        return None
    problems.extend(_unknown_field(prefix, key) for key in sorted(set(value) - set(spec)))
    parsed: dict[str, Any] = {}
    for key, child in spec.items():
        raw = value.get(key)
        if raw is None:
            if child.default is _REQUIRED:
                problems.append(f"{prefix}{key} is required")
                continue
            raw = child.default
            if raw is None:
                parsed[key] = None
                continue
        parsed[key] = _parse_value(raw, child, f"{prefix}{key}", problems)
    return parsed


@dataclass(frozen=True)
class Lease:
    holder: str
    expires_at: datetime

    def blocks(self, holder: str, now: datetime) -> bool:
        return self.holder != holder and self.expires_at > now


@dataclass(frozen=True)
class TenantRecord:
    """One tenant's registry record. Construct it with from_dict so defaults apply."""

    name: str
    description: str
    desired_state: State = State.ACTIVE
    observed_state: State = State.PROVISIONING
    generation: int = 0
    lease: Lease | None = None
    secrets: tuple[str, ...] = DEFAULT_SECRETS
    shared_secrets: tuple[str, ...] = ()
    config_repository: ConfigRepository | None = None
    ticket_store: TicketStore = field(
        default_factory=lambda: TicketStore(
            bucket_name="", operators=[], admins=[], writer_github_oidc_trust=None
        )
    )
    mcp_gateway_token_readers: tuple[str, ...] = ()
    mcp_gateway_host: str = ""
    settings: Mapping[str, str] = field(default_factory=dict)
    escalation_action_key_version: int = 1
    resources: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_tombstone(self) -> bool:
        return self.desired_state in TOMBSTONE_STATES

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TenantRecord:
        """Parse a record, applying defaults and refusing unknown and platform-only fields."""
        problems: list[str] = []
        parsed = _parse_object(data, _RECORD, "", problems)
        if parsed is None or problems:
            raise InvalidRecordError(problems)
        if parsed["schema_version"] != SCHEMA_VERSION:
            problems.append(f"schema_version {parsed['schema_version']} is not {SCHEMA_VERSION}")
        states = {}
        for key in ("desired_state", "observed_state"):
            try:
                states[key] = State(parsed[key])
            except ValueError:
                problems.append(f"{key} {parsed[key]!r} is not a tenant state")
        if states.get("desired_state", State.ACTIVE) not in DESIRED_STATES:
            problems.append(f"desired_state {parsed['desired_state']} is not a desired state")
        lease = None
        if parsed["lease"] is not None:
            try:
                expires_at = datetime.fromisoformat(parsed["lease"]["expires_at"])
            except ValueError:
                problems.append("lease.expires_at is not an ISO 8601 time")
            else:
                if expires_at.tzinfo is None:
                    problems.append("lease.expires_at has no time zone")
                lease = Lease(parsed["lease"]["holder"], expires_at)
        if problems:
            raise InvalidRecordError(problems)
        return cls(
            name=parsed["name"],
            description=parsed["description"],
            desired_state=states["desired_state"],
            observed_state=states["observed_state"],
            generation=parsed["generation"],
            lease=lease,
            secrets=tuple(parsed["secrets"]),
            shared_secrets=tuple(parsed["shared_secrets"]),
            config_repository=parsed["config_repository"],
            ticket_store=parsed["ticket_store"],
            mcp_gateway_token_readers=tuple(parsed["mcp_gateway_token_readers"]),
            mcp_gateway_host=parsed["mcp_gateway_host"],
            settings=parsed["settings"],
            escalation_action_key_version=parsed["escalation_action_key_version"],
            resources=parsed["resources"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "name": self.name,
            "description": self.description,
            "desired_state": self.desired_state.value,
            "observed_state": self.observed_state.value,
            "generation": self.generation,
            "lease": None
            if self.lease is None
            else {"holder": self.lease.holder, "expires_at": self.lease.expires_at.isoformat()},
            "secrets": list(self.secrets),
            "shared_secrets": list(self.shared_secrets),
            "config_repository": copy.deepcopy(self.config_repository),
            "ticket_store": copy.deepcopy(self.ticket_store),
            "mcp_gateway_token_readers": list(self.mcp_gateway_token_readers),
            "mcp_gateway_host": self.mcp_gateway_host,
            "settings": dict(self.settings),
            "escalation_action_key_version": self.escalation_action_key_version,
            "resources": copy.deepcopy(dict(self.resources)),
        }


@dataclass(frozen=True)
class Platform:
    """The deployment facts a tenant record is validated against."""

    name_prefix: str
    cluster_name: str
    mcp_gateway_domain: str
    secret_store_keys: frozenset[str]
    github_oidc_provider_arn: str


def _setting_problems(record: TenantRecord) -> list[str]:
    return setting_problems(record.settings, f"tenant {record.name}")


def setting_problems(settings: Mapping[str, str], source: str) -> list[str]:
    """The reasons a tenant's settings may not hold these names, none when every name is one
    of the tenant settings and carries no secret."""
    problems = []
    allowable = []
    for name in sorted(settings):
        if not SETTING_NAME.match(name):
            problems.append(f"setting {name} is not an upper-case variable name")
        elif SECRET_SETTING_WORDS.search(name):
            problems.append(
                f"setting {name} contains KEY, TOKEN, SECRET, PASSWORD, or PAT, and a secret "
                "belongs in the tenant's secrets"
            )
        elif name in DERIVED_SETTINGS:
            problems.append(
                f"setting {name} is derived from the tenant name or is a platform limit, so a "
                "tenant may not set it"
            )
        else:
            allowable.append(name)
    try:
        refuse_platform_settings(allowable, source)
    except PlatformSettingError as exc:
        problems.append(str(exc))
    return problems


def _principal_problems(record: TenantRecord, platform: Platform) -> list[str]:
    own = tuple(
        f"{prefix}-tenant-{record.name}" for prefix in (platform.name_prefix, platform.cluster_name)
    )
    platform_prefixes = (f"{platform.name_prefix}-", f"{platform.cluster_name}-")
    problems = []
    principals = {
        "ticket_store.operators": record.ticket_store["operators"],
        "ticket_store.admins": record.ticket_store["admins"],
        "mcp_gateway_token_readers": record.mcp_gateway_token_readers,
    }
    for path, arns in principals.items():
        for arn in arns:
            match = ROLE_NAME.match(arn)
            if not match:
                continue
            role = match.group(1)
            if any(role == name or role.startswith(f"{name}-") for name in own):
                continue
            if role.startswith(platform_prefixes):
                problems.append(
                    f"{path} names {arn}, a role of another tenant or of the platform, which a "
                    "tenant may not trust"
                )
    return problems


def _config_repository_problems(record: TenantRecord, platform: Platform) -> list[str]:
    repository = record.config_repository
    if repository is None:
        return []
    problems = []
    if not GITHUB_REPOSITORY.match(repository["github_repository"]):
        problems.append(
            f"config_repository.github_repository {repository['github_repository']} is not "
            "owner/name"
        )
    refs = repository["allowed_refs"]
    if not refs or not all(ref.startswith(("refs/heads/", "refs/tags/")) for ref in refs):
        problems.append(
            "config_repository.allowed_refs must name at least one ref, each under refs/heads/ "
            "or refs/tags/"
        )
    subject = repository["customized_subject"]
    if subject is not None:
        if subject["runner_environment"] not in RUNNER_ENVIRONMENTS:
            problems.append(
                "config_repository.customized_subject.runner_environment must be github-hosted "
                "or self-hosted"
            )
        if not subject["job_workflow_refs"]:
            problems.append(
                "config_repository.customized_subject.job_workflow_refs must name at least one "
                "workflow"
            )
    if not (repository["oidc_provider_arn"] or platform.github_oidc_provider_arn):
        problems.append(
            "config_repository needs a GitHub OIDC provider. Set config_repository."
            "oidc_provider_arn, or give the platform the account's GitHub OIDC provider"
        )
    return problems


def validate_record(record: TenantRecord, platform: Platform) -> TenantRecord:
    """Return the record with defaults applied, or raise listing every rule it breaks."""
    record = TenantRecord.from_dict(record.to_dict())
    problems = []
    if not TENANT_NAME.match(record.name) or record.name == "default":
        problems.append(
            f"tenant name {record.name!r} is not 2 to 16 lowercase letters and digits starting "
            "with a letter, or is default"
        )
    problems.extend(_setting_problems(record))
    for name in record.secrets:
        if not SECRET_NAME.match(name):
            problems.append(
                f"secret {name} is not lowercase letters, digits, and underscores starting "
                "with a letter"
            )
        if name in GENERATED_SECRETS:
            problems.append(
                f"secret {name} is generated for every tenant, so secrets may not name it"
            )
    problems.extend(
        f"shared secret {key} is not a key the secret store holds"
        for key in record.shared_secrets
        if key not in platform.secret_store_keys
    )
    problems.extend(_config_repository_problems(record, platform))
    bucket = record.ticket_store["bucket_name"]
    if bucket and not BUCKET_NAME.match(bucket):
        problems.append(
            f"ticket_store.bucket_name {bucket} is not an S3 bucket name of 3 to 63 lowercase "
            "letters, digits, dots, and hyphens"
        )
    host = record.mcp_gateway_host
    domain = platform.mcp_gateway_domain
    if (
        host
        and domain
        and not (host.endswith(f".{domain}") and HOST_LABEL.match(host.removesuffix(f".{domain}")))
    ):
        problems.append(f"mcp_gateway_host {host} is not <label>.{domain}")
    if record.escalation_action_key_version < 1:
        problems.append("escalation_action_key_version is a whole number of at least 1")
    problems.extend(_principal_problems(record, platform))
    if problems:
        raise InvalidRecordError(problems)
    return record


def unique_values(record: TenantRecord) -> dict[ClaimKind, str]:
    """Return the record's values that only one tenant may hold, by kind."""
    values = {
        ClaimKind.CONFIG_REPOSITORY: (record.config_repository or {}).get("github_repository", ""),
        ClaimKind.MCP_GATEWAY_HOST: record.mcp_gateway_host,
        ClaimKind.TICKET_STORE_BUCKET: record.ticket_store["bucket_name"],
    }
    return {kind: value.lower() for kind, value in values.items() if value}


def claim_key(kind: ClaimKind, value: str) -> str:
    return f"{CLAIM_PREFIX}{kind}/{hashlib.sha256(value.lower().encode()).hexdigest()}"


def record_key(tenant: str) -> str:
    return f"{RECORD_PREFIX}{tenant}.json"


@dataclass(frozen=True)
class StoredRecord:
    record: TenantRecord
    etag: str
    version_id: str


@dataclass(frozen=True)
class MergedTenant:
    """A tenant of the runtime list, from its registry record or else from the TENANTS list."""

    name: str
    desired_state: State
    record: TenantRecord | None
    listed: Mapping[str, Any] | None


DEPLOY_RESOURCES = "deploy"
SIGNING_PROFILE_RESOURCE = "signing_profile"
KMS_KEY_RESOURCE = "kms_key"
WEBHOOK_SECRETS_RESOURCE = "webhook_secrets"
ALERT_TOPIC_RESOURCE = "alert_topic"


def deploy_input(record: TenantRecord, config_bucket: str) -> dict[str, Any]:
    """Return the tenant's entry of the eks-deployer inputs, with its desired state.

    The entry is what the management plane records under resources.deploy, the workspace volume
    handle, ticket store roles, secret ARNs, readable platform secret keys, image prefixes, and
    action key fingerprint ARN, with the ARNs of the webhook secrets among the secrets, the record's
    name, settings, and gateway host, and the registry's bucket as its config bucket.
    """
    entry = copy.deepcopy(dict(record.resources.get(DEPLOY_RESOURCES) or {}))
    webhook = (record.resources.get(WEBHOOK_SECRETS_RESOURCE) or {}).get("arns") or {}
    if webhook:
        entry["secrets"] = {**(entry.get("secrets") or {}), **webhook}
    return {
        **entry,
        "name": record.name,
        "settings": dict(record.settings),
        "mcp_gateway_host": record.mcp_gateway_host,
        "config_bucket": config_bucket,
        "signing_profile": str(record.resources.get(SIGNING_PROFILE_RESOURCE) or ""),
        "kms_key_arn": str((record.resources.get(KMS_KEY_RESOURCE) or {}).get("arn") or ""),
        "alert_topic_arn": str((record.resources.get(ALERT_TOPIC_RESOURCE) or {}).get("arn") or ""),
        "state": record.desired_state.value,
    }


class RegistryStore:
    """The tenant records and uniqueness markers in the tenant config bucket."""

    def __init__(self, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_settings(cls, settings: Settings) -> RegistryStore:
        if not settings.tenant_config_bucket:
            raise RegistryError("TENANT_CONFIG_BUCKET is empty, and it names the registry bucket")
        if settings.aws_use_fips_endpoint:
            os.environ.setdefault(FIPS_ENV_VAR, "true")
        return cls.connect(settings.tenant_config_bucket, settings.aws_region)

    @classmethod
    def connect(cls, bucket: str, region: str) -> RegistryStore:
        """Open the registry in the bucket with the default credential chain.

        botocore resolves a FIPS endpoint when AWS_USE_FIPS_ENDPOINT is set in the environment.
        """
        import boto3

        return cls(boto3.client("s3", region_name=region), bucket)

    def read(self, tenant: str) -> StoredRecord | None:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=record_key(tenant))
        except Exception as exc:
            if error_code(exc) in S3_MISSING_CODES:
                return None
            raise
        record = TenantRecord.from_dict(json.loads(response["Body"].read()))
        return StoredRecord(record, response["ETag"], response.get("VersionId", ""))

    def list_records(self, states: Collection[State] | None = None) -> list[TenantRecord]:
        """Return every record, or those whose desired state is one of the states, by name."""
        records = []
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=RECORD_PREFIX
        ):
            for entry in page.get("Contents", []):
                tenant = entry["Key"].removeprefix(RECORD_PREFIX)
                if "/" in tenant or not tenant.endswith(".json"):
                    continue
                stored = self.read(tenant.removesuffix(".json"))
                if stored and (states is None or stored.record.desired_state in states):
                    records.append(stored.record)
        return sorted(records, key=lambda record: record.name)

    def live_records(self) -> list[TenantRecord]:
        """Return every record that is not a tombstone, by name."""
        return [record for record in self.list_records() if not record.is_tombstone]

    def merged_tenants(self, listed: Iterable[Mapping[str, Any]]) -> list[MergedTenant]:
        """Return the union of the registry and the listed tenants, the record winning a name.

        A tombstone keeps its name out of the list even when the list still names it.
        """
        records = {record.name: record for record in self.list_records()}
        merged = [
            MergedTenant(record.name, record.desired_state, record, None)
            for record in records.values()
            if not record.is_tombstone
        ]
        merged.extend(
            MergedTenant(entry["name"], State.ACTIVE, None, entry)
            for entry in listed
            if entry["name"] not in records
        )
        return sorted(merged, key=lambda tenant: tenant.name)

    def create(
        self,
        record: TenantRecord,
        platform: Platform,
        *,
        holder: str,
        lease_seconds: int = LEASE_SECONDS,
    ) -> StoredRecord:
        """Claim the record's unique values, then write the record holding the holder's lease."""
        record = validate_record(record, platform)
        if existing := self.read(record.name):
            raise _exists(existing)
        self._claim_values(record)
        leased = replace(record, generation=1, lease=_lease(holder, lease_seconds))
        try:
            return self._put(leased, IfNoneMatch="*")
        except StaleRecordError:
            existing = self.read(record.name)
            if existing is None:
                raise
            raise _exists(existing) from None

    def update(
        self, stored: StoredRecord, record: TenantRecord, platform: Platform, *, holder: str
    ) -> StoredRecord:
        """Write the record over the stored one, which the holder must lease and must be current.

        A new unique value is claimed first, and the value it replaces stays reserved.
        """
        _require_lease(stored.record, holder)
        _refuse_revival(stored.record, record)
        record = validate_record(record, platform)
        self._claim_values(record)
        written = replace(
            record, generation=stored.record.generation + 1, lease=stored.record.lease
        )
        return self._put(written, IfMatch=stored.etag)

    def acquire_lease(
        self, tenant: str, *, holder: str, seconds: int = LEASE_SECONDS
    ) -> StoredRecord:
        """Take or renew the lease, refused while another holder's lease has not expired."""
        stored = self._require(tenant)
        lease = stored.record.lease
        if lease is not None and lease.blocks(holder, datetime.now(UTC)):
            raise LeaseHeldError(_held(tenant, lease))
        return self._put(replace(stored.record, lease=_lease(holder, seconds)), IfMatch=stored.etag)

    def release_lease(self, stored: StoredRecord, *, holder: str) -> StoredRecord:
        lease = stored.record.lease
        if lease is None:
            return stored
        if lease.holder != holder:
            raise LeaseHeldError(_held(stored.record.name, lease))
        return self._put(replace(stored.record, lease=None), IfMatch=stored.etag)

    def record_resources(
        self, tenant: str, resources: Mapping[str, Any], *, holder: str
    ) -> StoredRecord:
        """Merge identifiers into the record's resources under the holder's lease.

        The write takes or renews the holder's lease, refused while another holder's lease has
        not expired. A None value drops its resource.
        """
        stored = self._require(tenant)
        merged = dict(stored.record.resources)
        for name, value in resources.items():
            if value is None:
                merged.pop(name, None)
            else:
                merged[name] = copy.deepcopy(value)
        lease = _renewed(stored.record, holder)
        return self._put(replace(stored.record, resources=merged, lease=lease), IfMatch=stored.etag)

    def set_state(
        self,
        tenant: str,
        *,
        holder: str,
        desired: State | None = None,
        observed: State | None = None,
        release: bool = False,
    ) -> StoredRecord:
        """Move the record's desired or observed state under the holder's lease.

        The write takes or renews the lease, or with release clears it. A tombstone never returns
        to a live state.
        """
        stored = self._require(tenant)
        current = stored.record
        changed = replace(
            current,
            desired_state=desired or current.desired_state,
            observed_state=observed or current.observed_state,
        )
        _refuse_revival(current, changed)
        lease = _renewed(current, holder)
        generation = current.generation + (
            changed.desired_state != current.desired_state
            or changed.observed_state != current.observed_state
        )
        written = replace(changed, generation=generation, lease=None if release else lease)
        return self._put(written, IfMatch=stored.etag)

    def break_lease(self, tenant: str) -> str | None:
        """Clear the lease whoever holds it, and return the prior holder."""
        stored = self._require(tenant)
        if stored.record.lease is None:
            return None
        self._put(replace(stored.record, lease=None), IfMatch=stored.etag)
        return stored.record.lease.holder

    def claim(self, tenant: str, kind: ClaimKind, value: str) -> None:
        """Write the tenant's marker on the value, accepting a marker the tenant already holds."""
        key = claim_key(kind, value)
        body = json.dumps({"tenant": tenant, "kind": kind.value, "value": value.lower()})
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body.encode(),
                IfNoneMatch="*",
                ContentType="application/json",
            )
            return
        except Exception as exc:
            if error_code(exc) not in S3_CONFLICT_CODES:
                raise
        owner = json.loads(self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read())
        if owner["tenant"] != tenant:
            raise ClaimHeldError(
                f"{kind} {value} belongs to tenant {owner['tenant']}, and a value a tenant once "
                "held stays reserved to it"
            )

    def _claim_values(self, record: TenantRecord) -> None:
        for kind, value in unique_values(record).items():
            self.claim(record.name, kind, value)

    def _require(self, tenant: str) -> StoredRecord:
        stored = self.read(tenant)
        if stored is None:
            raise RecordMissingError(f"the registry holds no record for tenant {tenant}")
        return stored

    def _put(self, record: TenantRecord, **condition: str) -> StoredRecord:
        try:
            response = self.client.put_object(
                Bucket=self.bucket,
                Key=record_key(record.name),
                Body=json.dumps(record.to_dict(), indent=2, sort_keys=True).encode(),
                ContentType="application/json",
                **condition,
            )
        except Exception as exc:
            if error_code(exc) in S3_CONFLICT_CODES:
                raise StaleRecordError(
                    f"the record of tenant {record.name} changed after it was read. Read it "
                    "again and retry"
                ) from exc
            raise
        return StoredRecord(record, response["ETag"], response.get("VersionId", ""))


def error_code(exc: BaseException) -> str:
    """Return the AWS error code of a botocore error, or of the error it was raised from."""
    for error in (exc, exc.__cause__):
        response = getattr(error, "response", None)
        if isinstance(response, Mapping) and (code := (response.get("Error") or {}).get("Code")):
            return str(code)
    return ""


def _lease(holder: str, seconds: int) -> Lease:
    return Lease(holder, datetime.now(UTC) + timedelta(seconds=seconds))


def _renewed(record: TenantRecord, holder: str) -> Lease:
    lease = record.lease
    if lease is not None and lease.blocks(holder, datetime.now(UTC)):
        raise LeaseHeldError(_held(record.name, lease))
    return _lease(holder, LEASE_SECONDS)


def require_removed(record: TenantRecord) -> None:
    """Refuse a purge of a tenant whose removal has not completed."""
    if record.observed_state not in TOMBSTONE_STATES:
        raise PurgeRefusedError(
            f"tenant {record.name} is {record.observed_state}, and a purge runs only after its "
            "removal completes"
        )


def _held(tenant: str, lease: Lease) -> str:
    return (
        f"{lease.holder} holds the lease on tenant {tenant} until "
        f"{lease.expires_at.isoformat()}. Wait for it to expire, or break it with "
        f"inv tenant-break-lease --tenant {tenant}"
    )


def _exists(stored: StoredRecord) -> RecordExistsError:
    record = stored.record
    if record.is_tombstone:
        return RecordExistsError(
            f"tenant {record.name} is a tombstone in state {record.desired_state} at record "
            f"version {stored.version_id}, and a removed tenant name is never reused"
        )
    lease = record.lease
    holder = f", and {lease.holder} holds its lease" if lease is not None else ""
    return RecordExistsError(
        f"tenant {record.name} already has a record in state {record.observed_state} at record "
        f"version {stored.version_id}{holder}"
    )


def _require_lease(record: TenantRecord, holder: str) -> None:
    lease = record.lease
    now = datetime.now(UTC)
    if lease is not None and lease.blocks(holder, now):
        raise LeaseHeldError(_held(record.name, lease))
    if lease is None or lease.holder != holder or lease.expires_at <= now:
        raise LeaseError(
            f"{holder} does not hold the lease on tenant {record.name}. Acquire it first"
        )


def _refuse_revival(current: TenantRecord, record: TenantRecord) -> None:
    allowed = {State.REMOVED: TOMBSTONE_STATES, State.PURGED: {State.PURGED}}.get(
        current.desired_state
    )
    if allowed is not None and record.desired_state not in allowed:
        raise TombstoneError(
            f"tenant {current.name} is a tombstone in state {current.desired_state}, and it "
            f"may not return to {record.desired_state}"
        )
