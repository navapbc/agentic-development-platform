"""Tenant uploads reach the platform only through the tenant's upload identity, and the management
plane activates only what it validates."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError
from scripts import tenant_config as tenant_config_command
from scripts.tenant_registry import Platform, RegistryStore, State, TenantRecord
from services.integration import tenant_config
from services.tenant_admin import model
from services.tenant_admin.aws import AwsFacts
from services.tenant_admin.local import DirectoryObjects
from services.tenant_admin.upload_identity import (
    UPLOAD_IDENTITY,
    UploadAccess,
    UploadIdentityError,
    upload_identity_record,
    upload_trust_policy,
)
from services.tenant_admin.uploads import (
    UPLOAD_WORKFLOWS,
    Upload,
    UploadActivities,
    UploadConsumer,
    UploadResult,
    upload_key,
)
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions
from tests.support import hermetic_settings, write_image_policy
from tests.unit.test_tenant_claims import SHARED_APP, _directory, _shared_slack
from tests.unit.test_tenant_claims_store import FakeS3
from tests.unit.test_tenant_config import GATES, REPOSITORIES, TICKETS

BUCKET = "agentic-platform-tenant-config-abc"
BUCKET_ARN = f"arn:aws:s3:::{BUCKET}"
ACCOUNT = "111111111111"
TENANT_KEY = f"arn:aws:kms:us-east-1:{ACCOUNT}:key/beta"
SIGNING_PROFILE = (
    f"arn:aws:signer:us-east-1:{ACCOUNT}:/signing-profiles/agentic_platform_tenant_beta_1"
)
PLATFORM = Platform(
    name_prefix="agentic-platform",
    cluster_name="agentic-platform-eks",
    mcp_gateway_domain="",
    secret_store_keys=frozenset(),
    github_oidc_provider_arn="",
)
FACTS = AwsFacts(
    name_prefix="agentic-platform",
    cluster_name="agentic-platform-eks",
    cluster_arn=f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/agentic-platform-eks",
    account_id=ACCOUNT,
    partition="aws",
    region="us-east-1",
    boundary_policy_arn=f"arn:aws:iam::{ACCOUNT}:policy/agentic-platform-tenant-boundary",
    config_bucket_arn=BUCKET_ARN,
)
RECORDED = {
    model.KMS_KEY: {"arn": TENANT_KEY, "alias": "alias/agentic-platform-tenant-beta"},
    model.SIGNING_PROFILE: SIGNING_PROFILE,
}
CLIENT_ROLE = "arn:aws:iam::222222222222:role/beta-uploaders"
SAME_ACCOUNT_USER = f"arn:aws:iam::{ACCOUNT}:user/alice"
UPLOAD_ROLE = "agentic-platform-eks-tenant-beta-upload"
COMPANY_SSO_ROLE = (
    "arn:aws:iam::222222222222:role/aws-reserved/sso.amazonaws.com/"
    "AWSReservedSSO_BetaDevelopers_0123456789abcdef"
)


def _error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class VersionedS3(FakeS3):
    def __init__(self) -> None:
        super().__init__()
        self.encryption: dict[tuple[str, str], dict[str, Any]] = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, Tagging=None, **extra):  # noqa: N803
        answer = super().put_object(
            Bucket=Bucket, Key=Key, Body=Body, IfNoneMatch=IfNoneMatch, Tagging=Tagging
        )
        self.encryption[(Key, answer["VersionId"])] = extra
        return answer

    def get_object(self, *, Bucket, Key, VersionId=None):  # noqa: N803
        answer: dict[str, Any] = dict(
            super().get_object(Bucket=Bucket, Key=Key, VersionId=VersionId)
        )
        answer["ContentLength"] = len(answer["Body"].getvalue())
        return answer

    def delete_object(self, *, Bucket, Key, VersionId=None):  # noqa: N803
        if VersionId is None:
            super().delete_object(Bucket=Bucket, Key=Key)
            return
        self.writes.append(Key)
        versions = [v for v in self.objects.get(Key, []) if v["VersionId"] != VersionId]
        if versions:
            self.objects[Key] = versions
        else:
            self.objects.pop(Key, None)

    def versions(self, key: str) -> list[dict]:
        pages = self.get_paginator("list_object_versions").paginate(Bucket=BUCKET, Prefix=key)
        return [version for page in pages for version in page.get("Versions") or []]


class FakeSecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def put_secret_value(self, *, SecretId, SecretString):  # noqa: N803
        self.values[SecretId] = SecretString
        return {}


class FakePoster:
    def __init__(self) -> None:
        self.posts: list[tuple[str, str]] = []

    async def post(self, tenant: str, text: str) -> None:
        self.posts.append((tenant, text))


class FakeSqs:
    def __init__(self, bodies: list[str]) -> None:
        self.pending = [
            {"MessageId": f"m{index}", "ReceiptHandle": f"r{index}", "Body": body}
            for index, body in enumerate(bodies)
        ]
        self.deleted: list[str] = []

    def receive_message(self, **kwargs):
        messages, self.pending = self.pending, []
        return {"Messages": messages}

    def delete_message(self, *, QueueUrl, ReceiptHandle):  # noqa: N803
        self.deleted.append(ReceiptHandle)
        return {}


def _secret_arn(key: str) -> str:
    return f"arn:aws:secretsmanager:us-east-1:{ACCOUNT}:secret:agentic-platform/tenants/beta/{key}"


@pytest.fixture
def environment(tmp_path, monkeypatch) -> Iterator[Path]:
    env = _directory(tmp_path / "env", {"gates.yaml": GATES, "slack-shared-app.yaml": SHARED_APP})
    write_image_policy(env)
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(env))
    tenant_config.reset()
    yield env
    tenant_config.reset()


class Plane:
    def __init__(self, root: Path) -> None:
        self.s3 = VersionedS3()
        self.secrets = FakeSecrets()
        self.poster = FakePoster()
        self.registry = RegistryStore(DirectoryObjects(root / "registry"), "registry")
        record = TenantRecord.from_dict({"name": "beta", "description": "beta tenant"})
        self.registry.create(record, PLATFORM, holder="seed")
        arns = {key: _secret_arn(key) for key in ("github_token", "jira_api_token", "jira_pat")}
        self.registry.record_resources(
            "beta",
            {model.KMS_KEY: {"arn": TENANT_KEY}, model.SECRETS: {"arns": arns}},
            holder="seed",
        )
        self.registry.set_state("beta", holder="seed", observed=State.ACTIVE, release=True)
        self.activities = UploadActivities(
            registry=self.registry,
            settings=hermetic_settings(ticket_backend="rebar"),
            bucket=BUCKET,
            s3=self.s3,
            secrets=self.secrets,
            poster=self.poster,
        )

    def upload(self, name: str, body: bytes) -> str:
        return self.s3.put_object(
            Bucket=BUCKET,
            Key=upload_key("beta", name),
            Body=body,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=TENANT_KEY,
        )["VersionId"]

    def active_bundle(self) -> dict[str, bytes]:
        prefix = "tenants/beta/"
        return {
            key: versions[-1]["Body"]
            for key, versions in self.s3.objects.items()
            if key.startswith(prefix) and "/" not in key[len(prefix) :]
        }


def _event(key: str, version: str, bucket: str = BUCKET) -> str:
    return json.dumps(
        {
            "source": "aws.s3",
            "detail-type": "Object Created",
            "detail": {
                "bucket": {"name": bucket},
                "object": {"key": key, "version-id": version, "size": 10},
            },
        }
    )


async def _process(plane: Plane, *events: str) -> list[Any]:
    queue = f"tenant-admin-{uuid.uuid4().hex[:8]}"
    sqs = FakeSqs(list(events))
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=queue,
            workflows=list(UPLOAD_WORKFLOWS),
            activities=plane.activities.all(),
            workflow_runner=SandboxedWorkflowRunner(
                restrictions=SandboxRestrictions.default.with_passthrough_modules("beartype")
            ),
        ),
    ):
        consumer = UploadConsumer(
            sqs=sqs, queue_url="queue", temporal=env.client, bucket=BUCKET, task_queue=queue
        )
        started = await consumer.receive()
        results = [
            await env.client.get_workflow_handle(i, result_type=UploadResult).result()
            for i in started
        ]
    assert sqs.deleted == [f"r{index}" for index in range(len(events))]
    return results


def _bundle_json(files: dict[str, str]) -> bytes:
    return json.dumps(files).encode()


VALID_BUNDLE = {
    "repositories.yaml": REPOSITORIES,
    "tickets.yaml": TICKETS,
    "escalation.yaml": _shared_slack("C9"),
}


async def test_an_uploaded_secrets_file_writes_each_key_to_the_tenant_path_and_deletes_it(
    environment, tmp_path
) -> None:
    plane = Plane(tmp_path)
    key = upload_key("beta", "secrets.env")
    version = plane.upload("secrets.env", b"GITHUB_TOKEN=ghp-one\nJIRA_API_TOKEN=jira-two\n")

    [result] = await _process(plane, _event(key, version))

    assert plane.secrets.values == {
        _secret_arn("github_token"): "ghp-one",
        _secret_arn("jira_api_token"): "jira-two",
    }
    assert result.imported == ["GITHUB_TOKEN", "JIRA_API_TOKEN"]
    assert plane.s3.versions(key) == []
    [(tenant, text)] = plane.poster.posts
    assert tenant == "beta" and "GITHUB_TOKEN" in text and "ghp-one" not in text


async def test_a_platform_credential_in_the_secrets_file_is_refused_by_name_and_the_rest_imported(
    environment, tmp_path
) -> None:
    plane = Plane(tmp_path)
    key = upload_key("beta", "secrets.env")
    version = plane.upload("secrets.env", b"LITELLM_MASTER_KEY=sk-platform\nGITHUB_TOKEN=ghp-one\n")

    [result] = await _process(plane, _event(key, version))

    assert plane.secrets.values == {_secret_arn("github_token"): "ghp-one"}
    assert result.refused == ["LITELLM_MASTER_KEY"]
    [(_, text)] = plane.poster.posts
    assert "LITELLM_MASTER_KEY" in text and "sk-platform" not in text
    assert plane.s3.versions(key) == []


async def test_an_uploaded_secrets_file_fills_the_webhook_signing_secrets_onboarding_created(
    environment, tmp_path
) -> None:
    plane = Plane(tmp_path)
    hooks = {key: _secret_arn(key) for key in ("github_webhook_secret", "jira_webhook_secret")}
    plane.registry.record_resources("beta", {model.WEBHOOK_SECRETS: {"arns": hooks}}, holder="seed")
    key = upload_key("beta", "secrets.env")
    version = plane.upload(
        "secrets.env", b"GITHUB_WEBHOOK_SECRET=gh-hook\nJIRA_WEBHOOK_SECRET=jira-hook\n"
    )

    [result] = await _process(plane, _event(key, version))

    assert plane.secrets.values == {
        hooks["github_webhook_secret"]: "gh-hook",
        hooks["jira_webhook_secret"]: "jira-hook",
    }
    assert result.imported == ["GITHUB_WEBHOOK_SECRET", "JIRA_WEBHOOK_SECRET"]
    assert result.refused == []


async def test_a_bundle_failing_validation_leaves_the_active_bundle_unchanged_and_posts_it(
    environment, tmp_path
) -> None:
    plane = Plane(tmp_path)
    plane.s3.put_object(
        Bucket=BUCKET, Key="tenants/beta/repositories.yaml", Body=REPOSITORIES.encode()
    )
    before = plane.active_bundle()
    key = upload_key("beta", "bundle.json")
    version = plane.upload(
        "bundle.json", _bundle_json({**VALID_BUNDLE, "repositories.yaml": "repositories: ["})
    )

    [result] = await _process(plane, _event(key, version))

    assert result.activated is False and result.problem
    assert plane.active_bundle() == before
    [(tenant, text)] = plane.poster.posts
    assert tenant == "beta" and "refused" in text and "unchanged" in text
    assert plane.s3.versions(key) == []


async def test_a_valid_bundle_becomes_the_active_bundle(environment, tmp_path) -> None:
    plane = Plane(tmp_path)
    key = upload_key("beta", "bundle.json")
    version = plane.upload("bundle.json", _bundle_json(VALID_BUNDLE))

    [result] = await _process(plane, _event(key, version))

    assert result.activated is True, result.problem
    assert {name: body.decode() for name, body in plane.active_bundle().items()} == {
        f"tenants/beta/{name}": text for name, text in VALID_BUNDLE.items()
    }
    assert plane.s3.versions(key) == []


async def test_the_active_bundle_is_encrypted_with_the_tenant_key(environment, tmp_path) -> None:
    plane = Plane(tmp_path)
    key = upload_key("beta", "bundle.json")
    version = plane.upload("bundle.json", _bundle_json(VALID_BUNDLE))

    [result] = await _process(plane, _event(key, version))

    assert result.activated is True, result.problem
    written = {
        name: plane.s3.encryption[(name, versions[-1]["VersionId"])]
        for name, versions in plane.s3.objects.items()
        if name in plane.active_bundle()
    }
    assert set(written) == {f"tenants/beta/{name}" for name in VALID_BUNDLE}
    assert all(
        extra == {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": TENANT_KEY}
        for extra in written.values()
    )


async def test_a_syncing_tickets_file_activates_naming_the_tenants_platform_ticket_folder(
    environment, tmp_path
) -> None:
    examples = Path(__file__).resolve().parents[2] / "config" / "local"
    isolation = (examples / "tickets_isolation.yaml.example").read_text()
    (environment / "tickets_isolation.yaml").write_text(isolation)
    plane = Plane(tmp_path)
    roles = f"arn:aws:iam::{ACCOUNT}:role/agentic-platform-eks-tenant-beta-tickets"
    store = {
        "bucket": "agentic-platform-tickets-111111111111",
        "prefix": "tenants/beta/tickets",
        "reader_role_arn": f"{roles}-reader",
        "writer_role_arn": f"{roles}-writer",
    }
    stored = plane.registry.record_resources("beta", {model.TICKET_STORE: store}, holder="seed")
    plane.registry.release_lease(stored, holder="seed")
    syncing = TICKETS + (
        "store:\n  bucket: gamma-tickets\n  prefix: tenants/gamma/tickets\n"
        "  reader_profile: elsewhere\n"
        f"roles:\n  read_only: arn:aws:iam::{ACCOUNT}:role/gamma-reader\n"
        f"  write: arn:aws:iam::{ACCOUNT}:role/gamma-writer\n"
        "provenance:\n  require_actor: true\n  require_run_id: true\n"
    )

    activated = []
    for tickets in (syncing, TICKETS):
        version = plane.upload(
            "bundle.json", _bundle_json({**VALID_BUNDLE, "tickets.yaml": tickets})
        )
        result = await plane.activities.import_upload(Upload("beta", "bundle.json", version))
        assert result.activated is True, result.problem
        activated.append(plane.active_bundle()["tenants/beta/tickets.yaml"].decode())

    active = yaml.safe_load(activated[0])
    assert active["store"] == {
        "bucket": "agentic-platform-tickets-111111111111",
        "prefix": "tenants/beta/tickets",
        "reader_profile": "rebar-tickets-reader",
        "writer_profile": "rebar-tickets-writer",
    }
    assert active["roles"] == {"read_only": f"{roles}-reader", "write": f"{roles}-writer"}
    assert active["backend"] == yaml.safe_load(TICKETS)["backend"]
    assert activated[1] == TICKETS


async def test_an_event_outside_the_upload_prefix_starts_nothing(environment, tmp_path) -> None:
    plane = Plane(tmp_path)

    results = await _process(
        plane,
        _event("tenants/beta/repositories.yaml", "v1"),
        _event(upload_key("beta", "secrets.env"), "v1", bucket="another-bucket"),
    )

    assert results == [] and plane.poster.posts == []


# Upload identities


class FakeIam:
    def __init__(self) -> None:
        self.roles: dict[str, dict[str, Any]] = {}
        self.policies: dict[tuple[str, str], str] = {}

    def get_role(self, *, RoleName):  # noqa: N803
        if RoleName not in self.roles:
            raise _error("NoSuchEntity", "GetRole")
        return {"Role": self.roles[RoleName]}

    def create_role(self, **role):
        role["Arn"] = f"arn:aws:iam::{ACCOUNT}:role/{role['RoleName']}"
        self.roles[role["RoleName"]] = role
        return {"Role": role}

    def put_role_policy(self, *, RoleName, PolicyName, PolicyDocument):  # noqa: N803
        self.policies[(RoleName, PolicyName)] = PolicyDocument


def _identity(*principals: str, sources: tuple[str, ...] = (), mode: str = "trusted_principals"):
    return model.UploadIdentity(mode=mode, principal_arns=principals, source_identities=sources)


async def _create(identity: model.UploadIdentity) -> tuple[FakeIam, dict[str, Any]]:
    iam = FakeIam()
    recorded = {**RECORDED, UPLOAD_IDENTITY: upload_identity_record(identity)}
    await UploadAccess(FACTS, lambda service: iam).ensure("beta", recorded)
    return iam, iam.roles[UPLOAD_ROLE]


async def test_a_same_account_user_is_trusted_by_its_arn_without_a_source_identity() -> None:
    _, role = await _create(_identity(SAME_ACCOUNT_USER))

    assert json.loads(role["AssumeRolePolicyDocument"])["Statement"] == [
        {
            "Sid": "PrincipalsOfThePlatformAccount",
            "Effect": "Allow",
            "Principal": {"AWS": [SAME_ACCOUNT_USER]},
            "Action": "sts:AssumeRole",
        }
    ]
    assert role["PermissionsBoundary"] == FACTS.boundary_policy_arn
    assert {tag["Key"]: tag["Value"] for tag in role["Tags"]} == {
        "tenant": "beta",
        "tenant-role": "upload",
    }


async def test_an_other_account_role_must_set_one_of_the_source_identities() -> None:
    _, role = await _create(_identity(CLIENT_ROLE, sources=("alice", "bob")))

    trust = role["AssumeRolePolicyDocument"]
    assert json.loads(trust)["Statement"] == [
        {
            "Sid": "PrincipalsOfOtherAccounts",
            "Effect": "Allow",
            "Principal": {"AWS": [CLIENT_ROLE]},
            "Action": ["sts:AssumeRole", "sts:SetSourceIdentity"],
            "Condition": {"StringEquals": {"sts:SourceIdentity": ["alice", "bob"]}},
        }
    ]
    assert len(trust) <= 2048


async def test_onboarding_an_other_account_role_without_source_identities_is_refused() -> None:
    with pytest.raises(ApplicationError, match="source identities") as refused:
        await _create(_identity(CLIENT_ROLE))

    assert refused.value.non_retryable and refused.value.type == model.REFUSED


def _statements(document: str) -> list[dict[str, Any]]:
    return json.loads(document)["Statement"]


def _actions(statement: dict[str, Any]) -> list[str]:
    action = statement["Action"]
    return [action] if isinstance(action, str) else action


async def test_the_upload_role_writes_only_its_uploads_and_reads_no_bundle() -> None:
    iam, _ = await _create(_identity(SAME_ACCOUNT_USER))
    statements = _statements(iam.policies[(UPLOAD_ROLE, "tenant")])

    granted = {action for s in statements if s["Effect"] == "Allow" for action in _actions(s)}
    assert not [a for a in granted if a.startswith(("s3:Get", "s3:List", "s3:Delete"))]
    assert not [a for a in granted if a.startswith(("kms:Decrypt", "secretsmanager:"))]
    s3_resources = [
        s["Resource"] for s in statements if any(a.startswith("s3:") for a in _actions(s))
    ]
    assert s3_resources and set(s3_resources) == {f"{BUCKET_ARN}/tenants/beta/uploads/*"}
    put = next(s for s in statements if "s3:PutObject" in _actions(s))
    assert put["Condition"]["StringEquals"] == {
        "s3:x-amz-server-side-encryption": "aws:kms",
        "s3:x-amz-server-side-encryption-aws-kms-key-id": TENANT_KEY,
    }
    assert next(s for s in statements if "signer:SignPayload" in _actions(s))["Resource"] == (
        SIGNING_PROFILE
    )
    assert next(s for s in statements if "ecr:PutImage" in _actions(s))["Resource"] == (
        f"arn:aws:ecr:us-east-1:{ACCOUNT}:repository/agentic-platform/tenants/beta/*"
    )


@pytest.mark.parametrize(
    ("identity", "reason"),
    [
        (_identity("*"), "wildcard"),
        (_identity("arn:aws:iam::222222222222:role/uploaders-*", sources=("alice",)), "wildcard"),
        (_identity(CLIENT_ROLE, sources=("*",)), "wildcard"),
        (_identity("arn:aws:iam::222222222222:root", sources=("alice",)), "account root"),
        (_identity(f"arn:aws:iam::{ACCOUNT}:root"), "account root"),
        (_identity(COMPANY_SSO_ROLE, sources=("alice",)), "Identity Center"),
        (_identity("arn:aws:iam::222222222222:user/alice", sources=("alice",)), "another account"),
        (_identity(f"arn:aws:iam::{ACCOUNT}:role/agentic-platform-eks-tenant-admin"), "platform"),
        (_identity(f"arn:aws:iam::{ACCOUNT}:oidc-provider/idp.beta.example"), "role or user"),
        (_identity(f"arn:aws:iam::{ACCOUNT}:saml-provider/Corp"), "role or user"),
        (
            _identity(
                *(f"arn:aws:iam::222222222222:role/uploader-{n:03d}" for n in range(50)),
                sources=("alice",),
            ),
            "2048",
        ),
        (_identity(SAME_ACCOUNT_USER, mode="identity_center"), "mode"),
        (_identity(), "no principal"),
    ],
)
def test_onboarding_refuses_upload_identities_that_admit_more_than_named_people(
    identity: model.UploadIdentity, reason: str
) -> None:
    with pytest.raises(UploadIdentityError, match=reason):
        upload_trust_policy(identity, name_prefix="agentic-platform", account_id=ACCOUNT)


# The upload command


class FakeSts:
    def __init__(self, caller: str) -> None:
        self.caller = caller
        self.assumed: list[dict[str, Any]] = []

    def get_caller_identity(self):
        return {"Arn": self.caller}

    def assume_role(self, **request):
        self.assumed.append(request)
        return {
            "Credentials": {
                "AccessKeyId": "AKIAUPLOAD",
                "SecretAccessKey": "secret",
                "SessionToken": "token",
            }
        }


class FakeSession:
    def __init__(self, s3: VersionedS3, sts: FakeSts, **credentials) -> None:
        self.s3 = s3
        self.sts = sts
        self.credentials = credentials

    def client(self, service: str, region_name: str | None = None):
        return self.s3 if service == "s3" else self.sts


@pytest.fixture
def sessions(monkeypatch) -> list[FakeSession]:
    import boto3

    made: list[FakeSession] = []
    s3 = VersionedS3()
    sts = FakeSts("arn:aws:sts::222222222222:assumed-role/beta-uploaders/alice@beta.example")

    def session(**kwargs):
        made.append(FakeSession(s3, sts, **kwargs))
        return made[-1]

    monkeypatch.setattr(boto3, "Session", session)
    return made


UPLOAD_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{UPLOAD_ROLE}"


def _upload_args(tmp_path: Path, *extra: str) -> list[str]:
    bundle = _directory(tmp_path / "beta", VALID_BUNDLE)
    secrets = tmp_path / "beta.secrets.env"
    secrets.write_text("GITHUB_TOKEN=ghp-one\n")
    return [
        "upload",
        "--tenant",
        "beta",
        "--dir",
        str(bundle),
        "--secrets",
        str(secrets),
        "--bucket",
        BUCKET,
        "--kms-key-arn",
        TENANT_KEY,
        "--role-arn",
        UPLOAD_ROLE_ARN,
        *extra,
    ]


def test_the_upload_command_assumes_the_upload_role_with_the_callers_source_identity(
    environment, tmp_path, sessions
) -> None:
    assert tenant_config_command.main(_upload_args(tmp_path)) == 0

    caller, upload = sessions
    [assumed] = caller.sts.assumed
    assert assumed["RoleArn"] == UPLOAD_ROLE_ARN
    assert assumed["SourceIdentity"] == "alice@beta.example"
    assert upload.credentials == {
        "aws_access_key_id": "AKIAUPLOAD",
        "aws_secret_access_key": "secret",
        "aws_session_token": "token",
    }
    s3 = upload.s3
    for name in ("bundle.json", "secrets.env"):
        key = upload_key("beta", name)
        [(_, version)] = [k for k in s3.encryption if k[0] == key]
        assert s3.encryption[(key, version)] == {
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": TENANT_KEY,
        }
        assert s3.objects[key][-1]["Tagging"] == "tenant-upload=1"
    assert json.loads(s3.body(upload_key("beta", "bundle.json"))) == VALID_BUNDLE


def test_the_upload_command_passes_the_named_source_identity(
    environment, tmp_path, sessions
) -> None:
    args = _upload_args(tmp_path, "--source-identity", "bob")

    assert tenant_config_command.main(args) == 0

    assert sessions[0].sts.assumed[0]["SourceIdentity"] == "bob"


def test_the_upload_command_refuses_a_secrets_file_naming_another_key_before_any_upload(
    environment, tmp_path, sessions
) -> None:
    args = _upload_args(tmp_path)
    secrets = Path(args[args.index("--secrets") + 1])
    secrets.write_text("GITHUB_WEBHOOK_SECRET=gh-hook\nLITELLM_MASTER_KEY=sk-platform\n")

    with pytest.raises(SystemExit, match="LITELLM_MASTER_KEY") as refused:
        tenant_config_command.main(args)

    assert "sk-platform" not in str(refused.value)
    assert sessions == []


def test_the_upload_command_without_a_bucket_uploads_nothing_in_the_local_stack(
    environment, tmp_path, sessions, capsys
) -> None:
    args = _upload_args(tmp_path)
    args[args.index("--bucket") + 1] = ""

    assert tenant_config_command.main(args) == 0

    assert sessions == []
    assert "config/local/tenants/beta" in capsys.readouterr().out


# The upload result post


async def test_an_upload_result_posts_to_the_tenants_channel_through_the_management_listener():
    import httpx
    from services.slack_poster import MESSAGES_PATH
    from services.tenant_admin.slack import ManagementSlack

    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "ts": "1.1"})

    slack = ManagementSlack(
        "https://slack-poster.internal:8161",
        lambda: "management-token",
        client=httpx.Client(transport=httpx.MockTransport(answer)),
    )

    await UploadActivities(
        registry=None, settings=None, bucket=BUCKET, s3=None, secrets=None, poster=slack
    ).post_upload_result(UploadResult("beta", "secrets.env", imported=["GITHUB_TOKEN"]))

    [request] = sent
    assert request.url == f"https://slack-poster.internal:8161{MESSAGES_PATH}"
    assert request.headers["Authorization"] == "Bearer management-token"
    assert json.loads(request.content) == {
        "text": "The secrets.env uploaded for tenant beta set GITHUB_TOKEN.",
        "tenant": "beta",
    }
