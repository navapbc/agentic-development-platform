"""The CI roles a tenant's project repositories assume to push and sign the tenant's images, or to
write the tenant's rebar ticket store.

A tenant opts a project repository in under a section of its bundle's github.yaml, as in

    image_publishing:
      refs: [refs/heads/main]
      repositories: [agentic-demo-service]
    ticket_sync:
      refs: [refs/heads/main]
      repositories: [agentic-development-platform]

Each name is a repositories.yaml repository with backend github on github.com. When the bundle
activates, the management plane resolves each one to its numeric repository ID with the tenant's
GITHUB_TOKEN, confirms the token may push to it, claims the ID as github-repository in the claims
store, and binds it to the tenant's CI role of the section. A repository the token cannot push
to, or that another tenant claims, is refused and reported. A repository repositories.yaml marks
ci_only, which the tenant does not work on, needs no push. The management plane reads it through
the GitHub API with the tenant's GITHUB_TOKEN and binds it once the token may read it. A
repository the bundle drops leaves the trust, and its claim is released once no section of the
tenant binds it.

image_publishing binds to <cluster>-tenant-<tenant>-ci, which admits the job_workflow_ref of
agentic-image-publish.yml and holds policies/identity/ci.json, which pushes under the tenant's
image prefix and signs with the tenant's own Signer profile. The first AUTOMATIC_BINDINGS bind
without approval. Each later one waits for an administrator, who is alerted in the administrator
channel, and an approved binding lands on an overflow role, <cluster>-tenant-<tenant>-ci-<n>,
each holding up to BINDINGS_PER_ROLE.

ticket_sync binds to <cluster>-tenant-<tenant>-ci-tickets, which admits the job_workflow_ref of
reconcile-bridge.yml, carries the ticket-store role class, and holds the ticket store writer's
policies/identity/ticket-store-writer.json, so it writes only the tenant's folder of the platform
ticket bucket. It binds up to BINDINGS_PER_ROLE repositories and refuses the rest.

The bindings, the CI roles, and the allowed refs are recorded in the tenant's registry record as
ci_bindings, the ticket_sync ones under its ticket_sync key. A CI role's trust is one statement
for the account's token.actions.githubusercontent.com provider, admitting a repository_id the
role binds and a job_workflow_ref of the section's workflow at an allowed ref. AWS evaluates those
claims only for that issuer, so a provider of any other issuer is refused. Every CI role carries
the tenant permissions boundary.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from services.integration.slack.tokens import CI_BINDING_ALERT
    from services.tenant_admin import TASK_QUEUE, model
    from services.tenant_admin.upload_identity import TRUST_POLICY_LIMIT

GITHUB_ISSUER = "token.actions.githubusercontent.com"
GITHUB_AUDIENCE = "sts.amazonaws.com"
GITHUB_API_URL = "https://api.github.com"
PUBLISH_WORKFLOW = "agentic-image-publish.yml"
OPT_IN_SECTION = "image_publishing"
TICKET_SYNC_WORKFLOW = "reconcile-bridge.yml"
TICKET_SYNC_SECTION = "ticket_sync"
CREDENTIAL_REF = "GITHUB_TOKEN"
CREDENTIAL_ARN_KEY = "github_token"
AUTOMATIC_BINDINGS = 50
BINDINGS_PER_ROLE = 50
# The longest repository ID the trust size check assumes, ten digits as GitHub issues them.
_WIDEST_REPOSITORY_ID = "9" * 10
CI_ROLE_CLASS = "ci"
CI_ROLE_SUFFIX = "-ci"
CI_SESSION_SECONDS = 3600
ALERT_TITLE = "CI repository binding requested"
HOLDER = "ci-bindings"
BOUND = "bound"
PENDING = "pending"
DENIED = "denied"
WORKFLOW = "CiBindingDecisionWorkflow"
DECIDE_UPDATE = "decide_ci_binding"
DECIDE_ACTIVITY = "decide_ci_binding"
DECISION_WINDOW = timedelta(hours=72)
GITHUB_TIMEOUT_SECONDS = 10.0
_REF = re.compile(r"^refs/(heads|tags)/[A-Za-z0-9._/*-]+$")
_ROLE_POLICY = "tenant"
_STEP = timedelta(minutes=5)
_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1), maximum_attempts=5)


@dataclass(frozen=True)
class GitHubRepository:
    id: int
    full_name: str
    push: bool


@dataclass(frozen=True)
class Publishing:
    """The owner/name of each repository a bundle opts in, in its order, and the allowed refs."""

    repositories: tuple[str, ...] = ()
    refs: tuple[str, ...] = ()
    ci_only: frozenset[str] = frozenset()
    """The owner/name of each opted-in repository repositories.yaml marks ci_only, which binds
    once the tenant's token may read it, with no push check."""


