"""The operator fallback of the administrators' Slack actions."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import tasks as tasks_module
from botocore.credentials import Credentials
from invoke.context import Context
from invoke.exceptions import Exit
from services.integration.slack.dispatcher import ApproverGroup, DecisionRecords
from services.orchestration.escalation import REPAIR_KIND, Approvers, SlackUser
from services.orchestration.platform_escalation import AdminDestination
from services.orchestration.webhook.admin_actions import AdminActions, TemporalPlatformOperations
from services.tenant_admin import TASK_QUEUE, operator
from services.tenant_admin.administrators import REGISTRY_KEY, AdministratorRegistry
from services.tenant_admin.local import DirectoryObjects
from services.tenant_admin.workflows import TenantRemoveWorkflow
from temporalio.client import WorkflowExecutionStatus
from temporalio.testing import WorkflowEnvironment
from tests.unit.test_tenant_admin_workflows import ADMINISTRATORS, ALICE_ARN, Plane, _worker

REGION = "us-east-1"
CREDENTIALS = Credentials("AKIAEXAMPLEEXAMPLE00", "secret-of-the-operator")
ORG = "E0SHARED001"
STS_ANSWER = (
    '<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
    "<GetCallerIdentityResult><Arn>{arn}</Arn></GetCallerIdentityResult>"
    "</GetCallerIdentityResponse>"
)
DECISION = ["limit-grant", "--tenant", "acme", "--request-id", "req-1", "--approve"]


class _Sts:
    def __init__(self, status: int = 200, arn: str = ALICE_ARN) -> None:
        self.status = status
        self.arn = arn
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url, *, content, headers, timeout):
        self.calls.append({"url": url, "content": content, "headers": headers})
        return httpx.Response(self.status, text=STS_ANSWER.format(arn=self.arn))


def _registry(root: Path) -> AdministratorRegistry:
    objects = DirectoryObjects(root)
    objects.put_object(Bucket="b", Key=REGISTRY_KEY, Body=json.dumps(ADMINISTRATORS).encode())
    return AdministratorRegistry(objects, "b")


def test_a_presigned_identity_verifies_as_the_arn_sts_answers_for_its_own_command():
    sts = _Sts()
    identity = operator.presign_identity(CREDENTIALS, REGION, DECISION)

    assert operator.verify_identity(identity, DECISION, region=REGION, post=sts) == ALICE_ARN
    [call] = sts.calls
    assert call["url"] == f"https://sts.{REGION}.amazonaws.com/"
    assert "secret-of-the-operator" not in json.dumps(call)


def _tampered(identity: str, **changes: Any) -> str:
    signed = json.loads(base64.b64decode(identity))
    signed.update(changes)
    return base64.b64encode(json.dumps(signed).encode()).decode()


@pytest.mark.parametrize(
    ("identity", "argv", "sts"),
    [
        ("signed-for-another", [*DECISION[:-1], "--deny"], _Sts()),
        ("sts-refuses", DECISION, _Sts(status=403)),
        ("elsewhere", DECISION, _Sts()),
        ("not-presigned", DECISION, _Sts()),
    ],
)
def test_an_identity_that_does_not_verify_is_refused(identity, argv, sts):
    presigned = operator.presign_identity(CREDENTIALS, REGION, DECISION)
    encoded = {
        "signed-for-another": presigned,
        "sts-refuses": presigned,
        "elsewhere": _tampered(presigned, url="https://attacker.example/"),
        "not-presigned": base64.b64encode(b"{}").decode(),
    }[identity]

    with pytest.raises(operator.OperatorRefused):
        operator.verify_identity(encoded, argv, region=REGION, post=sts)
    if identity != "sts-refuses":
        assert sts.calls == []


class _Ecs:
    """Run the one-shot in process, as the task the operator starts would."""

    def __init__(self, monkeypatch, sts: _Sts) -> None:
        self.monkeypatch = monkeypatch
        self.sts = sts
        self.exit_code: int | None = None
        self.overrides: dict[str, Any] = {}

    def run_task(self, **request):
        [override] = request["overrides"]["containerOverrides"]
        self.overrides = override
        environment = {item["name"]: item["value"] for item in override["environment"]}
        self.monkeypatch.setenv(operator.IDENTITY_ENV, environment[operator.IDENTITY_ENV])
        self.exit_code = operator.main(override["command"])
        return {"tasks": [{"taskArn": "arn:aws:ecs:us-east-1:1:task/c/abc"}]}

    def get_waiter(self, name):
        return SimpleNamespace(wait=lambda **kwargs: None)

    def describe_tasks(self, **request):
        container = {"name": "tenant-admin-operator", "exitCode": self.exit_code}
        return {"tasks": [{"containers": [container]}]}


async def _no_temporal(*args, **kwargs):
    raise AssertionError("a refused operator reached Temporal")


def test_the_aws_fallback_reads_the_terraform_output_with_the_host_environment(monkeypatch):
    environments: list[dict[str, str]] = []

    def terraform_output(name, env, error):
        environments.append(env)
        raise error("stop after the output")

    monkeypatch.setenv("HOME", "/home/operator")
    monkeypatch.setenv("PATH", "/opt/terraform/bin")
    monkeypatch.setattr("scripts.temporal_certs.terraform_output", terraform_output)
    monkeypatch.setattr(
        "scripts.config.get_settings",
        lambda: SimpleNamespace(aws_region=REGION, aws_profile="ops"),
    )

    with pytest.raises(Exit):
        tasks_module.tenant_disable(Context(), tenant="acme")

    assert environments[0]["HOME"] == "/home/operator"
    assert environments[0]["PATH"] == "/opt/terraform/bin"
    assert environments[0]["AWS_REGION"] == REGION


def test_limit_grant_approve_with_an_identity_that_does_not_verify_is_refused(monkeypatch):
    sts = _Sts(status=403)
    ecs = _Ecs(monkeypatch, sts)
    output = {
        "region": REGION,
        "cluster": "cluster",
        "task_definition": "tenant-admin-operator",
        "container": "tenant-admin-operator",
        "subnets": ["subnet-1"],
        "security_groups": ["sg-1"],
        "log_group": "/aws/ecs/tenant-admin",
    }
    session = SimpleNamespace(
        get_credentials=lambda: SimpleNamespace(get_frozen_credentials=lambda: CREDENTIALS),
        client=lambda name: ecs if name == "ecs" else SimpleNamespace(),
    )
    monkeypatch.setattr("boto3.Session", lambda **kwargs: session)
    monkeypatch.setattr(
        "scripts.temporal_certs.terraform_output", lambda name, env, error: json.dumps(output)
    )
    monkeypatch.setattr("scripts.eks_deploy.print_log", lambda logs, group, stream: None)
    monkeypatch.setattr(operator.httpx, "post", sts)
    monkeypatch.setattr(
        "scripts.config.get_settings",
        lambda: SimpleNamespace(
            aws_region=REGION, aws_profile="ops", tenant_admin_aws={"region": REGION}
        ),
    )
    monkeypatch.setattr("services.temporal_client.connect", _no_temporal)

    with pytest.raises(Exit):
        tasks_module.limit_grant(Context(), approve=True, tenant="acme", request_id="req-1")

    assert ecs.overrides["command"] == [*DECISION, "--amount", "0.0"]
    assert len(sts.calls) == 1
    assert ecs.exit_code == operator.EXIT_REFUSED


async def test_an_identity_the_registry_does_not_name_is_refused_before_any_workflow(tmp_path):
    args = operator.parser().parse_args(DECISION)
    mallory = "arn:aws:sts::111111111111:assumed-role/AWSReservedSSO_Admin_0/mallory"

    with pytest.raises(operator.OperatorRefused):
        await operator.run(args, mallory, registry=_registry(tmp_path), client=None)


class _Records:
    async def record_refusal(self, refusal):
        raise AssertionError(f"the command was refused: {refusal}")

    async def approver_groups(self, tenant, group_ids):
        return dict[str, ApproverGroup]()


async def test_one_administrator_approving_a_removal_in_slack_and_through_the_fallback_counts_once(
    tmp_path,
):
    plane = Plane(tmp_path / "plane", approvers=2)
    plane.seed("beta")
    destination = AdminDestination(
        slack_channel="C0ADMIN",
        allowlist={REPAIR_KIND: Approvers(users=(SlackUser(ORG, "U0ALICE"),))},
        organization_id=ORG,
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _worker(env, plane, TASK_QUEUE),
    ):
        slack = AdminActions(
            action_key=b"platform-action-key",
            records=cast(DecisionRecords, _Records()),
            platform=TemporalPlatformOperations(env.client, lambda trigger, view: True),
        )
        await slack.command(
            {
                "text": "remove beta",
                "user_id": "U0ALICE",
                "team_id": ORG,
                "channel_id": "C0ADMIN",
            },
            destination,
        )
        args = operator.parser().parse_args(["remove", "--tenant", "beta"])
        await operator.run(
            args, ALICE_ARN, registry=_registry(tmp_path / "plane"), client=env.client
        )
        handle = env.client.get_workflow_handle("tenant-beta-remove")
        state = await handle.query(TenantRemoveWorkflow.approval_state)
        for _ in range(199):
            if state.required == 2 and state.approvers == ["alice"]:
                break
            state = await handle.query(TenantRemoveWorkflow.approval_state)
        status = (await handle.describe()).status
        await handle.terminate("test done")

    assert state.approvers == ["alice"] and state.required == 2
    assert status is WorkflowExecutionStatus.RUNNING
    assert not [entry for entry in plane.log if entry[0] == "release"]


def test_the_onboard_fallback_carries_the_name_principals_source_identities_and_settings(
    monkeypatch,
):
    started: list[list[str]] = []
    monkeypatch.setattr(
        "tasks.tenant_admin.platform_command", lambda c, argv, *, local: started.append(argv)
    )

    tasks_module.tenant_onboard(
        Context(),
        tenant="gamma",
        principal_arn=["arn:aws:iam::222222222222:role/Upload"],
        source_identity=["alice@example.org"],
        setting=["TICKET_BACKEND=rebar"],
    )
    args = operator.parser().parse_args(started[0])

    assert started == [
        [
            "onboard",
            "--tenant",
            "gamma",
            "--principal-arn",
            "arn:aws:iam::222222222222:role/Upload",
            "--source-identity",
            "alice@example.org",
            "--setting",
            "TICKET_BACKEND=rebar",
        ]
    ]
    assert (args.principals, args.sources, args.settings) == (
        ["arn:aws:iam::222222222222:role/Upload"],
        ["alice@example.org"],
        ["TICKET_BACKEND=rebar"],
    )
    with pytest.raises(SystemExit):
        operator.parser().parse_args(
            ["onboard", "--tenant", "gamma", "--identity-center-group", "g"]
        )
    with pytest.raises(Exit):
        tasks_module.tenant_onboard(Context(), tenant="gamma", principal_arn=[], source_identity=[])


async def test_the_onboard_fallback_starts_onboarding_without_a_setting(monkeypatch, tmp_path):
    from services.tenant_admin import requests

    started: list[Any] = []

    async def request_operation(client, workflow, request, *, approval=None):
        started.append((workflow, request))
        return SimpleNamespace(id="tenant-gamma-onboard")

    monkeypatch.setattr(requests, "request_operation", request_operation)
    args = operator.parser().parse_args(
        ["onboard", "--tenant", "gamma", "--principal-arn", "arn:aws:iam::222222222222:role/Up"]
    )

    code = await operator.run(args, ALICE_ARN, registry=_registry(tmp_path), client=None)

    [(workflow, request)] = started
    assert code == 0 and workflow.__name__ == "TenantOnboardWorkflow"
    assert request.settings == {}


async def test_the_update_fallback_starts_the_update_with_each_named_setting(monkeypatch, tmp_path):
    from services.tenant_admin import requests

    argvs: list[list[str]] = []
    started: list[Any] = []
    monkeypatch.setattr(
        "tasks.tenant_admin.platform_command", lambda c, argv, *, local: argvs.append(argv)
    )

    async def request_operation(client, workflow, request, *, approval=None):
        started.append((workflow, request, approval))
        return SimpleNamespace(id="tenant-beta-update")

    monkeypatch.setattr(requests, "request_operation", request_operation)

    tasks_module.tenant_update(
        Context(), tenant="beta", setting=["TICKET_BACKEND=rebar", "REBAR_PROJECT="]
    )
    args = operator.parser().parse_args(argvs[0])
    code = await operator.run(args, ALICE_ARN, registry=_registry(tmp_path), client=None)

    assert argvs == [
        [
            "update",
            "--tenant",
            "beta",
            "--setting",
            "TICKET_BACKEND=rebar",
            "--setting",
            "REBAR_PROJECT=",
        ]
    ]
    [(workflow, request, approval)] = started
    assert code == 0 and approval is None
    assert workflow.__name__ == "TenantUpdateWorkflow"
    assert (request.tenant, request.actor, request.channel) == ("beta", "alice", "operator")
    assert request.settings == {"TICKET_BACKEND": "rebar", "REBAR_PROJECT": ""}
    with pytest.raises(Exit):
        tasks_module.tenant_update(Context(), tenant="beta", setting=[])


async def test_the_update_fallback_refuses_a_platform_setting_before_any_workflow(tmp_path):
    args = operator.parser().parse_args(
        ["update", "--tenant", "beta", "--setting", "LITELLM_PROXY_URL=http://elsewhere"]
    )

    with pytest.raises(operator.OperatorRefused, match="LITELLM_PROXY_URL"):
        await operator.run(args, ALICE_ARN, registry=_registry(tmp_path), client=None)


@pytest.mark.parametrize(("flag", "approve"), [("--approve", True), ("--deny", False)])
async def test_the_ci_binding_fallback_decides_as_the_verified_administrator(
    monkeypatch, tmp_path, flag, approve
):
    from services.tenant_admin import ci_bindings
    from services.tenant_admin.ci_bindings import CiBindingOutcome

    decided = []

    async def decide(client, decision):
        decided.append(decision)
        return CiBindingOutcome(reply="Bound.", applied=True)

    monkeypatch.setattr(ci_bindings, "decide_ci_binding", decide)
    args = operator.parser().parse_args(
        ["ci-binding", "--tenant", "acme", "--repository-id", "123456", flag]
    )

    code = await operator.run(args, ALICE_ARN, registry=_registry(tmp_path), client=None)

    [decision] = decided
    assert code == 0
    assert (decision.tenant, decision.repository_id, decision.approve) == (
        "acme",
        "123456",
        approve,
    )
    assert (decision.actor, decision.actor_type, decision.principal) == (
        "alice",
        "operator",
        ALICE_ARN,
    )


def test_the_ci_binding_task_passes_one_decision_to_the_operator(monkeypatch):
    started: list[list[str]] = []
    monkeypatch.setattr(
        "tasks.tenant_admin.platform_command", lambda c, argv, *, local: started.append(argv)
    )

    tasks_module.ci_binding(Context(), tenant="acme", repository_id="123456", deny=True)
    args = operator.parser().parse_args(started[0])

    assert started == [["ci-binding", "--tenant", "acme", "--repository-id", "123456", "--deny"]]
    assert (args.tenant, args.repository_id, args.approve, args.deny) == (
        "acme",
        "123456",
        False,
        True,
    )
    with pytest.raises(Exit):
        tasks_module.ci_binding(Context(), tenant="acme", repository_id="123456")
