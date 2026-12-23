"""A tenant's project repository CI pushes and signs the tenant's images through the tenant's CI
role, which trusts each repository the tenant's bundle opts in once the platform verifies it."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from services.integration.tenant_claims import GITHUB_REPOSITORY, Claim, ClaimStore
from services.tenant_admin import model
from services.tenant_admin.aws import AwsFacts
from services.tenant_admin.ci_bindings import (
    CiBindingActivities,
    CiBindingDecision,
    CiBindingDecisionWorkflow,
    CiBindings,
    GitHubRepository,
    ci_trust_policy,
    decide_ci_binding,
)
from services.tenant_admin.uploads import Upload, UploadActivities
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions
from tests.support import hermetic_settings
from tests.unit.test_tenant_claims import _shared_slack
from tests.unit.test_tenant_config import TICKETS
from tests.unit.test_tenant_uploads import (
    ACCOUNT,
    BUCKET,
    FACTS,
    SIGNING_PROFILE,
    FakePoster,
    FakeSecrets,
    Plane,
    _secret_arn,
    environment,  # noqa: F401
)

PROVIDER = f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"
CI_ROLE = "agentic-platform-eks-tenant-beta-ci"
OVERFLOW_ROLE = "agentic-platform-eks-tenant-beta-ci-1"
ISSUER = "token.actions.githubusercontent.com"
GITHUB_TOKEN = "ghp-beta"


def _error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeIam:
    def __init__(self) -> None:
        self.roles: dict[str, dict[str, Any]] = {}

    def get_role(self, *, RoleName):  # noqa: N803
        if RoleName not in self.roles:
            raise _error("NoSuchEntity", "GetRole")
        role = self.roles[RoleName]
        return {"Role": {"Arn": role["Arn"], "RoleName": RoleName}}

    def create_role(self, *, RoleName, AssumeRolePolicyDocument, **extra):  # noqa: N803
        arn = f"arn:aws:iam::{ACCOUNT}:role/{RoleName}"
        self.roles[RoleName] = {
            "Arn": arn,
            "Trust": json.loads(AssumeRolePolicyDocument),
            "Policies": {},
            **extra,
        }
        return {"Role": {"Arn": arn, "RoleName": RoleName}}

    def update_assume_role_policy(self, *, RoleName, PolicyDocument):  # noqa: N803
        self.roles[RoleName]["Trust"] = json.loads(PolicyDocument)

    def put_role_policy(self, *, RoleName, PolicyName, PolicyDocument):  # noqa: N803
        self.roles[RoleName]["Policies"][PolicyName] = json.loads(PolicyDocument)

    def get_paginator(self, operation: str):
        assert operation == "list_role_policies"
        return SimpleNamespace(
            paginate=lambda RoleName: [  # noqa: N803
                {"PolicyNames": list(self.roles[RoleName]["Policies"])}
            ]
        )

    def delete_role_policy(self, *, RoleName, PolicyName):  # noqa: N803
        del self.roles[RoleName]["Policies"][PolicyName]

    def delete_role(self, *, RoleName):  # noqa: N803
        del self.roles[RoleName]

    def trust(self, name: str) -> dict[str, Any]:
        return self.roles[name]["Trust"]["Statement"][0]["Condition"]


class FakeSecretsManager(FakeSecrets):
    def get_secret_value(self, *, SecretId):  # noqa: N803
        return {"SecretString": self.values[SecretId]}


class FakeGitHub:
    """GitHub as the tenant's token sees it: each owner/name it can read, with its numeric ID and
    whether the token may push."""

    def __init__(self) -> None:
        self.repositories: dict[str, GitHubRepository] = {}
        self.tokens: list[str] = []

    def add(self, full_name: str, repository_id: int, *, push: bool = True) -> None:
        self.repositories[full_name] = GitHubRepository(repository_id, full_name, push)

    def __call__(self, api_url: str, token: str, full_name: str) -> GitHubRepository | None:
        assert api_url == "https://api.github.com"
        self.tokens.append(token)
        return self.repositories.get(full_name)


class FakeAdminSlack(FakePoster):
    def __init__(self) -> None:
        super().__init__()
        self.admin_posts: list[tuple[str, list[dict[str, Any]]]] = []
        self.updates: list[tuple[Any, str]] = []

    async def post_admin(self, *, text: str, blocks: list[dict[str, Any]]):
        self.admin_posts.append((text, blocks))
        return f"17000000{len(self.admin_posts)}.0001", "owner"

    async def update(self, post: Any, *, text: str, blocks: list[dict[str, Any]], tenant=""):
        self.updates.append((post, text))
        return True


class CiPlane(Plane):
    def __init__(self, root, facts: AwsFacts = FACTS) -> None:
        super().__init__(root)
        self.iam = FakeIam()
        self.secrets = FakeSecretsManager()
        self.secrets.values[_secret_arn("github_token")] = GITHUB_TOKEN
        self.github = FakeGitHub()
        self.slack = FakeAdminSlack()
        stored = self.registry.record_resources(
            "beta", {model.SIGNING_PROFILE: SIGNING_PROFILE}, holder="seed"
        )
        self.registry.release_lease(stored, holder="seed")
        clients = {"iam": self.iam, "secretsmanager": self.secrets}
        self.ci = CiBindings(
            facts=facts,
            clients=clients.__getitem__,
            registry=self.registry,
            claims=ClaimStore(self.s3, BUCKET),
            github=self.github,
            slack=self.slack,
            action_key="platform-action-key",
        )
        self.activities = UploadActivities(
            registry=self.registry,
            settings=hermetic_settings(ticket_backend="rebar"),
            bucket=BUCKET,
            s3=self.s3,
            secrets=self.secrets,
            poster=self.slack,
            ci=self.ci,
        )

    async def activate(self, names: list[str], refs: tuple[str, ...] = ("refs/heads/main",)):
        version = self.upload("bundle.json", json.dumps(_bundle(names, refs)).encode())
        return await self.activities.import_upload(Upload("beta", "bundle.json", version))

    def marker_holders(self, repository_id: int) -> list[str]:
        claim = Claim(GITHUB_REPOSITORY, str(repository_id))
        return [key.rsplit("/", 1)[1] for key in self.s3.objects if key.startswith(claim.prefix)]


def _bundle(names: list[str], refs: tuple[str, ...]) -> dict[str, str]:
    listed = "".join(f"  {name}:\n    backend: github\n" for name in names)
    repositories = (
        "config_version: 1\ndefaults:\n  backend: local\nrepositories:\n"
        f"  svc:\n    path: ../svc\n{listed}"
    )
    github = (
        "config_version: 2\n"
        "hosts:\n"
        "  github-com:\n"
        "    api_url: https://api.github.com\n"
        "    git_base_url: https://github.com\n"
        "default:\n  host: github-com\n  owner: acme\n  token_ref: GITHUB_TOKEN\n"
        "image_publishing:\n"
        f"  refs: {json.dumps(list(refs))}\n"
        f"  repositories: {json.dumps(names)}\n"
    )
    return {
        "repositories.yaml": repositories,
        "tickets.yaml": TICKETS,
        "escalation.yaml": _shared_slack("C9"),
        "github.yaml": github,
    }


@pytest.fixture
def plane(environment, tmp_path) -> CiPlane:  # noqa: F811
    return CiPlane(tmp_path)


async def test_an_opted_in_repository_the_token_can_push_to_is_trusted_by_id_and_workflow_ref(
    plane,
) -> None:
    plane.github.add("acme/app", 1001)

    result = await plane.activate(["app"])

    assert result.activated is True, result.problem
    role = plane.iam.roles[CI_ROLE]
    [statement] = role["Trust"]["Statement"]
    assert statement["Principal"] == {"Federated": PROVIDER}
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert statement["Condition"]["StringEquals"] == {
        f"{ISSUER}:aud": "sts.amazonaws.com",
        f"{ISSUER}:repository_id": ["1001"],
    }
    assert statement["Condition"]["StringLike"] == {
        f"{ISSUER}:sub": ["repo:acme/*"],
        f"{ISSUER}:job_workflow_ref": [
            "acme/*/.github/workflows/agentic-image-publish.yml@refs/heads/main"
        ],
    }
    assert role["PermissionsBoundary"] == FACTS.boundary_policy_arn
    assert {tag["Key"]: tag["Value"] for tag in role["Tags"]} == {
        "tenant": "beta",
        "tenant-role": "ci",
    }
    statements = role["Policies"]["tenant"]["Statement"]
    allowed = {
        action
        for s in statements
        if s["Effect"] == "Allow"
        for action in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    assert allowed >= {
        "ecr:PutImage",
        "ecr:GetAuthorizationToken",
        "signer:SignPayload",
        "signer:GetSigningProfile",
    }
    assert [s["Resource"] for s in statements if "signer:SignPayload" in s["Action"]] == [
        SIGNING_PROFILE
    ]
    assert plane.github.tokens == [GITHUB_TOKEN]
    assert plane.marker_holders(1001) == ["beta"]
    assert f"acme/app publishes through arn:aws:iam::{ACCOUNT}:role/{CI_ROLE}" in result.message()
    assert f"agentic-platform/tenants/beta/ and sign with {SIGNING_PROFILE}" in result.message()


async def test_a_repository_the_token_cannot_push_to_is_refused_and_reported(plane) -> None:
    plane.github.add("acme/app", 1001)
    plane.github.add("acme/docs", 1002, push=False)

    result = await plane.activate(["app", "docs"])

    assert result.activated is True, result.problem
    assert plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == ["1001"]
    assert plane.marker_holders(1002) == []
    assert "acme/docs is refused" in result.message()
    assert "cannot push" in result.message()


async def test_a_repository_another_tenant_claims_is_refused(plane) -> None:
    plane.github.add("acme/app", 1001)
    plane.github.add("acme/shared", 1003)
    ClaimStore(plane.s3, BUCKET).create("gamma", Claim(GITHUB_REPOSITORY, "1003"))

    result = await plane.activate(["app", "shared"])

    assert plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == ["1001"]
    assert plane.marker_holders(1003) == ["gamma"]
    assert "acme/shared is refused" in result.message()
    assert "another tenant" in result.message()


async def test_the_51st_binding_waits_for_approval_and_approval_adds_it_to_an_overflow_role(
    plane,
) -> None:
    names = [f"app{index}" for index in range(51)]
    for index, name in enumerate(names):
        plane.github.add(f"acme/{name}", 2000 + index)

    result = await plane.activate(names)

    assert len(plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"]) == 50
    assert "2050" not in plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"]
    assert OVERFLOW_ROLE not in plane.iam.roles
    assert "acme/app50 waits for administrator approval" in result.message()
    [(text, blocks)] = plane.slack.admin_posts
    assert "acme/app50" in json.dumps(blocks) and "beta" in json.dumps(blocks)
    assert any(block.get("type") == "actions" for block in blocks)

    queue = f"tenant-admin-{uuid.uuid4().hex[:8]}"
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=queue,
            workflows=[CiBindingDecisionWorkflow],
            activities=CiBindingActivities(plane.ci).all(),
            workflow_runner=SandboxedWorkflowRunner(
                restrictions=SandboxRestrictions.default.with_passthrough_modules("beartype")
            ),
        ),
    ):
        outcome = await decide_ci_binding(
            env.client,
            CiBindingDecision(
                tenant="beta",
                repository_id="2050",
                approve=True,
                actor="slack:T1/UADMIN",
                actor_type="slack_admin",
            ),
            task_queue=queue,
        )

    assert outcome.applied is True, outcome.reply
    assert plane.iam.trust(OVERFLOW_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == ["2050"]
    assert plane.iam.roles[OVERFLOW_ROLE]["PermissionsBoundary"] == FACTS.boundary_policy_arn
    assert len(plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"]) == 50
    assert any(
        tenant == "beta" and f"role/{OVERFLOW_ROLE}" in text for tenant, text in plane.slack.posts
    )
    assert plane.slack.updates


def test_a_trust_policy_for_50_bindings_with_two_refs_fits_the_iam_limit() -> None:
    document = ci_trust_policy(
        PROVIDER,
        [str(1_000_000_000 + index) for index in range(50)],
        ["refs/heads/main", "refs/tags/v*"],
        owners=["a-github-organization-name-of-39-chars"],
    )

    assert len(json.dumps(document, separators=(",", ":"))) < 2048


async def test_a_repository_dropped_from_the_bundle_leaves_the_trust_and_releases_its_claim(
    plane,
) -> None:
    plane.github.add("acme/app", 1001)
    plane.github.add("acme/tool", 1004)
    await plane.activate(["app", "tool"])
    assert plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == [
        "1001",
        "1004",
    ]

    result = await plane.activate(["app"])

    assert result.activated is True, result.problem
    assert plane.iam.trust(CI_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == ["1001"]
    assert plane.marker_holders(1004) == []
    assert plane.marker_holders(1001) == ["beta"]


async def test_a_repository_on_another_github_host_refuses_the_bundle(plane) -> None:
    files = _bundle(["app"], ("refs/heads/main",))
    files["github.yaml"] = files["github.yaml"].replace(
        "https://api.github.com", "https://ghe.example.com/api/v3"
    )
    version = plane.upload("bundle.json", json.dumps(files).encode())

    result = await plane.activities.import_upload(Upload("beta", "bundle.json", version))

    assert result.activated is False
    assert "token.actions.githubusercontent.com" in result.problem
    assert CI_ROLE not in plane.iam.roles


async def test_an_oidc_provider_of_another_issuer_refuses_the_bundle(
    environment,  # noqa: F811
    tmp_path,
) -> None:
    ghes = f"arn:aws:iam::{ACCOUNT}:oidc-provider/ghe.example.com/_services/token"
    plane = CiPlane(tmp_path, AwsFacts(**{**FACTS.__dict__, "github_oidc_provider_arn": ghes}))
    plane.github.add("acme/app", 1001)

    result = await plane.activate(["app"])

    assert result.activated is False
    assert ghes in result.problem
    assert CI_ROLE not in plane.iam.roles


async def test_removing_the_tenant_deletes_its_ci_roles_and_releases_its_claims(plane) -> None:
    plane.github.add("acme/app", 1001)
    await plane.activate(["app"])
    recorded = plane.registry.read("beta").record.resources[model.CI_BINDINGS]

    await plane.ci.release("beta", recorded)

    assert CI_ROLE not in plane.iam.roles
    assert plane.marker_holders(1001) == []


# The ticket sync binding, which lets a repository's reconcile-bridge.yml write the tenant's
# folder of the platform ticket bucket

TICKET_SYNC_ROLE = "agentic-platform-eks-tenant-beta-ci-tickets"
TICKET_BUCKET_ARN = "arn:aws:s3:::agentic-platform-tickets-111111111111"
TICKET_FACTS = AwsFacts(
    **{
        **FACTS.__dict__,
        "ticket_bucket_arn": TICKET_BUCKET_ARN,
        "ticket_kms_key_arn": f"arn:aws:kms:us-east-1:{ACCOUNT}:key/tickets",
    }
)


def _ticket_sync_bundle(images: list[str], tickets: list[str]) -> dict[str, str]:
    files = _bundle(images, ("refs/heads/main",))
    files["repositories.yaml"] += "".join(
        f"  {name}:\n    backend: github\n" for name in tickets if name not in images
    )
    files["github.yaml"] += (
        f'ticket_sync:\n  refs: ["refs/heads/main"]\n  repositories: {json.dumps(tickets)}\n'
    )
    return files


async def _activate_ticket_sync(plane: CiPlane, images: list[str], tickets: list[str]) -> Any:
    version = plane.upload("bundle.json", json.dumps(_ticket_sync_bundle(images, tickets)).encode())
    return await plane.activities.import_upload(Upload("beta", "bundle.json", version))


async def test_a_ticket_sync_repository_writes_only_the_tenants_ticket_folder(
    environment,  # noqa: F811
    tmp_path,
) -> None:
    plane = CiPlane(tmp_path, TICKET_FACTS)
    plane.github.add("acme/platform", 3001)

    result = await _activate_ticket_sync(plane, [], ["platform"])

    assert result.activated is True, result.problem
    role = plane.iam.roles[TICKET_SYNC_ROLE]
    assert plane.iam.trust(TICKET_SYNC_ROLE)["StringEquals"][f"{ISSUER}:repository_id"] == ["3001"]
    assert plane.iam.trust(TICKET_SYNC_ROLE)["StringLike"][f"{ISSUER}:job_workflow_ref"] == [
        "acme/*/.github/workflows/reconcile-bridge.yml@refs/heads/main"
    ]
    assert role["PermissionsBoundary"] == FACTS.boundary_policy_arn
    assert {tag["Key"]: tag["Value"] for tag in role["Tags"]} == {
        "tenant": "beta",
        "tenant-role": "ticket-store",
    }
    folder = f"{TICKET_BUCKET_ARN}/tenants/${{aws:PrincipalTag/tenant}}/*"
    statements = role["Policies"]["tenant"]["Statement"]
    assert {s["Resource"] for s in statements if s["Sid"] != "ListTheOwnTicketFolder"} == {
        folder,
        TICKET_FACTS.ticket_kms_key_arn,
    }
    assert CI_ROLE not in plane.iam.roles
    stored = plane.registry.read("beta")
    assert stored is not None
    assert set(stored.record.resources[model.CI_BINDINGS]) == {"ticket_sync"}
    assert plane.marker_holders(3001) == ["beta"]
    assert (
        f"acme/platform writes tickets through arn:aws:iam::{ACCOUNT}:role/{TICKET_SYNC_ROLE}"
        in (result.message())
    )
    assert "s3://agentic-platform-tickets-111111111111/tenants/beta/tickets" in result.message()


async def test_a_repository_both_sections_bind_keeps_its_claim_until_neither_does(
    environment,  # noqa: F811
    tmp_path,
) -> None:
    plane = CiPlane(tmp_path, TICKET_FACTS)
    plane.github.add("acme/app", 1001)
    await _activate_ticket_sync(plane, ["app"], ["app"])
    assert {CI_ROLE, TICKET_SYNC_ROLE} <= set(plane.iam.roles)

    await _activate_ticket_sync(plane, ["app"], [])

    assert TICKET_SYNC_ROLE not in plane.iam.roles
    assert plane.marker_holders(1001) == ["beta"]
    await _activate_ticket_sync(plane, [], ["app"])
    assert CI_ROLE not in plane.iam.roles
    assert plane.marker_holders(1001) == ["beta"]

    stored = plane.registry.read("beta")
    assert stored is not None
    await plane.ci.release("beta", stored.record.resources[model.CI_BINDINGS])

    assert TICKET_SYNC_ROLE not in plane.iam.roles
    assert plane.marker_holders(1001) == []


async def test_ticket_sync_without_a_platform_ticket_bucket_refuses_the_bundle(plane) -> None:
    plane.github.add("acme/platform", 3001)

    result = await _activate_ticket_sync(plane, [], ["platform"])

    assert result.activated is False
    assert "ticket_bucket_arn" in result.problem
    assert TICKET_SYNC_ROLE not in plane.iam.roles


def _ci_only_bundle() -> dict[str, str]:
    files = _bundle([], ("refs/heads/main",))
    files["repositories.yaml"] += (
        "  agentic-development-platform:\n    ci_only: true\n    owner: navapbc\n"
    )
    files["github.yaml"] += (
        "ticket_sync:\n"
        '  refs: ["refs/heads/main", "refs/heads/v0.3.0"]\n'
        '  repositories: ["agentic-development-platform"]\n'
    )
    return files


async def test_a_ci_only_repository_binds_by_a_read_of_its_id_without_a_push_check(
    environment,  # noqa: F811
    tmp_path,
) -> None:
    plane = CiPlane(tmp_path, TICKET_FACTS)
    plane.github.add("navapbc/agentic-development-platform", 4001, push=False)

    version = plane.upload("bundle.json", json.dumps(_ci_only_bundle()).encode())
    result = await plane.activities.import_upload(Upload("beta", "bundle.json", version))

    assert result.activated is True, result.problem
    assert plane.github.tokens == [GITHUB_TOKEN]
    trust = plane.iam.trust(TICKET_SYNC_ROLE)
    assert trust["StringEquals"][f"{ISSUER}:repository_id"] == ["4001"]
    assert trust["StringLike"][f"{ISSUER}:job_workflow_ref"] == [
        "navapbc/*/.github/workflows/reconcile-bridge.yml@refs/heads/main",
        "navapbc/*/.github/workflows/reconcile-bridge.yml@refs/heads/v0.3.0",
    ]
    assert plane.marker_holders(4001) == ["beta"]
    assert "navapbc/agentic-development-platform writes tickets through" in result.message()


async def test_a_ci_only_repository_the_token_cannot_read_is_refused(
    environment,  # noqa: F811
    tmp_path,
) -> None:
    plane = CiPlane(tmp_path, TICKET_FACTS)

    version = plane.upload("bundle.json", json.dumps(_ci_only_bundle()).encode())
    result = await plane.activities.import_upload(Upload("beta", "bundle.json", version))

    assert result.activated is True, result.problem
    assert TICKET_SYNC_ROLE not in plane.iam.roles
    assert "navapbc/agentic-development-platform is refused" in result.message()
    assert "cannot read it" in result.message()