@dataclass(frozen=True)
class BindingKind:
    """What a binding lets a repository's CI do: the github.yaml section that opts it in, the
    workflow its trust admits, the registry key of its bindings, and its CI role."""

    section: str
    workflow: str
    record_key: str
    role_suffix: str
    role_class: str
    policy: str
    purpose: str
    overflow: bool


IMAGE_PUBLISHING = BindingKind(
    section=OPT_IN_SECTION,
    workflow=PUBLISH_WORKFLOW,
    record_key="",
    role_suffix=CI_ROLE_SUFFIX,
    role_class=CI_ROLE_CLASS,
    policy="ci",
    purpose="Pushes and signs the images of the {tenant} tenant from its CI.",
    overflow=True,
)
TICKET_SYNC = BindingKind(
    section=TICKET_SYNC_SECTION,
    workflow=TICKET_SYNC_WORKFLOW,
    record_key=TICKET_SYNC_SECTION,
    role_suffix=f"{CI_ROLE_SUFFIX}-tickets",
    role_class="ticket-store",
    policy="ticket-store-writer",
    purpose="Writes the rebar ticket store of the {tenant} tenant from its CI.",
    overflow=False,
)
BINDING_KINDS = (IMAGE_PUBLISHING, TICKET_SYNC)
OptIns = Mapping[BindingKind, Publishing]


def _compact(document: Mapping[str, Any]) -> str:
    return json.dumps(document, separators=(",", ":"))


def ci_trust_policy(
    provider_arn: str,
    repository_ids: Sequence[str],
    refs: Sequence[str],
    workflow: str = PUBLISH_WORKFLOW,
    owners: Sequence[str] = (),
) -> dict[str, Any]:
    """Return the trust of a CI role that binds the repository IDs, which belong to the owners,
    at the allowed refs of the workflow."""
    owners = sorted(set(owners))
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": provider_arn},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    "StringEquals": {
                        f"{GITHUB_ISSUER}:aud": GITHUB_AUDIENCE,
                        f"{GITHUB_ISSUER}:repository_id": sorted(repository_ids, key=int),
                    },
                    # IAM refuses a trust of the GitHub provider whose sub and job_workflow_ref
                    # conditions match every repository, so both name the owners, and the
                    # repository IDs above pin the repositories.
                    "StringLike": {
                        f"{GITHUB_ISSUER}:sub": [f"repo:{owner}/*" for owner in owners],
                        f"{GITHUB_ISSUER}:job_workflow_ref": [
                            f"{owner}/*/.github/workflows/{workflow}@{ref}"
                            for owner in owners
                            for ref in refs
                        ],
                    },
                },
            }
        ],
    }


def _owner(full_name: str) -> str:
    return full_name.partition("/")[0]


