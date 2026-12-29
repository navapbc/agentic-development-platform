"""The management plane's tenant lifecycle workflows, run against in-memory resources."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts.tenant_registry import Platform, RegistryStore, State, TenantRecord, deploy_input
from services.orchestration.suspension import TenantRunState
from services.tenant_admin import model
from services.tenant_admin.activities import LifecycleAudit, TenantAdminActivities
from services.tenant_admin.administrators import (
    REGISTRY_KEY,
    AdministratorActivities,
    AdministratorRegistry,
)
from services.tenant_admin.aws import (
    PLATFORM_READERS_SID,
    REVIEW_PUBLIC_KEY,
    AwsBackends,
    AwsFacts,
    alert_addresses,
    review_public_key,
)
from services.tenant_admin.local import DirectoryObjects
from services.tenant_admin.requests import approve, request_operation, settings_update
from services.tenant_admin.upload_identity import UPLOAD_IDENTITY
from services.tenant_admin.workflows import (
    ONBOARD_LATER_RESOURCES_PATCH,
    ONBOARD_TICKET_FOLDER_PATCH,
    PURGE_LATER_RESOURCES_PATCH,
    PURGE_TICKET_FOLDER_PATCH,
    REMOVE_LATER_RESOURCES_PATCH,
    WORKFLOWS,
    TenantBreakLeaseWorkflow,
    TenantDisableWorkflow,
    TenantOnboardWorkflow,
    TenantPurgeWorkflow,
    TenantRemoveWorkflow,
    TenantUpdateWorkflow,
)
from temporalio.client import (
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

PLATFORM = Platform(
    name_prefix="agentic-platform",
    cluster_name="agentic-platform-eks",
    mcp_gateway_domain="",
    secret_store_keys=frozenset(),
    github_oidc_provider_arn="",
)
RESOURCE_NAMES = (
    *model.ONBOARD_RESOURCES,
    *model.LATER_ONBOARD_RESOURCES,
    *model.TICKET_FOLDER_RESOURCES,
    *model.ALERT_TOPIC_RESOURCES,
)
HISTORIES = Path(__file__).resolve().parents[1] / "fixtures" / "tenant_admin"
SANDBOX = SandboxedWorkflowRunner(
    restrictions=SandboxRestrictions.default.with_passthrough_modules("beartype")
)
ACCOUNT = "111111111111"
UPLOADER = f"arn:aws:iam::{ACCOUNT}:user/alice"
UPLOAD_IDENTITY_OF_ALICE = model.UploadIdentity(principal_arns=(UPLOADER,))
ALICE_ARN = "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin_0/alice"
ADMINISTRATORS = {
    "administrators": [
        {"id": "alice", "slack_user_ids": ["U0ALICE"], "principal_arns": [ALICE_ARN]},
        {"id": "bob", "slack_user_ids": ["U0BOB"]},
    ]
}


class FakeResource:
    def __init__(self, name: str, log: list[tuple[str, str]]) -> None:
        self.name = name
        self.log = log
        self.created = 0
        self.released = 0

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        self.created += 1
        self.log.append(("create", self.name))
        return {"id": f"{self.name}-{tenant}"}

    async def release(self, tenant: str, identifiers: Any) -> None:
        self.released += 1
        self.log.append(("release", self.name))

    async def set_blocked(self, tenant: str, blocked: bool, identifiers: Any) -> None:
        self.log.append(("block" if blocked else "unblock", self.name))

    async def refresh_policy(self, tenant: str, identifiers: Any) -> None:
        self.log.append(("refresh", self.name))

    async def sync_subscriptions(
        self, tenant: str, identifiers: Any, addresses: list[str]
    ) -> dict[str, list[str]]:
        self.log.append(("subscribe", ",".join(addresses)))
        return {"subscribed": addresses, "unsubscribed": []}


class FakeOperations:
    def __init__(self, log: list[tuple[str, str]], pollers: list[int] | None = None) -> None:
        self.log = log
        self.pollers = list(pollers if pollers is not None else [1])
        self.audits: list[LifecycleAudit] = []

    async def rollout(self, tenant: str) -> None:
        self.log.append(("rollout", tenant))

    async def teardown(self, tenant: str) -> None:
        self.log.append(("teardown", tenant))

    async def workflow_pollers(self, tenant: str) -> int:
        count = self.pollers.pop(0) if len(self.pollers) > 1 else self.pollers[0]
        self.log.append(("pollers", str(count)))
        return count

    async def apply_team_limits(self, tenant: str) -> None:
        self.log.append(("team-limits", tenant))

    async def pause_schedules(self, tenant: str, actor: str) -> None:
        self.log.append(("pause-schedules", tenant))

    async def resume_schedules(self, tenant: str, actor: str) -> None:
        self.log.append(("resume-schedules", tenant))

    async def signal_runs(self, tenant: str, state: TenantRunState) -> None:
        self.log.append(("signal", state.value))

    async def terminate_runs(self, tenant: str, actor: str) -> None:
        self.log.append(("terminate", tenant))

    async def revoke_service_key(self, tenant: str) -> None:
        self.log.append(("revoke-service-key", tenant))

    async def purge_data(self, tenant: str) -> None:
        self.log.append(("purge-data", tenant))

    async def audit(self, event: LifecycleAudit) -> None:
        self.audits.append(event)


class Plane:
    def __init__(
        self,
        root: Path,
        *,
        approvers: int = 2,
        pollers: list[int] | None = None,
        platform: Platform = PLATFORM,
    ):
        self.log: list[tuple[str, str]] = []
        objects = DirectoryObjects(root)
        objects.put_object(
            Bucket="registry", Key=REGISTRY_KEY, Body=json.dumps(ADMINISTRATORS).encode()
        )
        self.registry = RegistryStore(objects, "registry")
        self.administrators = AdministratorActivities(AdministratorRegistry(objects, "registry"))
        self.resources = {name: FakeResource(name, self.log) for name in RESOURCE_NAMES}
        self.operations = FakeOperations(self.log, pollers)
        self.activities = TenantAdminActivities(
            registry=self.registry,
            platform=platform,
            account_id=ACCOUNT,
            backends=self.resources,
            operations=self.operations,
            approvers=approvers,
            poll_interval=0.0,
            poller_timeout=0.05,
        )

    def seed(
        self,
        tenant: str,
        observed: State = State.ACTIVE,
        without: tuple[str, ...] = (),
        **states: State,
    ) -> None:
        record = TenantRecord.from_dict({"name": tenant, "description": f"{tenant} tenant"})
        self.registry.create(record, PLATFORM, holder="seed")
        self.registry.record_resources(
            tenant,
            {name: {"id": f"{name}-{tenant}"} for name in RESOURCE_NAMES if name not in without},
            holder="seed",
        )
        self.registry.set_state(tenant, holder="seed", observed=observed, release=True, **states)

    def state(self, tenant: str) -> TenantRecord:
        stored = self.registry.read(tenant)
        assert stored is not None
        return stored.record


def _worker(env: WorkflowEnvironment, plane: Plane, task_queue: str) -> Worker:
    return Worker(
        env.client,
        task_queue=task_queue,
        workflows=list(WORKFLOWS),
        activities=[*plane.activities.all(), *plane.administrators.all()],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules("beartype")
        ),
    )


async def _approvals(handle: WorkflowHandle, required: int, approvers: list[str]) -> None:
    for _ in range(200):
        state = await handle.query(TenantRemoveWorkflow.approval_state)
        if state.required == required and state.approvers == approvers:
            return
    raise AssertionError(f"the workflow never reported {approvers} of {required} approvals")


def _failure_messages(error: BaseException | None) -> str:
    messages = []
    while error is not None:
        messages.append(str(error))
        error = error.__cause__
    return " ".join(messages)


@pytest.fixture
def queue() -> str:
    return f"tenant-admin-{uuid.uuid4().hex[:8]}"


async def test_onboarding_creates_each_resource_once_and_a_rerun_creates_nothing_new(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    request = model.OnboardRequest(
        tenant="gamma",
        actor="U0ALICE",
        description="gamma tenant",
        upload_identity=UPLOAD_IDENTITY_OF_ALICE,
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        first = await (
            await request_operation(env.client, TenantOnboardWorkflow, request, task_queue=queue)
        ).result()
        second = await (
            await request_operation(env.client, TenantOnboardWorkflow, request, task_queue=queue)
        ).result()

    record = plane.state("gamma")
    assert first.state == second.state == State.ACTIVE.value
    assert {name: resource.created for name, resource in plane.resources.items()} == {
        name: 1 for name in RESOURCE_NAMES
    }
    assert {name: record.resources[name] for name in RESOURCE_NAMES} == {
        name: {"id": f"{name}-gamma"} for name in RESOURCE_NAMES
    }
    assert record.observed_state is State.ACTIVE and record.lease is None
    assert record.resources[UPLOAD_IDENTITY] == {
        "mode": "trusted_principals",
        "principal_arns": [UPLOADER],
        "source_identities": [],
    }


async def test_onboarding_records_the_settings_the_first_upload_validates_against(
    tmp_path: Path,
) -> None:
    plane = Plane(tmp_path)

    await plane.activities.begin_operation(
        model.BeginRequest(
            tenant="gamma",
            holder="tenant-gamma-onboard",
            operation=model.ONBOARD,
            upload_identity=UPLOAD_IDENTITY_OF_ALICE,
            settings={"TICKET_BACKEND": "rebar"},
        )
    )

    assert plane.state("gamma").settings == {"TICKET_BACKEND": "rebar"}


@pytest.mark.parametrize("recorded", [False, True], ids=["new", "recorded-without-host"])
async def test_onboarding_names_the_gateway_host_under_the_platform_domain(
    tmp_path: Path, recorded: bool
) -> None:
    platform = replace(PLATFORM, mcp_gateway_domain="mcp.example.internal")
    plane = Plane(tmp_path, platform=platform)
    holder = "tenant-gamma-onboard"
    if recorded:
        record = TenantRecord.from_dict({"name": "gamma", "description": "gamma tenant"})
        plane.registry.create(record, platform, holder=holder)

    await plane.activities.begin_operation(
        model.BeginRequest(
            tenant="gamma",
            holder=holder,
            operation=model.ONBOARD,
            upload_identity=UPLOAD_IDENTITY_OF_ALICE,
        )
    )

    assert plane.state("gamma").mcp_gateway_host == "mcp-gamma.mcp.example.internal"


@pytest.mark.parametrize(
    ("identity", "reason"),
    [
        (None, "names no upload identity"),
        (
            model.UploadIdentity(principal_arns=("arn:aws:iam::222222222222:role/uploaders",)),
            "source identities",
        ),
    ],
    ids=["no-identity", "other-account-without-source-identities"],
)
async def test_onboarding_refuses_an_upload_identity_before_creating_anything(
    tmp_path: Path, queue: str, identity: model.UploadIdentity | None, reason: str
) -> None:
    plane = Plane(tmp_path)
    request = model.OnboardRequest(tenant="gamma", actor="U0ALICE", upload_identity=identity)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client, TenantOnboardWorkflow, request, task_queue=queue
        )
        with pytest.raises(WorkflowFailureError) as failed:
            await handle.result()

    assert reason in _failure_messages(failed.value)
    assert plane.log == []
    assert plane.registry.read("gamma") is None


async def test_a_rerun_of_onboarding_never_records_another_identity_than_its_upload_role_trusts(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    first = model.OnboardRequest(
        tenant="gamma", actor="U0ALICE", upload_identity=UPLOAD_IDENTITY_OF_ALICE
    )
    other = model.OnboardRequest(
        tenant="gamma",
        actor="U0ALICE",
        upload_identity=model.UploadIdentity(principal_arns=(f"arn:aws:iam::{ACCOUNT}:user/bob",)),
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        await (
            await request_operation(env.client, TenantOnboardWorkflow, first, task_queue=queue)
        ).result()
        handle = await request_operation(env.client, TenantOnboardWorkflow, other, task_queue=queue)
        with pytest.raises(WorkflowFailureError) as failed:
            await handle.result()

    assert "another upload identity" in _failure_messages(failed.value)
    assert plane.state("gamma").resources[UPLOAD_IDENTITY]["principal_arns"] == [UPLOADER]


async def test_onboarding_reports_success_only_after_a_workflow_poller_appears(
    tmp_path: Path, queue: str
) -> None:
    waits = Plane(tmp_path / "waits", pollers=[0, 0, 1])
    never = Plane(tmp_path / "never", pollers=[0])
    request = model.OnboardRequest(
        tenant="gamma", actor="U0ALICE", upload_identity=UPLOAD_IDENTITY_OF_ALICE
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with _worker(env, waits, queue):
            outcome = await (
                await request_operation(
                    env.client, TenantOnboardWorkflow, request, task_queue=queue
                )
            ).result()
        other = f"{queue}-never"
        async with _worker(env, never, other):
            handle = await request_operation(
                env.client, TenantOnboardWorkflow, request, task_queue=other
            )
            with pytest.raises(WorkflowFailureError):
                await handle.result()

    checks = [entry for entry in waits.log if entry[0] == "pollers"]
    assert checks == [("pollers", "0"), ("pollers", "0"), ("pollers", "1")]
    assert outcome.state == State.ACTIVE.value
    assert [audit.operation for audit in waits.operations.audits] == ["onboard"]
    assert never.state("gamma").observed_state is State.PROVISIONING
    assert never.operations.audits == []


async def test_disable_blocks_the_team_role_and_namespace_before_any_signal(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    plane.seed("beta")
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        outcome = await (
            await request_operation(
                env.client,
                TenantDisableWorkflow,
                model.TenantRequest(tenant="beta", actor="U0ALICE"),
                task_queue=queue,
            )
        ).result()

    blocks = [plane.log.index(("block", name)) for name in model.ACCESS_RESOURCES]
    signal = plane.log.index(("signal", TenantRunState.DISABLED.value))
    assert max(blocks) < signal
    assert {name for kind, name in plane.log if kind == "block"} == {
        model.MODEL_TEAM,
        model.DATABASE_ROLE,
        model.TEMPORAL_NAMESPACE,
    }
    assert outcome.state == State.DISABLED.value
    assert plane.state("beta").desired_state is State.DISABLED


async def test_removal_with_one_approval_waits_and_a_second_administrator_releases_it(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path, approvers=2)
    plane.seed("beta")
    request = model.TenantRequest(tenant="beta", actor="U0ALICE")
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client,
            TenantRemoveWorkflow,
            request,
            approval=model.Approval(administrator="", principal="slack:T1/U0ALICE"),
            task_queue=queue,
        )
        await _approvals(handle, 2, ["alice"])
        waiting = (await handle.describe()).status
        removed_while_waiting = [entry for entry in plane.log if entry[0] == "release"]

        await approve(
            env.client,
            "remove",
            "beta",
            model.Approval(administrator="", principal="slack:T1/U0BOB"),
        )
        outcome = await handle.result()

    assert waiting is WorkflowExecutionStatus.RUNNING
    assert removed_while_waiting == []
    assert plane.state("beta").observed_state is State.REMOVED
    assert outcome.approvers == ["alice", "bob"] and outcome.required == 2
    (audit,) = plane.operations.audits
    assert audit.operation == "remove"
    assert audit.approvers == ["alice", "bob"] and audit.required == 2


async def test_a_broken_lease_lets_an_update_begin_and_is_audited(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    record = TenantRecord.from_dict({"name": "gamma", "description": "gamma tenant"})
    plane.registry.create(record, PLATFORM, holder="tenant-gamma-onboard")
    update = model.UpdateRequest(
        "gamma", "alice", model.OPERATOR, settings={"TICKET_BACKEND": "rebar"}
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        broken = await (
            await request_operation(
                env.client,
                TenantBreakLeaseWorkflow,
                model.TenantRequest("gamma", "alice", model.OPERATOR),
                task_queue=queue,
            )
        ).result()
        updated = await (
            await request_operation(env.client, TenantUpdateWorkflow, update, task_queue=queue)
        ).result()

    assert broken.state == "tenant-gamma-onboard"
    assert updated.operation == model.UPDATE
    assert plane.state("gamma").settings == {"TICKET_BACKEND": "rebar"}
    [audit] = [event for event in plane.operations.audits if event.operation == model.BREAK_LEASE]
    assert (audit.tenant, audit.actor, audit.channel) == ("gamma", "alice", model.OPERATOR)


async def test_the_same_administrator_approving_twice_counts_once(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path, approvers=2)
    plane.seed("beta")
    alice = model.Approval(administrator="", principal=ALICE_ARN, channel=model.OPERATOR)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client,
            TenantRemoveWorkflow,
            model.TenantRequest(tenant="beta", actor="alice", channel="operator"),
            approval=alice,
            task_queue=queue,
        )
        await approve(
            env.client,
            "remove",
            "beta",
            model.Approval(administrator="", principal="slack:T1/U0ALICE"),
        )
        await approve(
            env.client,
            "remove",
            "beta",
            model.Approval(administrator="", principal="slack:T1/U0MALLORY"),
        )
        await _approvals(handle, 2, ["alice"])

        assert (await handle.describe()).status is WorkflowExecutionStatus.RUNNING
        await handle.terminate("test done")

    assert plane.state("beta").observed_state is State.ACTIVE
    assert not [entry for entry in plane.log if entry[0] == "release"]


async def test_purge_before_the_removal_completes_is_refused(tmp_path: Path, queue: str) -> None:
    plane = Plane(tmp_path, approvers=1)
    plane.seed("beta", observed=State.REMOVING, desired=State.REMOVED)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client,
            TenantPurgeWorkflow,
            model.TenantRequest(tenant="beta", actor="U0ALICE"),
            approval=model.Approval(administrator="", principal="slack:T1/U0ALICE"),
            task_queue=queue,
        )
        with pytest.raises(WorkflowFailureError) as failure:
            await handle.result()

    assert "removal completes" in _failure_messages(failure.value)
    assert ("purge-data", "beta") not in plane.log
    assert not [entry for entry in plane.log if entry[0] == "release"]
    assert plane.state("beta").desired_state is State.REMOVED


class _Iam:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def get_role(self, **kwargs: Any) -> Any:
        raise ClientError({"Error": {"Code": "NoSuchEntity", "Message": "none"}}, "GetRole")

    def create_role(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        arn = f"arn:aws:iam::111111111111:role/{kwargs['RoleName']}"
        return {"Role": {"Arn": arn, "RoleName": kwargs["RoleName"]}}

    def __getattr__(self, name: str) -> Any:
        return lambda **kwargs: {}


class _Anything:
    def __getattr__(self, name: str) -> Any:
        return lambda **kwargs: {}


TICKET_BUCKET_ARN = "arn:aws:s3:::agentic-platform-tickets-111111111111"
TICKET_KEY_ARN = "arn:aws:kms:us-east-1:111111111111:key/tickets"
TICKET_FACTS = {"ticket_bucket_arn": TICKET_BUCKET_ARN, "ticket_kms_key_arn": TICKET_KEY_ARN}


async def test_every_created_iam_role_carries_the_boundary_and_the_tenant_tags() -> None:
    iam = _Iam()
    facts = AwsFacts(
        name_prefix="agentic-platform",
        cluster_name="agentic-platform-eks",
        cluster_arn="arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks",
        account_id="111111111111",
        partition="aws",
        region="us-east-1",
        boundary_policy_arn="arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary",
        config_bucket_arn="arn:aws:s3:::agentic-platform-tenant-config",
        ticket_bucket_arn=TICKET_BUCKET_ARN,
        ticket_kms_key_arn=TICKET_KEY_ARN,
    )
    backends = AwsBackends(facts, lambda service: iam if service == "iam" else _Anything())
    recorded: dict[str, Any] = {model.KMS_KEY: {"arn": "arn:aws:kms:us-east-1:111111111111:key/k"}}
    for name in RESOURCE_NAMES:
        if name in model.IAM_ROLE_RESOURCES:
            recorded[name] = await backends.backends()[name].ensure("gamma", recorded)

    assert len(iam.created) == len(model.IAM_ROLE_RESOURCES) + 1
    for role in iam.created:
        tags = {tag["Key"]: tag["Value"] for tag in role["Tags"]}
        assert role["PermissionsBoundary"] == facts.boundary_policy_arn
        assert tags["tenant"] == "gamma"
        assert tags["tenant-role"] in {
            "worker",
            "review",
            "gateway",
            "image-creation",
            "ticket-store",
            "verifier",
        }


class _Kms:
    def __init__(self) -> None:
        self.policies: list[dict[str, Any]] = []

    def describe_key(self, **kwargs: Any) -> dict[str, Any]:
        raise ClientError({"Error": {"Code": "NotFoundException"}}, "DescribeKey")

    def create_key(self, **kwargs: Any) -> dict[str, Any]:
        self.policies.append(json.loads(kwargs["Policy"]))
        return {"KeyMetadata": {"KeyId": "k", "Arn": "arn:aws:kms:us-east-1:111111111111:key/k"}}

    def __getattr__(self, name: str) -> Any:
        return lambda **kwargs: {}


async def test_the_tenant_key_lets_the_creating_management_role_update_its_policy() -> None:
    kms = _Kms()
    role = "arn:aws:iam::111111111111:role/agentic-platform-tenant-admin-task"
    backends = AwsBackends(_facts(management_role_arn=role), lambda service: kms)

    await backends.backends()[model.KMS_KEY].ensure("gamma", {})

    [policy] = kms.policies
    grants = {s["Principal"]["AWS"]: s["Action"] for s in policy["Statement"]}
    assert grants[role] == "kms:PutKeyPolicy"
    assert grants["arn:aws:iam::111111111111:root"] == "kms:*"


async def test_a_tenant_key_is_not_created_without_the_management_role() -> None:
    kms = _Kms()

    with pytest.raises(ValueError, match="management_role_arn"):
        await AwsBackends(_facts(), lambda service: kms).backends()[model.KMS_KEY].ensure("g", {})

    assert kms.policies == []


class _PolicyIam(_Iam):
    def __init__(self) -> None:
        super().__init__()
        self.policies: dict[str, dict[str, Any]] = {}

    def put_role_policy(self, **kwargs: Any) -> dict[str, Any]:
        self.policies[kwargs["RoleName"]] = json.loads(kwargs["PolicyDocument"])
        return {}


async def test_the_pod_roles_decrypt_the_bundle_with_the_tenant_key_alone() -> None:
    iam = _PolicyIam()
    facts = AwsFacts(
        name_prefix="agentic-platform",
        cluster_name="agentic-platform-eks",
        cluster_arn="arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks",
        account_id="111111111111",
        partition="aws",
        region="us-east-1",
        boundary_policy_arn="arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary",
        config_bucket_arn="arn:aws:s3:::agentic-platform-tenant-config",
    )
    backends = AwsBackends(facts, lambda service: iam if service == "iam" else _Anything())
    key = "arn:aws:kms:us-east-1:111111111111:key/gamma"
    recorded: dict[str, Any] = {model.KMS_KEY: {"arn": key}}
    for name in (model.WORKER_ROLE, model.REVIEW_ROLE, model.GATEWAY_ROLE):
        await backends.backends()[name].ensure("gamma", recorded)

    assert set(iam.policies) == {
        "agentic-platform-eks-tenant-gamma",
        "agentic-platform-eks-tenant-gamma-review",
        "agentic-platform-eks-tenant-gamma-gateway",
    }
    for policy in iam.policies.values():
        [decrypt] = [s for s in policy["Statement"] if "kms:Decrypt" in json.dumps(s["Action"])]
        assert decrypt["Resource"] == key
        assert decrypt["Condition"] == {
            "StringEquals": {"kms:ViaService": "s3.us-east-1.amazonaws.com"},
            "StringLike": {
                "kms:EncryptionContext:aws:s3:arn": [
                    "arn:aws:s3:::agentic-platform-tenant-config",
                    "arn:aws:s3:::agentic-platform-tenant-config/tenants/gamma/*",
                ]
            },
        }


# The image verifier role and the webhook secrets, which onboarding creates behind a patch


def _patch_markers(history: WorkflowHistory) -> set[str]:
    return {
        payload.data.decode()
        for event in history.events
        if event.HasField("marker_recorded_event_attributes")
        for payloads in event.marker_recorded_event_attributes.details.values()
        for payload in payloads.payloads
    }


@pytest.mark.parametrize(
    ("history", "patch"),
    [
        ("onboard", ONBOARD_LATER_RESOURCES_PATCH),
        ("remove", REMOVE_LATER_RESOURCES_PATCH),
        ("purge", PURGE_LATER_RESOURCES_PATCH),
    ],
)
async def test_a_run_from_before_the_verifier_and_webhook_secret_steps_replays(
    history: str, patch: str
) -> None:
    text = (HISTORIES / f"{history}_before_verifier_and_webhook_secrets.json").read_text()
    recorded = WorkflowHistory.from_json(f"tenant-{history}", text)
    assert not any(patch in marker for marker in _patch_markers(recorded))

    await Replayer(workflows=list(WORKFLOWS), workflow_runner=SANDBOX).replay_workflow(recorded)


async def test_onboarding_creates_the_verifier_role_and_webhook_secrets_after_the_other_resources(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    request = model.OnboardRequest(
        tenant="gamma", actor="U0ALICE", upload_identity=UPLOAD_IDENTITY_OF_ALICE
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client, TenantOnboardWorkflow, request, task_queue=queue
        )
        await handle.result()
        history = await handle.fetch_history()

    created = [name for action, name in plane.log if action == "create"]
    assert created == list(RESOURCE_NAMES)
    assert any(ONBOARD_LATER_RESOURCES_PATCH in marker for marker in _patch_markers(history))


@pytest.mark.parametrize(
    ("workflow", "observed", "earlier", "patch", "last"),
    [
        (
            TenantRemoveWorkflow,
            State.ACTIVE,
            model.REMOVE_RELEASES,
            REMOVE_LATER_RESOURCES_PATCH,
            (),
        ),
        (
            TenantPurgeWorkflow,
            State.REMOVED,
            model.PURGE_RELEASES,
            PURGE_LATER_RESOURCES_PATCH,
            (*model.TICKET_FOLDER_RESOURCES, *model.ALERT_TOPIC_RESOURCES),
        ),
    ],
    ids=["remove", "purge"],
)
async def test_removal_and_purge_release_the_verifier_role_and_webhook_secrets_last(
    tmp_path: Path,
    queue: str,
    workflow: Any,
    observed: State,
    earlier: tuple,
    patch: str,
    last: tuple,
) -> None:
    plane = Plane(tmp_path, approvers=1)
    plane.seed("beta", observed=observed, desired=observed)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client,
            workflow,
            model.TenantRequest(tenant="beta", actor="U0ALICE"),
            approval=model.Approval(administrator="", principal="slack:T1/U0ALICE"),
            task_queue=queue,
        )
        await handle.result()
        history = await handle.fetch_history()

    released = [name for action, name in plane.log if action == "release"]
    seeded = [name for name in earlier if name in RESOURCE_NAMES]
    assert released == [*seeded, *model.LATER_RELEASES, *last]
    resources = plane.state("beta").resources
    assert not set(model.LATER_RELEASES) & set(resources)
    assert any(patch in marker for marker in _patch_markers(history))


# The tenant's folder of the platform ticket bucket, which onboarding records and a purge
# empties behind patches of their own


@pytest.mark.parametrize(
    ("history", "patch"),
    [
        ("onboard", ONBOARD_TICKET_FOLDER_PATCH),
        ("purge", PURGE_TICKET_FOLDER_PATCH),
    ],
)
async def test_a_run_from_before_the_ticket_folder_step_replays(history: str, patch: str) -> None:
    text = (HISTORIES / f"{history}_before_ticket_folder.json").read_text()
    recorded = WorkflowHistory.from_json(f"tenant-{history}", text)
    markers = _patch_markers(recorded)
    assert any(
        later in marker
        for marker in markers
        for later in (ONBOARD_LATER_RESOURCES_PATCH, PURGE_LATER_RESOURCES_PATCH)
    )
    assert not any(patch in marker for marker in markers)

    await Replayer(workflows=list(WORKFLOWS), workflow_runner=SANDBOX).replay_workflow(recorded)


async def test_onboarding_records_the_ticket_folder_and_alert_topic_last_and_purge_drops_them(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path, approvers=1)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        onboarding = await request_operation(
            env.client,
            TenantOnboardWorkflow,
            model.OnboardRequest(
                tenant="gamma", actor="U0ALICE", upload_identity=UPLOAD_IDENTITY_OF_ALICE
            ),
            task_queue=queue,
        )
        await onboarding.result()
        onboarded = await onboarding.fetch_history()
        plane.registry.set_state(
            "gamma", holder="seed", desired=State.REMOVED, observed=State.REMOVED, release=True
        )
        purge = await request_operation(
            env.client,
            TenantPurgeWorkflow,
            model.TenantRequest(tenant="gamma", actor="U0ALICE"),
            approval=model.Approval(administrator="", principal="slack:T1/U0ALICE"),
            task_queue=queue,
        )
        await purge.result()
        purged = await purge.fetch_history()

    created = [name for action, name in plane.log if action == "create"]
    released = [name for action, name in plane.log if action == "release"]
    assert created[-2:] == [model.TICKET_FOLDER, model.ALERT_TOPIC]
    assert created.count(model.TICKET_FOLDER) == 1
    assert released[-2:] == [model.TICKET_FOLDER, model.ALERT_TOPIC]
    assert model.TICKET_FOLDER not in plane.state("gamma").resources
    assert any(ONBOARD_TICKET_FOLDER_PATCH in marker for marker in _patch_markers(onboarded))
    assert any(PURGE_TICKET_FOLDER_PATCH in marker for marker in _patch_markers(purged))


def _facts(**overrides: Any) -> AwsFacts:
    return AwsFacts(
        name_prefix="agentic-platform",
        cluster_name="agentic-platform-eks",
        cluster_arn="arn:aws:eks:us-east-1:111111111111:cluster/agentic-platform-eks",
        account_id="111111111111",
        partition="aws",
        region="us-east-1",
        boundary_policy_arn="arn:aws:iam::111111111111:policy/agentic-platform-tenant-boundary",
        config_bucket_arn="arn:aws:s3:::agentic-platform-tenant-config",
        **overrides,
    )


class _AttachingIam(_PolicyIam):
    def __init__(self) -> None:
        super().__init__()
        self.attached: list[tuple[str, str]] = []

    def attach_role_policy(self, **kwargs: Any) -> dict[str, Any]:
        self.attached.append((kwargs["RoleName"], kwargs["PolicyArn"]))
        return {}


class _Eks:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    def list_pod_identity_associations(self, **kwargs: Any) -> dict[str, Any]:
        return {"associations": []}

    def create_pod_identity_association(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {"association": {"associationId": f"a-{len(self.created)}"}}

    def delete_pod_identity_association(self, **kwargs: Any) -> dict[str, Any]:
        self.deleted.append(kwargs["associationId"])
        return {}


async def test_the_verifier_role_trusts_the_image_verifier_account_and_holds_only_its_policy() -> (
    None
):
    iam, eks = _AttachingIam(), _Eks()
    verifier_policy = "arn:aws:iam::111111111111:policy/agentic-platform-image-verifier-1"
    facts = _facts(role_policy_arns={"verifier": [verifier_policy]})
    clients = {"iam": iam, "eks": eks}
    backends = AwsBackends(facts, lambda service: clients.get(service, _Anything())).backends()

    recorded: dict[str, Any] = {model.KMS_KEY: {"arn": "arn:aws:kms:us-east-1:111111111111:key/k"}}
    recorded[model.VERIFIER_ROLE] = await backends[model.VERIFIER_ROLE].ensure("gamma", recorded)
    associations = await backends[model.VERIFIER_POD_IDENTITY].ensure("gamma", recorded)
    await backends[model.VERIFIER_POD_IDENTITY].release("gamma", associations)

    [role] = iam.created
    trust = json.loads(role["AssumeRolePolicyDocument"])
    assert role["RoleName"] == "agentic-platform-eks-tenant-gamma-verifier"
    assert role["PermissionsBoundary"] == facts.boundary_policy_arn
    assert {tag["Key"]: tag["Value"] for tag in role["Tags"]} == {
        "tenant": "gamma",
        "tenant-role": "verifier",
        "tenant-config-reader": "gamma",
    }
    assert "pods.eks.amazonaws.com" in json.dumps(trust)
    assert iam.policies == {}
    assert iam.attached == [(role["RoleName"], verifier_policy)]
    [association] = eks.created
    assert association["namespace"] == "tenant-gamma-sandbox"
    assert association["serviceAccount"] == "image-verifier"
    assert association["roleArn"] == recorded[model.VERIFIER_ROLE]["arn"]
    assert eks.deleted == ["a-1"]


async def test_the_ticket_store_roles_reach_only_the_own_folder_of_the_platform_bucket() -> None:
    iam = _PolicyIam()
    backends = AwsBackends(
        _facts(**TICKET_FACTS), lambda service: iam if service == "iam" else _Anything()
    ).backends()
    worker = "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-gamma"

    identifiers = await backends[model.TICKET_STORE].ensure(
        "gamma", {model.WORKER_ROLE: {"arn": worker}}
    )

    roles = "arn:aws:iam::111111111111:role/agentic-platform-eks-tenant-gamma-tickets"
    assert identifiers == {
        "bucket": "agentic-platform-tickets-111111111111",
        "prefix": "tenants/gamma/tickets",
        "reader_role_arn": f"{roles}-reader",
        "writer_role_arn": f"{roles}-writer",
    }
    folder = "tenants/${aws:PrincipalTag/tenant}/*"
    for role in iam.created:
        assert {tag["Key"]: tag["Value"] for tag in role["Tags"]}["tenant-role"] == "ticket-store"
        trust = json.loads(role["AssumeRolePolicyDocument"])
        [statement] = trust["Statement"]
        assert statement["Condition"] == {"ArnEquals": {"aws:PrincipalArn": worker}}
        for statement in iam.policies[role["RoleName"]]["Statement"]:
            if statement["Resource"] == TICKET_BUCKET_ARN:
                assert statement["Action"] == "s3:ListBucket"
                assert statement["Condition"] == {"StringLike": {"s3:prefix": [folder]}}
            elif statement["Resource"] == TICKET_KEY_ARN:
                assert statement["Condition"] == {
                    "StringEquals": {"kms:ViaService": "s3.us-east-1.amazonaws.com"},
                    "StringLike": {
                        "kms:EncryptionContext:aws:s3:arn": f"{TICKET_BUCKET_ARN}/{folder}"
                    },
                }
            else:
                assert statement["Resource"] == f"{TICKET_BUCKET_ARN}/{folder}"
    writes = {
        role: {action for s in policy["Statement"] for action in s["Action"] if "Put" in action}
        for role, policy in iam.policies.items()
    }
    assert writes == {
        "agentic-platform-eks-tenant-gamma-tickets-reader": set(),
        "agentic-platform-eks-tenant-gamma-tickets-writer": {"s3:PutObject"},
    }
    with pytest.raises(ValueError, match="ticket_bucket_arn"):
        await (
            AwsBackends(_facts(), lambda service: iam)
            .backends()[model.TICKET_STORE]
            .ensure("gamma", {model.WORKER_ROLE: {"arn": worker}})
        )


class _DeletingIam:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def get_paginator(self, operation: str) -> Any:
        return SimpleNamespace(paginate=lambda RoleName: [{}])  # noqa: N803

    def delete_role(self, *, RoleName: str) -> dict[str, Any]:  # noqa: N803
        self.deleted.append(RoleName)
        return {}


class _VersionedS3:
    def __init__(self, versions: list[tuple[str, str]], markers: list[tuple[str, str]]) -> None:
        self.versions = versions
        self.markers = markers
        self.deleted: list[tuple[str, list[dict[str, str]]]] = []

    def get_paginator(self, operation: str) -> Any:
        assert operation == "list_object_versions"

        def pages(*, Bucket: str, Prefix: str) -> list[dict[str, Any]]:  # noqa: N803
            def listed(entries: list[tuple[str, str]]) -> list[dict[str, str]]:
                return [
                    {"Key": key, "VersionId": version}
                    for key, version in entries
                    if key.startswith(Prefix)
                ]

            return [{"Versions": listed(self.versions), "DeleteMarkers": listed(self.markers)}]

        return SimpleNamespace(paginate=pages)

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:  # noqa: N803
        self.deleted.append((Bucket, Delete["Objects"]))
        return {}


async def test_a_purge_of_the_ticket_folder_deletes_every_version_under_it_and_the_roles() -> None:
    s3 = _VersionedS3(
        versions=[
            ("tenants/gamma/tickets/refs/heads/tickets/abc.bundle", "v1"),
            ("tenants/gamma/tickets/HEAD", "v2"),
            ("tenants/gammaray/tickets/HEAD", "v3"),
        ],
        markers=[("tenants/gamma/tickets/refs/heads/tickets/old.bundle", "m1")],
    )
    iam = _DeletingIam()
    clients = {"s3": s3, "iam": iam}
    folder = AwsBackends(_facts(**TICKET_FACTS), clients.__getitem__).backends()[
        model.TICKET_FOLDER
    ]

    identifiers = await folder.ensure("gamma", {})
    await folder.release("gamma", identifiers)

    assert identifiers == {
        "bucket": "agentic-platform-tickets-111111111111",
        "prefix": "tenants/gamma/",
    }
    [(bucket, deleted)] = s3.deleted
    assert bucket == "agentic-platform-tickets-111111111111"
    assert sorted(entry["VersionId"] for entry in deleted) == ["m1", "v1", "v2"]
    assert iam.deleted == [
        "agentic-platform-eks-tenant-gamma-tickets-reader",
        "agentic-platform-eks-tenant-gamma-tickets-writer",
    ]


class _SecretsManager:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.policies: list[str] = []
        self.documents: dict[str, Any] = {}
        self.values: dict[str, str] = {}
        self.deleted: list[tuple[str, dict[str, Any]]] = []

    def describe_secret(self, **kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "none"}}, "DescribeSecret"
        )

    def create_secret(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {"ARN": f"arn:aws:secretsmanager:us-east-1:111111111111:secret:{kwargs['Name']}"}

    def put_resource_policy(self, **kwargs: Any) -> dict[str, Any]:
        self.policies.append(kwargs["SecretId"])
        self.documents[kwargs["SecretId"]] = json.loads(kwargs["ResourcePolicy"])
        return {}

    def put_secret_value(self, **kwargs: Any) -> dict[str, Any]:
        self.values[kwargs["SecretId"]] = kwargs["SecretString"]
        return {}

    def delete_secret(self, **kwargs: Any) -> dict[str, Any]:
        secret_id = kwargs.pop("SecretId")
        self.deleted.append((secret_id, kwargs))
        return {}


async def test_the_webhook_secrets_are_created_empty_under_the_tenant_key_and_deleted_on_release():
    manager = _SecretsManager()
    facts = _facts()
    backends = AwsBackends(
        facts, lambda service: manager if service == "secretsmanager" else _Anything()
    ).backends()
    key = "arn:aws:kms:us-east-1:111111111111:key/gamma"

    identifiers = await backends[model.WEBHOOK_SECRETS].ensure(
        "gamma", {model.KMS_KEY: {"arn": key}}
    )
    await backends[model.WEBHOOK_SECRETS].release("gamma", identifiers)

    assert [secret["Name"] for secret in manager.created] == [
        "agentic-platform/tenants/gamma/github-webhook-secret",
        "agentic-platform/tenants/gamma/jira-webhook-secret",
    ]
    for secret in manager.created:
        assert secret["KmsKeyId"] == key
        assert "SecretString" not in secret
        assert {"Key": "tenant", "Value": "gamma"} in secret["Tags"]
    arns = identifiers["arns"]
    assert set(arns) == {"github_webhook_secret", "jira_webhook_secret"}
    assert sorted(manager.policies) == sorted(arns.values())
    assert manager.deleted == [(arn, {"RecoveryWindowInDays": 30}) for arn in arns.values()]


def _platform_reader_condition(document: dict[str, Any]) -> dict[str, Any]:
    [statement] = [s for s in document["Statement"] if s["Sid"] == PLATFORM_READERS_SID]
    assert statement["Effect"] == "Deny"
    assert statement["Action"] == "secretsmanager:GetSecretValue"
    return statement["Condition"]


async def test_each_tenant_secret_denies_every_untagged_principal_but_the_readers_of_its_key():
    manager = _SecretsManager()
    tenant_admin = "arn:aws:iam::111111111111:role/agentic-platform-tenant-admin-task"
    webhook = "arn:aws:iam::111111111111:role/agentic-platform-eks-inbound-webhook"
    facts = _facts(
        secret_readers={"github_token": [tenant_admin], "github_webhook_secret": [webhook]}
    )
    backends = AwsBackends(
        facts, lambda service: manager if service == "secretsmanager" else _Anything()
    ).backends()
    recorded = {model.KMS_KEY: {"arn": "arn:aws:kms:us-east-1:111111111111:key/gamma"}}

    secrets = await backends[model.SECRETS].ensure("gamma", recorded)
    hooks = await backends[model.WEBHOOK_SECRETS].ensure("gamma", recorded)

    expected = {
        "github_token": {"ArnNotEquals": {"aws:PrincipalArn": [tenant_admin]}},
        "github_webhook_secret": {"ArnNotEquals": {"aws:PrincipalArn": [webhook]}},
        "jira_api_token": {},
        "review_signing_key": {},
    }
    arns = {**secrets["arns"], **hooks["arns"]}
    for key, readers in expected.items():
        document = manager.documents[arns[key]]
        assert _platform_reader_condition(document) == {
            "Null": {"aws:PrincipalTag/tenant": "true"},
            **readers,
        }
        [other] = [s for s in document["Statement"] if s["Sid"] == "DenyOtherTenants"]
        assert other["Condition"]["StringNotEquals"] == {"aws:PrincipalTag/tenant": "gamma"}


async def test_onboarding_records_the_public_half_of_the_review_key_the_secret_holds():
    manager = _SecretsManager()
    backends = AwsBackends(
        _facts(), lambda service: manager if service == "secretsmanager" else _Anything()
    ).backends()
    recorded = {model.KMS_KEY: {"arn": "arn:aws:kms:us-east-1:111111111111:key/gamma"}}

    identifiers = await backends[model.SECRETS].ensure("gamma", recorded)

    [created] = [s for s in manager.created if s["Name"].endswith("/review-signing-key")]
    public = identifiers[REVIEW_PUBLIC_KEY]
    assert public.startswith("ssh-ed25519 ") and public.endswith(" review-signer@gamma")
    assert public == review_public_key(created["SecretString"], "gamma")
    assert "PRIVATE" not in json.dumps(identifiers)


async def test_a_retried_secrets_step_rewrites_the_review_key_it_records():
    manager = _SecretsManager()
    arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:agentic-platform/tenants/gamma/x"
    manager.describe_secret = lambda **kwargs: {"ARN": f"{arn}-{kwargs['SecretId']}"}
    backends = AwsBackends(
        _facts(), lambda service: manager if service == "secretsmanager" else _Anything()
    ).backends()
    recorded = {model.KMS_KEY: {"arn": "arn:aws:kms:us-east-1:111111111111:key/gamma"}}

    identifiers = await backends[model.SECRETS].ensure("gamma", recorded)

    written = manager.values[identifiers["arns"]["review_signing_key"]]
    assert identifiers[REVIEW_PUBLIC_KEY] == review_public_key(written, "gamma")


async def test_a_policy_refresh_puts_the_current_policy_on_every_recorded_secret():
    manager = _SecretsManager()
    reader = "arn:aws:iam::111111111111:role/agentic-platform-slack-poster"
    facts = _facts(secret_readers={"escalation_action_key_sha256": [reader]})
    backends = AwsBackends(
        facts, lambda service: manager if service == "secretsmanager" else _Anything()
    ).backends()
    arns = {"escalation_action_key_sha256": "arn:fingerprint", "github_token": "arn:github"}

    await backends[model.SECRETS].refresh_policy("gamma", {"arns": arns})

    assert manager.created == []
    assert _platform_reader_condition(manager.documents["arn:fingerprint"]) == {
        "Null": {"aws:PrincipalTag/tenant": "true"},
        "ArnNotEquals": {"aws:PrincipalArn": [reader]},
    }
    assert "ArnNotEquals" not in _platform_reader_condition(manager.documents["arn:github"])


async def test_an_update_creates_a_missing_alert_topic_and_subscribes_the_named_addresses(
    tmp_path: Path,
) -> None:
    plane = Plane(tmp_path)
    plane.seed("beta", without=(model.ALERT_TOPIC,))

    await _update(plane, "tenant-admin-alerts", {"ALERT_EMAIL_TO": "b@x.test, a@x.test,a@x.test"})

    assert ("create", model.ALERT_TOPIC) in plane.log
    assert ("subscribe", "a@x.test,b@x.test") in plane.log
    assert plane.state("beta").resources[model.ALERT_TOPIC] == {"id": "alert_topic-beta"}
    assert plane.log.index(("subscribe", "a@x.test,b@x.test")) < plane.log.index(
        ("rollout", "beta")
    )


async def test_an_update_refreshes_the_resource_policies_of_the_recorded_secrets(
    tmp_path: Path,
) -> None:
    plane = Plane(tmp_path)
    plane.seed("beta")

    await _update(plane, "tenant-admin-refresh", {})

    assert [entry for entry in plane.log if entry[0] == "refresh"] == [
        ("refresh", model.SECRETS),
        ("refresh", model.WEBHOOK_SECRETS),
    ]


class _Sns:
    def __init__(self, subscriptions: list[dict[str, str]]) -> None:
        self.subscriptions = subscriptions
        self.created: list[dict[str, Any]] = []
        self.attributes: dict[str, str] = {}
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []

    def create_topic(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {"TopicArn": f"arn:aws:sns:us-east-1:111111111111:{kwargs['Name']}"}

    def set_topic_attributes(self, **kwargs: Any) -> dict[str, Any]:
        self.attributes[kwargs["AttributeName"]] = kwargs["AttributeValue"]
        return {}

    def get_paginator(self, operation: str) -> Any:
        assert operation == "list_subscriptions_by_topic"
        return SimpleNamespace(paginate=lambda TopicArn: [{"Subscriptions": self.subscriptions}])  # noqa: N803

    def subscribe(self, **kwargs: Any) -> dict[str, Any]:
        self.subscribed.append(kwargs["Endpoint"])
        return {}

    def unsubscribe(self, **kwargs: Any) -> dict[str, Any]:
        self.unsubscribed.append(kwargs["SubscriptionArn"])
        return {}


async def test_the_alert_topic_is_encrypted_tagged_and_denies_every_other_tenant():
    sns = _Sns([])
    topic = AwsBackends(_facts(), lambda service: sns).backends()[model.ALERT_TOPIC]

    identifiers = await topic.ensure("gamma", {})

    assert identifiers == {
        "arn": "arn:aws:sns:us-east-1:111111111111:agentic-platform-tenant-gamma-alerts"
    }
    [created] = sns.created
    assert created["Attributes"] == {"KmsMasterKeyId": "alias/aws/sns"}
    assert {"Key": "tenant", "Value": "gamma"} in created["Tags"]
    policy = json.loads(sns.attributes["Policy"])
    [deny] = [s for s in policy["Statement"] if s["Effect"] == "Deny"]
    assert "sns:Publish" in deny["Action"]
    assert deny["Resource"] == identifiers["arn"]
    assert deny["Condition"]["StringNotEquals"] == {"aws:PrincipalTag/tenant": "gamma"}


async def test_the_alert_topic_follows_the_named_addresses_and_leaves_a_pending_one():
    topic_arn = "arn:aws:sns:us-east-1:111111111111:agentic-platform-tenant-gamma-alerts"
    sns = _Sns(
        [
            {"Protocol": "email", "Endpoint": "kept@x.test", "SubscriptionArn": f"{topic_arn}:1"},
            {"Protocol": "email", "Endpoint": "gone@x.test", "SubscriptionArn": f"{topic_arn}:2"},
            {
                "Protocol": "email",
                "Endpoint": "pending@x.test",
                "SubscriptionArn": "PendingConfirmation",
            },
        ]
    )
    topic = AwsBackends(_facts(), lambda service: sns).backends()[model.ALERT_TOPIC]

    result = await topic.sync_subscriptions(
        "gamma", {"arn": topic_arn}, alert_addresses({"ALERT_EMAIL_TO": "kept@x.test, new@x.test"})
    )

    assert result == {"subscribed": ["new@x.test"], "unsubscribed": ["gone@x.test"]}
    assert sns.subscribed == ["new@x.test"]
    assert sns.unsubscribed == [f"{topic_arn}:2"]


def test_the_deploy_input_carries_the_webhook_secrets_among_the_tenant_secrets() -> None:
    record = TenantRecord.from_dict(
        {
            "name": "gamma",
            "description": "gamma tenant",
            "resources": {
                "deploy": {"secrets": {"github_token": "arn:github"}},
                model.WEBHOOK_SECRETS: {"arns": {"github_webhook_secret": "arn:hook"}},
            },
        }
    )

    entry = deploy_input(record, "bucket")

    assert entry["secrets"] == {"github_token": "arn:github", "github_webhook_secret": "arn:hook"}


# The settings update


async def _update(plane: Plane, queue: str, settings: dict[str, str]) -> model.Outcome:
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, queue),
    ):
        handle = await request_operation(
            env.client,
            TenantUpdateWorkflow,
            model.UpdateRequest("beta", "alice", model.OPERATOR, settings=settings),
            task_queue=queue,
        )
        return await handle.result()


async def test_a_settings_update_sets_and_unsets_only_the_named_settings_and_is_audited(
    tmp_path: Path,
) -> None:
    plane = Plane(tmp_path)
    plane.seed("beta")

    await _update(plane, "tenant-admin-a", {"TICKET_BACKEND": "rebar", "REBAR_PROJECT": "ops"})
    await _update(plane, "tenant-admin-b", {"REBAR_PROJECT": ""})

    record = plane.state("beta")
    assert record.settings == {"TICKET_BACKEND": "rebar"}
    assert deploy_input(record, "bucket")["settings"] == {"TICKET_BACKEND": "rebar"}
    assert [audit.operation for audit in plane.operations.audits] == ["update", "update"]
    assert plane.operations.audits[-1].actor == "alice"


async def test_the_registry_refuses_a_platform_setting_an_update_names(
    tmp_path: Path, queue: str
) -> None:
    plane = Plane(tmp_path)
    plane.seed("beta")

    with pytest.raises(WorkflowFailureError) as failure:
        await _update(plane, queue, {"LITELLM_PROXY_URL": "http://elsewhere"})

    assert "LITELLM_PROXY_URL" in _failure_messages(failure.value)
    assert plane.state("beta").settings == {}


@pytest.mark.parametrize(
    ("pairs", "reason"),
    [
        (["LITELLM_PROXY_URL=http://elsewhere"], "only the platform settings hold"),
        (["GITHUB_TOKEN=ghp"], "belongs in the tenant's secrets"),
        (["TENANT=other"], "derived from the tenant name"),
        (["TICKET_BACKEND"], "is not NAME=VALUE"),
        (["TICKET_BACKEND=jira", "TICKET_BACKEND=rebar"], "more than once"),
        ([], "at least one setting"),
    ],
)
def test_a_settings_update_names_only_tenant_settings(pairs: list[str], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        settings_update(pairs)


def test_a_settings_update_reads_an_empty_value_as_an_unset() -> None:
    assert settings_update(["TICKET_BACKEND=rebar", "REBAR_PROJECT="]) == {
        "TICKET_BACKEND": "rebar",
        "REBAR_PROJECT": "",
    }
