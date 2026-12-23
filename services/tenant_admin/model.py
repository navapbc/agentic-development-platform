"""The requests, results, and resource names the tenant lifecycle workflows and activities share.

The workflows import only this module, so nothing here reaches AWS, the database, or Temporal.
"""

from __future__ import annotations

from dataclasses import dataclass, field

KMS_KEY = "kms_key"
WORKER_ROLE = "worker_role"
REVIEW_ROLE = "review_role"
GATEWAY_ROLE = "gateway_role"
IMAGE_CREATION_ROLE = "image_creation_role"
SECRETS = "secrets"
IMAGE_REPOSITORIES = "image_repositories"
SIGNING_PROFILE = "signing_profile"
UPLOAD_ACCESS = "upload_access"
TICKET_STORE = "ticket_store"
WORKSPACE = "workspace"
POD_IDENTITY = "pod_identity"
DATABASE_ROLE = "database_role"
TEMPORAL_NAMESPACE = "temporal_namespace"
MODEL_TEAM = "model_team"
DEPLOY = "deploy"
CI_BINDINGS = "ci_bindings"
VERIFIER_ROLE = "verifier_role"
VERIFIER_POD_IDENTITY = "verifier_pod_identity"
WEBHOOK_SECRETS = "webhook_secrets"
TICKET_FOLDER = "ticket_folder"
ALERT_TOPIC = "alert_topic"

# Onboarding creates these in order, each after every resource it names.
ONBOARD_RESOURCES = (
    KMS_KEY,
    WORKER_ROLE,
    REVIEW_ROLE,
    GATEWAY_ROLE,
    IMAGE_CREATION_ROLE,
    SECRETS,
    IMAGE_REPOSITORIES,
    SIGNING_PROFILE,
    UPLOAD_ACCESS,
    TICKET_STORE,
    WORKSPACE,
    POD_IDENTITY,
    DATABASE_ROLE,
    TEMPORAL_NAMESPACE,
    MODEL_TEAM,
    DEPLOY,
)
# Onboarding creates these after ONBOARD_RESOURCES, and removal and purge release them after their
# own releases, each behind a workflow patch, so a run that started before them replays.
LATER_ONBOARD_RESOURCES = (VERIFIER_ROLE, VERIFIER_POD_IDENTITY, WEBHOOK_SECRETS)
LATER_RELEASES = (WEBHOOK_SECRETS, VERIFIER_POD_IDENTITY, VERIFIER_ROLE)
# Onboarding records the tenant's folder of the platform ticket bucket last, and a purge deletes
# its objects last, each behind a workflow patch of its own.
TICKET_FOLDER_RESOURCES = (TICKET_FOLDER,)
# Onboarding and an update create the tenant's alert topic, and a purge deletes it, each behind a
# workflow patch of its own.
ALERT_TOPIC_RESOURCES = (ALERT_TOPIC,)
# An update puts the current resource policy on each of these recorded resources.
POLICY_RESOURCES = (SECRETS, WEBHOOK_SECRETS)
IAM_ROLE_RESOURCES = (
    WORKER_ROLE,
    REVIEW_ROLE,
    GATEWAY_ROLE,
    IMAGE_CREATION_ROLE,
    TICKET_STORE,
    VERIFIER_ROLE,
)
# Disable blocks these in order before any run hears of it, and enable unblocks them in reverse.
ACCESS_RESOURCES = (MODEL_TEAM, DATABASE_ROLE, TEMPORAL_NAMESPACE)
# Removal revokes the tenant's AWS identities. The database role, namespace, keys, and secrets
# stay until the purge, so the removed tenant's audit trail stays readable.
REMOVE_RELEASES = (
    UPLOAD_ACCESS,
    CI_BINDINGS,
    POD_IDENTITY,
    TICKET_STORE,
    WORKER_ROLE,
    REVIEW_ROLE,
    GATEWAY_ROLE,
)
PURGE_RELEASES = (
    DATABASE_ROLE,
    TEMPORAL_NAMESPACE,
    SECRETS,
    IMAGE_REPOSITORIES,
    IMAGE_CREATION_ROLE,
    SIGNING_PROFILE,
    WORKSPACE,
    KMS_KEY,
)

ONBOARD = "onboard"
UPDATE = "update"
DISABLE = "disable"
ENABLE = "enable"
REMOVE = "remove"
PURGE = "purge"
BREAK_LEASE = "break-lease"

# The error type of a request the management plane refuses, which no retry changes.
REFUSED = "TenantOperationRefused"

SLACK = "slack"
OPERATOR = "operator"


@dataclass
class OnboardRequest:
    """``settings`` names the tenant settings the record starts with, which the first bundle
    upload validates against."""

    tenant: str
    actor: str
    channel: str = SLACK
    description: str = ""
    upload_identity: UploadIdentity | None = None
    settings: dict[str, str] = field(default_factory=dict)


@dataclass
class UploadIdentity:
    """Who may upload the tenant's configuration and secrets, chosen at onboarding.

    The tenant's upload role trusts ``principal_arns``, narrowed to ``source_identities`` when
    set. Every field is an identifier, never a secret.
    """

    mode: str = "trusted_principals"
    principal_arns: tuple[str, ...] = ()
    source_identities: tuple[str, ...] = ()


@dataclass
class TenantRequest:
    tenant: str
    actor: str
    channel: str = SLACK


@dataclass
class UpdateRequest:
    """``settings`` names the tenant settings to set, and an empty value unsets one. The others
    keep their values."""

    tenant: str
    actor: str
    channel: str = SLACK
    description: str = ""
    settings: dict[str, str] = field(default_factory=dict)


@dataclass
class Approval:
    """One administrator's approval. ``principal`` is the verified identity that approved, a
    Slack user as slack:<organization>/<user>, an AWS principal ARN, or local:<user> in the local
    stack. The workflow sets ``administrator`` to the administrator registry's ID of that
    principal, which is the same whether the approval came from Slack or the operator fallback."""

    administrator: str
    principal: str = ""
    channel: str = SLACK


@dataclass
class ApprovalState:
    approvers: list[str]
    required: int


@dataclass
class Outcome:
    tenant: str
    operation: str
    state: str
    approvers: list[str] = field(default_factory=list)
    required: int = 0


@dataclass
class BeginRequest:
    tenant: str
    holder: str
    operation: str
    desired: str = ""
    observed: str = ""
    description: str = ""
    upload_identity: UploadIdentity | None = None
    settings: dict[str, str] = field(default_factory=dict)


@dataclass
class ResourceStep:
    tenant: str
    resource: str
    holder: str


@dataclass
class AccessStep:
    tenant: str
    resource: str
    blocked: bool


@dataclass
class TenantStep:
    tenant: str
    actor: str = ""
    state: str = ""


@dataclass
class SettingsStep:
    tenant: str
    holder: str
    description: str
    settings: dict[str, str]


@dataclass
class FinishRequest:
    tenant: str
    holder: str
    operation: str
    actor: str
    channel: str
    observed: str = ""
    approvals: list[Approval] = field(default_factory=list)
    required: int = 0