def github_repository(api_url: str, token: str, full_name: str) -> GitHubRepository | None:
    """Return the repository as the token sees it, or None when the token cannot read it."""
    import httpx

    response = httpx.get(
        f"{api_url}/repos/{full_name}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=GITHUB_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    if response.status_code in (401, 404):
        return None
    response.raise_for_status()
    body = response.json()
    return GitHubRepository(
        id=int(body["id"]),
        full_name=str(body["full_name"]),
        push=bool((body.get("permissions") or {}).get("push")),
    )


class _TokenRefNames:
    """Resolve a token reference to its own name, so a resolved credential names its token_ref."""

    def resolve(self, ref: str) -> str:
        return ref


def _yaml(files: Mapping[str, str], name: str) -> Mapping[str, Any]:
    import yaml

    from services.integration.credentials import ConfigError

    loaded = yaml.safe_load(files.get(f"{name}.yaml") or "") or {}
    if not isinstance(loaded, Mapping):
        raise ConfigError(f"{name}.yaml is not a mapping")
    return loaded


def _strings(section: Mapping[str, Any], name: str, kind: BindingKind) -> list[str]:
    from services.integration.credentials import ConfigError

    value = section.get(name) or []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(f"github.yaml {kind.section}.{name} is not a list of names")
    return list(dict.fromkeys(value))


def bundle_publishing(files: Mapping[str, str], kind: BindingKind = IMAGE_PUBLISHING) -> Publishing:
    """Return the repositories and refs the bundle's github.yaml opts in under the kind's
    section, or refuse the section.

    ``files`` maps each <name>.yaml of the bundle to its text.
    """
    from services.integration.credentials import ConfigError
    from services.integration.github.credentials import (
        GitHubCredentialResolver,
        UnconfiguredRepositoryError,
        parse_github_config,
    )
    from services.integration.repositories import GITHUB, parse_repositories

    github = _yaml(files, "github")
    section = github.get(kind.section)
    if section is None:
        return Publishing()
    if not isinstance(section, Mapping):
        raise ConfigError(f"github.yaml {kind.section} is not a mapping")
    unknown = sorted(str(key) for key in section if key not in {"refs", "repositories"})
    if unknown:
        raise ConfigError(f"github.yaml {kind.section} has unknown fields: {', '.join(unknown)}")
    names = _strings(section, "repositories", kind)
    refs = _strings(section, "refs", kind)
    if not names:
        return Publishing()
    problems = [
        f"ref {ref} is not refs/heads/<branch> or refs/tags/<tag>"
        for ref in refs
        if not _REF.match(ref) or ".." in ref
    ]
    if not refs:
        problems.append(f"it names no refs, so no run of {kind.workflow} could assume its role")
    registry = parse_repositories(_yaml(files, "repositories"), root="/").binding_registry()
    resolver = GitHubCredentialResolver(
        parse_github_config(github, registry), registry.names(GITHUB), _TokenRefNames()
    )
    repositories: list[str] = []
    ci_only: set[str] = set()
    for name in names:
        try:
            credential = resolver.resolve(name)
        except UnconfiguredRepositoryError:
            credential = None
        if credential is None:
            problems.append(f"{name} is not a repository with backend github in repositories.yaml")
        elif credential.api_url.rstrip("/") != GITHUB_API_URL:
            problems.append(
                f"{name} is on {credential.api_url}, and only a github.com repository binds, "
                f"because AWS reads the repository_id and job_workflow_ref claims only from "
                f"{GITHUB_ISSUER}"
            )
        elif credential.token != CREDENTIAL_REF:
            problems.append(
                f"{name} uses token_ref {credential.token}, and the platform verifies a "
                f"repository only with the tenant's {CREDENTIAL_REF}"
            )
        else:
            repositories.append(f"{credential.owner}/{name}")
            if registry.require(name).ci_only:
                ci_only.add(f"{credential.owner}/{name}")
    if problems:
        raise ConfigError(f"github.yaml {kind.section}: " + ". ".join(problems))
    return Publishing(tuple(repositories), tuple(refs), frozenset(ci_only))


@dataclass
class Binding:
    repository: str
    state: str
    role: int = 0
    admin_ts: str = ""
    admin_token: str = ""
    decided_by: str = ""


@dataclass
class BindingRecord:
    """The tenant's ci_bindings registry resource: the allowed refs, each CI role by index, and
    each binding by repository ID."""

    refs: list[str] = field(default_factory=list)
    roles: dict[int, dict[str, str]] = field(default_factory=dict)
    bindings: dict[str, Binding] = field(default_factory=dict)

    @classmethod
    def read(cls, raw: Any, kind: BindingKind = IMAGE_PUBLISHING) -> BindingRecord:
        raw = raw if isinstance(raw, Mapping) else {}
        if kind.record_key:
            raw = raw.get(kind.record_key)
            raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            refs=list(raw.get("refs") or []),
            roles={int(index): dict(role) for index, role in (raw.get("roles") or {}).items()},
            bindings={
                str(repository_id): Binding(**binding)
                for repository_id, binding in (raw.get("bindings") or {}).items()
            },
        )

    def to_record(self) -> dict[str, Any] | None:
        if not self.roles and not self.bindings:
            return None
        return {
            "refs": list(self.refs),
            "roles": {str(index): role for index, role in sorted(self.roles.items())},
            "bindings": {
                repository_id: binding.__dict__.copy()
                for repository_id, binding in sorted(self.bindings.items())
            },
        }

    def merged_into(self, raw: Any, kind: BindingKind) -> dict[str, Any] | None:
        """Return the ci_bindings resource with this kind's bindings replaced by this record."""
        merged = dict(raw) if isinstance(raw, Mapping) else {}
        part = self.to_record()
        if kind.record_key:
            merged.pop(kind.record_key, None)
            if part is not None:
                merged[kind.record_key] = part
        else:
            for key in ("refs", "roles", "bindings"):
                merged.pop(key, None)
            merged.update(part or {})
        return merged or None

    def bound_on(self, index: int) -> list[str]:
        return sorted(
            (
                repository_id
                for repository_id, binding in self.bindings.items()
                if binding.state == BOUND and binding.role == index
            ),
            key=int,
        )

    def overflow_role(self) -> int:
        """The first overflow role with room for one more binding."""
        index = 1
        while len(self.bound_on(index)) >= BINDINGS_PER_ROLE:
            index += 1
        return index


@dataclass
class CiBindingRef:
    tenant: str
    repository_id: str


@dataclass
class CiBindingDecision:
    """An administrator's Approve or Deny of one binding beyond the automatic ones."""

    tenant: str
    repository_id: str
    approve: bool
    actor: str
    actor_type: str
    principal: str = ""
    channel: str = ""
    message_ts: str = ""
    message_blocks: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class CiBindingOutcome:
    reply: str
    applied: bool = False


def ci_workflow_id(tenant: str, repository_id: str) -> str:
    return f"ci-binding-{tenant}-{repository_id}"


class CiBindings:
    """Bind the repositories a tenant's bundle opts in to the tenant's CI roles."""

    def __init__(
        self,
        *,
        facts: Any,
        clients: Callable[[str], Any],
        registry: Any,
        claims: Any,
        github: Callable[[str, str, str], GitHubRepository | None] = github_repository,
        slack: Any | None = None,
        action_key: str = "",
    ) -> None:
        self._facts = facts
        self._clients = clients
        self._registry = registry
        self._claims = claims
        self._github = github
        self._slack = slack
        self._action_key = action_key

    def provider_arn(self) -> str:
        """The account's GitHub OIDC provider, refusing a provider of any other issuer."""
        from services.integration.credentials import ConfigError

        facts = self._facts
        expected = f"arn:{facts.partition}:iam::{facts.account_id}:oidc-provider/{GITHUB_ISSUER}"
        named = facts.github_oidc_provider_arn or expected
        if named != expected:
            raise ConfigError(
                f"the platform's GitHub OIDC provider {named} is not the provider of "
                f"{GITHUB_ISSUER}, the only issuer whose repository_id and job_workflow_ref "
                "claims AWS evaluates, so no repository publishes images"
            )
        return expected

    def prepare(self, files: Mapping[str, str]) -> dict[BindingKind, Publishing]:
        """Return what the bundle opts in under each section, or refuse the bundle before it
        activates."""
        from services.integration.credentials import ConfigError

        opt_ins: dict[BindingKind, Publishing] = {}
        for kind in BINDING_KINDS:
            publishing = bundle_publishing(files, kind)
            opt_ins[kind] = publishing
            if not publishing.repositories:
                continue
            widest = ci_trust_policy(
                self.provider_arn(),
                [_WIDEST_REPOSITORY_ID] * BINDINGS_PER_ROLE,
                publishing.refs,
                kind.workflow,
                [_owner(name) for name in publishing.repositories],
            )
            if len(_compact(widest)) > TRUST_POLICY_LIMIT:
                raise ConfigError(
                    f"github.yaml {kind.section}.refs would make a CI role's trust longer than "
                    f"the {TRUST_POLICY_LIMIT} characters IAM allows. Name fewer refs"
                )
            if kind is TICKET_SYNC:
                try:
                    self._facts.ticket_values()
                except ValueError as exc:
                    raise ConfigError(f"github.yaml {kind.section}: {exc}") from exc
        return opt_ins

    def _role_name(self, tenant: str, kind: BindingKind, index: int) -> str:
        suffix = kind.role_suffix if index == 0 else f"{kind.role_suffix}-{index}"
        return self._facts.role_name(tenant, suffix)

    def _policy_values(self, kind: BindingKind, resources: Mapping[str, Any]) -> dict[str, str]:
        if kind is TICKET_SYNC:
            return self._facts.ticket_values()
        return {"tenant_signing_profile_arn": str(resources[model.SIGNING_PROFILE])}

    def _ensure_role(
        self,
        tenant: str,
        kind: BindingKind,
        index: int,
        record: BindingRecord,
        resources: Mapping[str, Any],
    ) -> dict[str, str]:
        from botocore.exceptions import ClientError
        from scripts.tenant_registry import error_code

        from services.tenant_admin.aws import IDENTITY_POLICIES, render_policy

        iam = self._clients("iam")
        name = self._role_name(tenant, kind, index)
        bound = record.bound_on(index)
        owners = [_owner(record.bindings[repository_id].repository) for repository_id in bound]
        trust = _compact(
            ci_trust_policy(self.provider_arn(), bound, record.refs, kind.workflow, owners)
        )
        try:
            arn = iam.get_role(RoleName=name)["Role"]["Arn"]
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=trust)
        except ClientError as exc:
            if error_code(exc) != "NoSuchEntity":
                raise
            arn = iam.create_role(
                RoleName=name,
                Description=kind.purpose.format(tenant=tenant),
                AssumeRolePolicyDocument=trust,
                PermissionsBoundary=self._facts.boundary_policy_arn,
                MaxSessionDuration=CI_SESSION_SECONDS,
                Tags=[
                    {"Key": "tenant", "Value": tenant},
                    {"Key": "tenant-role", "Value": kind.role_class},
                ],
            )["Role"]["Arn"]
        policy = render_policy(
            IDENTITY_POLICIES / f"{kind.policy}.json",
            self._facts.values(tenant, **self._policy_values(kind, resources)),
        )
        iam.put_role_policy(RoleName=name, PolicyName=_ROLE_POLICY, PolicyDocument=policy)
        return {"arn": str(arn), "name": name}

    def _delete_role(self, name: str) -> None:
        from botocore.exceptions import ClientError
        from scripts.tenant_registry import error_code

        iam = self._clients("iam")
        try:
            for page in iam.get_paginator("list_role_policies").paginate(RoleName=name):
                for policy in page.get("PolicyNames", []):
                    iam.delete_role_policy(RoleName=name, PolicyName=policy)
            iam.delete_role(RoleName=name)
        except ClientError as exc:
            if error_code(exc) != "NoSuchEntity":
                raise

    def _apply_roles(
        self,
        tenant: str,
        kind: BindingKind,
        record: BindingRecord,
        resources: Mapping[str, Any],
    ) -> None:
        """Write the trust of every role that binds a repository, and delete every other."""
        bound = sorted({b.role for b in record.bindings.values() if b.state == BOUND})
        for index in bound:
            record.roles[index] = self._ensure_role(tenant, kind, index, record, resources)
        for index in sorted(set(record.roles) - set(bound)):
            self._delete_role(record.roles.pop(index)["name"])

    def _claim(self, tenant: str, repository_id: str) -> bool:
        from services.integration.tenant_claims import GITHUB_REPOSITORY, Claim

        claim = Claim(GITHUB_REPOSITORY, repository_id)
        self._claims.create(tenant, claim)
        if self._claims.check(tenant, claim).held:
            return True
        self._claims.release(tenant, claim)
        return False

    def _release_claim(self, tenant: str, repository_id: str) -> None:
        from services.integration.tenant_claims import GITHUB_REPOSITORY, Claim

        self._claims.release(tenant, Claim(GITHUB_REPOSITORY, repository_id))

    def _token(self, resources: Mapping[str, Any]) -> str:
        from botocore.exceptions import ClientError
        from scripts.tenant_registry import error_code

        arn = ((resources.get(model.SECRETS) or {}).get("arns") or {}).get(CREDENTIAL_ARN_KEY)
        if not arn:
            return ""
        try:
            answer = self._clients("secretsmanager").get_secret_value(SecretId=arn)
        except ClientError as exc:
            if error_code(exc) != "ResourceNotFoundException":
                raise
            return ""
        return str(answer.get("SecretString") or "")

    def _write(self, tenant: str, kind: BindingKind, record: BindingRecord) -> None:
        current = self._registry.read(tenant).record.resources.get(model.CI_BINDINGS)
        stored = self._registry.record_resources(
            tenant, {model.CI_BINDINGS: record.merged_into(current, kind)}, holder=HOLDER
        )
        self._registry.release_lease(stored, holder=HOLDER)

    def _verified(
        self, tenant: str, publishing: Publishing, token: str
    ) -> tuple[dict[str, str], list[str]]:
        """Return each opted-in repository the token may push to and the tenant holds, by ID,
        and a line for each one refused."""
        wanted: dict[str, str] = {}
        refused: list[str] = []
        for full_name in publishing.repositories:
            repository = self._github(GITHUB_API_URL, token, full_name) if token else None
            if repository is None:
                reason = f"the tenant's {CREDENTIAL_REF} cannot read it"
            elif not repository.push and full_name not in publishing.ci_only:
                reason = f"the tenant's {CREDENTIAL_REF} cannot push to it"
            elif not self._claim(tenant, str(repository.id)):
                reason = "another tenant binds it"
            else:
                wanted[str(repository.id)] = full_name
                continue
            refused.append(f"{full_name} is refused, because {reason}.")
        return wanted, refused

    @staticmethod
    def _bound_elsewhere(raw: Any, kind: BindingKind, repository_id: str) -> bool:
        return any(
            repository_id in BindingRecord.read(raw, other).bindings
            for other in BINDING_KINDS
            if other is not kind
        )

    def _reconcile(
        self, tenant: str, kind: BindingKind, publishing: Publishing
    ) -> tuple[list[str], dict[str, Binding]]:
        stored = self._registry.read(tenant)
        resources = stored.record.resources
        raw = resources.get(model.CI_BINDINGS)
        record = BindingRecord.read(raw, kind)
        if not publishing.repositories and record.to_record() is None:
            return [], {}
        token = self._token(resources) if publishing.repositories else ""
        wanted, lines = self._verified(tenant, publishing, token)
        for repository_id in sorted(set(record.bindings) - set(wanted)):
            del record.bindings[repository_id]
            if not self._bound_elsewhere(raw, kind, repository_id):
                self._release_claim(tenant, repository_id)
        for repository_id, full_name in wanted.items():
            if repository_id in record.bindings:
                record.bindings[repository_id].repository = full_name
            elif len(record.bound_on(0)) < AUTOMATIC_BINDINGS:
                record.bindings[repository_id] = Binding(full_name, BOUND, 0)
            elif kind.overflow:
                record.bindings[repository_id] = Binding(full_name, PENDING)
            else:
                if not self._bound_elsewhere(raw, kind, repository_id):
                    self._release_claim(tenant, repository_id)
                lines.append(
                    f"{full_name} is refused, because {kind.section} binds at most "
                    f"{AUTOMATIC_BINDINGS} repositories."
                )
        record.refs = list(publishing.refs)
        self._apply_roles(tenant, kind, record, resources)
        self._write(tenant, kind, record)
        for repository_id, full_name in wanted.items():
            binding = record.bindings.get(repository_id)
            if binding is None:
                continue
            if binding.state == BOUND:
                lines.append(
                    f"{full_name} {self._bound_verb(kind)} through "
                    f"{record.roles[binding.role]['arn']}."
                )
            elif binding.state == PENDING:
                lines.append(f"{full_name} waits for administrator approval.")
            else:
                lines.append(f"{full_name} was denied by an administrator.")
        if any(binding.state == BOUND for binding in record.bindings.values()):
            lines.append(self._bound_summary(tenant, kind, resources))
        unalerted = {
            repository_id: binding
            for repository_id, binding in record.bindings.items()
            if binding.state == PENDING and not binding.admin_ts
        }
        return lines, unalerted

    @staticmethod
    def _bound_verb(kind: BindingKind) -> str:
        return "writes tickets" if kind is TICKET_SYNC else "publishes"

    def _bound_summary(self, tenant: str, kind: BindingKind, resources: Mapping[str, Any]) -> str:
        if kind is TICKET_SYNC:
            from services.tenant_admin.aws import ticket_prefix

            return f"Write the ticket store at s3://{self._facts.ticket_bucket}/{ticket_prefix(tenant)}."
        return (
            f"Push under {self._facts.image_prefix(tenant)}/ and sign with "
            f"{resources[model.SIGNING_PROFILE]}."
        )

    async def reconcile(self, tenant: str, opt_ins: OptIns) -> list[str]:
        """Bind the repositories the active bundle opts in under each section and unbind the
        rest, then alert the administrators of each binding waiting for approval. Return a line
        per repository."""
        lines: list[str] = []
        for kind in BINDING_KINDS:
            publishing = opt_ins.get(kind, Publishing())
            kind_lines, unalerted = await asyncio.to_thread(
                self._reconcile, tenant, kind, publishing
            )
            lines.extend(kind_lines)
            if unalerted and self._slack is not None:
                await self._alert(tenant, unalerted)
        return lines

    def _alert_blocks(self, tenant: str, repository_id: str, binding: Binding) -> list[dict]:
        from services.integration.slack.messages import (
            LIMIT_ACTIONS,
            AlertContext,
            alert_buttons,
            labeled_blocks,
        )
        from services.integration.slack.tokens import alert_ref

        context = (
            AlertContext(
                tenant=tenant,
                alert=alert_ref(CI_BINDING_ALERT, repository_id),
                issued_at=int(time.time()),
                ttl_hours=int(DECISION_WINDOW.total_seconds() // 3600),
                action_key=self._action_key.encode(),
            )
            if self._action_key
            else None
        )
        lines = [
            ("Tenant", tenant),
            ("Repository", binding.repository),
            ("Repository ID", f"`{repository_id}`"),
            ("Automatic bindings", str(AUTOMATIC_BINDINGS)),
            ("Lands on", "an overflow CI role of the tenant"),
        ]
        return labeled_blocks(ALERT_TITLE, lines, alert_buttons(context, LIMIT_ACTIONS))

    async def _alert(self, tenant: str, unalerted: Mapping[str, Binding]) -> None:
        if self._slack is None:
            raise RuntimeError("the CI binding alert has no Slack client to post with")
        posted: dict[str, tuple[str, str]] = {}
        for repository_id, binding in unalerted.items():
            answer = await self._slack.post_admin(
                text=f"{ALERT_TITLE} by {tenant} for {binding.repository}",
                blocks=self._alert_blocks(tenant, repository_id, binding),
            )
            if answer is not None:
                posted[repository_id] = answer
        if posted:
            await asyncio.to_thread(self._record_posts, tenant, posted)

    def _record_posts(self, tenant: str, posted: Mapping[str, tuple[str, str]]) -> None:
        resources = self._registry.read(tenant).record.resources
        record = BindingRecord.read(resources.get(model.CI_BINDINGS), IMAGE_PUBLISHING)
        for repository_id, (ts, owner_token) in posted.items():
            binding = record.bindings.get(repository_id)
            if binding is not None:
                binding.admin_ts, binding.admin_token = ts, owner_token
        self._write(tenant, IMAGE_PUBLISHING, record)

    def _decide(self, decision: CiBindingDecision) -> tuple[CiBindingOutcome, Binding | None]:
        stored = self._registry.read(decision.tenant)
        if stored is None:
            return CiBindingOutcome(reply=f"Tenant {decision.tenant} is not onboarded."), None
        resources = stored.record.resources
        record = BindingRecord.read(resources.get(model.CI_BINDINGS), IMAGE_PUBLISHING)
        binding = record.bindings.get(decision.repository_id)
        if binding is None:
            return CiBindingOutcome(
                reply=f"Tenant {decision.tenant} has no repository {decision.repository_id} "
                "waiting for approval."
            ), None
        if binding.state != PENDING:
            return CiBindingOutcome(
                reply=f"{binding.repository} is already {binding.state} for {decision.tenant}."
            ), None
        binding.decided_by = decision.actor
        if decision.approve:
            binding.state, binding.role = BOUND, record.overflow_role()
            self._apply_roles(decision.tenant, IMAGE_PUBLISHING, record, resources)
            reply = (
                f"{binding.repository} of tenant {decision.tenant} publishes through "
                f"{record.roles[binding.role]['arn']}."
            )
        else:
            binding.state = DENIED
            reply = f"Denied {binding.repository} for tenant {decision.tenant}."
        self._write(decision.tenant, IMAGE_PUBLISHING, record)
        return CiBindingOutcome(reply=reply, applied=True), binding

    async def decide(self, decision: CiBindingDecision) -> CiBindingOutcome:
        outcome, binding = await asyncio.to_thread(self._decide, decision)
        if binding is None or self._slack is None:
            return outcome
        await self._edit_alert(decision, binding)
        await self._slack.post(decision.tenant, outcome.reply)
        return outcome

    async def _edit_alert(self, decision: CiBindingDecision, binding: Binding) -> None:
        from services.integration.slack.messages import PostState, actor_words, status_blocks
        from services.orchestration.notifications import SlackPostRef

        if self._slack is None:
            raise RuntimeError("the CI binding alert has no Slack client to edit it with")
        message_ts = decision.message_ts or binding.admin_ts
        if not message_ts:
            return
        owner_token = binding.admin_token if message_ts == binding.admin_ts else ""
        blocks = list(decision.message_blocks) or self._alert_blocks(
            decision.tenant, decision.repository_id, binding
        )
        approved = binding.state == BOUND
        await self._slack.update(
            SlackPostRef(decision.channel, message_ts, admin=True, owner_token=owner_token),
            text=f"{ALERT_TITLE}. {'Approved' if approved else 'Denied'} by "
            f"{actor_words(decision.actor)}",
            blocks=status_blocks(
                blocks,
                PostState.GRANTED if approved else PostState.DENIED,
                actor=decision.actor,
                at=datetime.now(UTC),
            ),
        )

    async def release(self, tenant: str, identifiers: Any) -> None:
        """Delete the tenant's CI roles of every section and release its repository claims, as
        its removal does."""
        records = [BindingRecord.read(identifiers, kind) for kind in BINDING_KINDS]

        def run() -> None:
            for record in records:
                for role in record.roles.values():
                    self._delete_role(role["name"])
            for repository_id in sorted({r for record in records for r in record.bindings}):
                self._release_claim(tenant, repository_id)

        await asyncio.to_thread(run)


class CiBindingActivities:
    def __init__(self, bindings: CiBindings) -> None:
        self._bindings = bindings

    def all(self) -> list[Callable[..., Any]]:
        return [self.decide]

    @activity.defn(name=DECIDE_ACTIVITY)
    async def decide(self, decision: CiBindingDecision) -> CiBindingOutcome:
        return await self._bindings.decide(decision)


@workflow.defn(name=WORKFLOW)
class CiBindingDecisionWorkflow:
    """Hold the decisions on one binding. Each Approve or Deny is a decide update, so a repeated
    click reaches the same workflow, and the first decision applies."""

    @workflow.init
    def __init__(self, ref: CiBindingRef) -> None:
        self._ref = ref
        self._applied = False

    @workflow.update(name=DECIDE_UPDATE)
    async def decide(self, decision: CiBindingDecision) -> CiBindingOutcome:
        if (decision.tenant, decision.repository_id) != (
            self._ref.tenant,
            self._ref.repository_id,
        ):
            return CiBindingOutcome(reply="The decision names another binding.")
        outcome = await workflow.execute_activity(
            DECIDE_ACTIVITY,
            decision,
            start_to_close_timeout=_STEP,
            retry_policy=_RETRY,
            result_type=CiBindingOutcome,
        )
        self._applied = self._applied or outcome.applied
        return outcome

    @workflow.run
    async def run(self, ref: CiBindingRef) -> str:
        try:
            await workflow.wait_condition(lambda: self._applied, timeout=DECISION_WINDOW)
        except TimeoutError:
            return "undecided"
        await workflow.wait_condition(workflow.all_handlers_finished)
        return "decided"


async def decide_ci_binding(
    client: Any, decision: CiBindingDecision, *, task_queue: str = TASK_QUEUE
) -> CiBindingOutcome:
    """Deliver an administrator's decision to the binding's decision workflow, starting it when
    none runs. A workflow that closed between the start and the update is started again once."""
    from temporalio.service import RPCError, RPCStatusCode

    try:
        return await _decide(client, decision, task_queue)
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
    return await _decide(client, decision, task_queue)


async def _decide(client: Any, decision: CiBindingDecision, task_queue: str) -> CiBindingOutcome:
    from temporalio.common import WorkflowIDConflictPolicy

    handle = await client.start_workflow(
        CiBindingDecisionWorkflow.run,
        CiBindingRef(decision.tenant, decision.repository_id),
        id=ci_workflow_id(decision.tenant, decision.repository_id),
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return await handle.execute_update(
        CiBindingDecisionWorkflow.decide, decision, result_type=CiBindingOutcome
    )
