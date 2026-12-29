from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from services.integration.slack.dispatcher import (
    GROUP_STALE_SECONDS,
    REFUSAL_EVENT,
    ApproverGroup,
    DecisionRejected,
    PostgresDecisionRecords,
    RecordedDecision,
    Refusal,
    SlackClick,
    SlackDispatcher,
    TemporalWorkflowDecisions,
    click_from_payload,
    refuse_unrouted,
)
from services.integration.slack.messages import LIMIT_ACTIONS, AlertContext, alert_buttons
from services.integration.slack.shared_app import SharedSlackApp
from services.integration.slack.tokens import (
    CI_BINDING_ALERT,
    DENY_LIMIT,
    GRANT_LIMIT,
    LIMIT_ALERT,
    ActionToken,
    alert_ref,
    park_digest,
    sign_action_token,
)
from services.orchestration.escalation import (
    REPAIR_KIND,
    SHARED_APP,
    WEBHOOK_TRANSPORT,
    Approvers,
    SlackGroup,
    SlackSettings,
    SlackUser,
)
from services.orchestration.platform_escalation import ADMIN_GROUP_SCOPE, AdminDestination
from services.orchestration.redo import ReleaseCheck
from services.orchestration.release_floor import parse_release_floor
from services.orchestration.temporal_workflows.draft_pull_request import (
    DraftPullRequestWorkflow,
    ParkDecisionOutcome,
)
from services.orchestration.webhook.admin_actions import (
    ONBOARD_VIEW,
    AdminActions,
    TemporalPlatformOperations,
)
from services.orchestration.webhook.server import shared_slack_interactivity
from services.orchestration.webhook.slack_events import follow_up_message
from services.orchestration.webhook.tenants import TenantRouting
from services.tenant_admin import TASK_QUEUE, model
from services.tenant_admin.ci_bindings import (
    CiBindingDecision,
    CiBindingDecisionWorkflow,
    CiBindingOutcome,
)
from services.tenant_admin.limit_grants import LimitDecisionOutcome, LimitGrantDecisionWorkflow
from temporalio.client import WorkflowUpdateRPCTimeoutOrCancelledError
from tests.support import hermetic_settings


@pytest.fixture(autouse=True)
def _no_release_floor(monkeypatch):
    from services.integration.slack import dispatcher
    from services.orchestration.release_floor import ReleaseFloor

    monkeypatch.setattr(dispatcher, "load_release_floor", ReleaseFloor)


KEY = b"alpha-action-key"
PARK = "intake-1a2b3c4d:review:security-review:1"
WORKFLOW = "draft-ADSER-24"


def _settings(**overrides) -> SlackSettings:
    fields = {
        "transport": "socket",
        "channel": "C-ESCALATE",
        "organization_id": "E-ORG",
        "app_id": "A-APP",
        "profile": "private",
        "content": "full",
        "allowlist": {
            "gate": Approvers(users=(SlackUser("E-ORG", "U-LEAD"), SlackUser("E-ORG", "U-OTHER"))),
            "repair": Approvers(users=(SlackUser("E-ORG", "U-OPS"),)),
        },
    }
    return SlackSettings(**{**fields, **overrides})


def _value(**overrides) -> str:
    fields = {
        "tenant": "alpha",
        "execution_id": "intake-1a2b3c4d",
        "workflow_id": WORKFLOW,
        "park_key": PARK,
        "kind": "gate",
        "actions": ("approve",),
        "expires_at": int(time.time()) + 3600,
    }
    return sign_action_token(ActionToken(**{**fields, **overrides}), KEY)


def _click(value: str | None = None, **overrides) -> SlackClick:
    fields = {
        "value": _value() if value is None else value,
        "action": "approve",
        "organization": "E-ORG",
        "user": "U-LEAD",
        "channel": "C-ESCALATE",
    }
    return SlackClick(**{**fields, **overrides})


@dataclass
class _Decisions:
    outcome: ParkDecisionOutcome | None = None
    reject: bool = False
    delay: float = 0.0
    waiting: str = ""
    applied: list[tuple] = field(default_factory=list)
    refreshed: list[tuple] = field(default_factory=list)
    release_check: ReleaseCheck | None = None

    async def release(self, workflow_id, execution_id):
        return self.release_check

    async def apply(self, workflow_id, update, args, update_id):
        self.applied.append((workflow_id, update, tuple(args), update_id))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.reject:
            raise DecisionRejected("stale")
        assert self.outcome is not None
        return self.outcome

    async def waiting_park(self, workflow_id):
        return self.waiting

    async def refresh(self, workflow_id, park_key, update_id):
        self.refreshed.append((workflow_id, park_key, update_id))
        if self.reject:
            raise DecisionRejected("stale")
        return True


@dataclass
class _Records:
    tenants: dict[str, str] = field(default_factory=lambda: {"intake-1a2b3c4d": "alpha"})
    decided: dict[str, RecordedDecision] = field(default_factory=dict)
    refusals: list = field(default_factory=list)
    groups: dict[tuple[str, str], ApproverGroup] = field(default_factory=dict)
    group_reads: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    async def workflow_tenant(self, execution_id, workflow_id):
        return self.tenants.get(execution_id)

    async def decision(self, event_id):
        return self.decided.get(event_id)

    async def record_refusal(self, refusal):
        self.refusals.append(refusal)

    async def approver_groups(self, tenant, group_ids):
        self.group_reads.append((tenant, tuple(group_ids)))
        return {
            group_id: self.groups[(tenant, group_id)]
            for group_id in group_ids
            if (tenant, group_id) in self.groups
        }


def _dispatcher(decisions=None, records=None, settings=None, tenant="alpha", bound=2.0):
    return SlackDispatcher(
        tenant=tenant,
        action_key=KEY,
        slack_settings=lambda: _settings() if settings is None else settings,
        decisions=decisions or _Decisions(),
        records=records or _Records(),
        bound_seconds=bound,
    )


ACCEPTED = ParkDecisionOutcome("approved", "slack:E-ORG/U-LEAD", "slack", applied=True)


async def test_an_allowlisted_click_applies_the_decision_to_the_tokens_park():
    decisions = _Decisions(outcome=ACCEPTED)

    result = await _dispatcher(decisions).dispatch(_click())

    assert result.refusal is None
    assert (result.decision, result.actor, result.applied) == (
        "approved",
        "slack:E-ORG/U-LEAD",
        True,
    )
    assert decisions.applied == [
        (
            WORKFLOW,
            "apply_gate_decision",
            (PARK, True, "slack:E-ORG/U-LEAD", "slack", "user"),
            f"slack-decision:alpha:{park_digest(PARK)}",
        )
    ]


async def test_a_click_from_the_retained_channel_of_the_tenant_applies_its_decision():
    decisions = _Decisions(outcome=ACCEPTED)
    dispatcher = _dispatcher(decisions)

    retained = await dispatcher.dispatch(_click(channel="C-LEFT"), retained_channel="C-LEFT")
    elsewhere = await dispatcher.dispatch(_click(channel="C-OTHER"), retained_channel="C-LEFT")

    assert retained.refusal is None and retained.actor == "slack:E-ORG/U-LEAD"
    assert elsewhere.refusal is Refusal.WORKSPACE


async def test_a_repair_click_maps_abandon_to_a_repair_decision():
    decisions = _Decisions(outcome=ParkDecisionOutcome("abandon", "x", "slack", applied=True))
    value = _value(park_key="intake-1a2b3c4d:repair:3:2", kind="repair", actions=("abandon",))

    await _dispatcher(decisions).dispatch(_click(value, action="abandon", user="U-OPS"))

    assert [(update, args[1]) for _, update, args, _ in decisions.applied] == [
        ("apply_repair_decision", False)
    ]


@pytest.mark.parametrize(
    ("click", "refusal"),
    [
        (lambda: _click(_value(tenant="beta")), Refusal.UNVERIFIED),
        (lambda: _click(sign_action_token(_token_for("beta"), b"beta-key")), Refusal.UNVERIFIED),
        (lambda: _click(_value()[:-3] + "AAA"), Refusal.UNVERIFIED),
        (lambda: _click(_value(expires_at=int(time.time()) - 5)), Refusal.EXPIRED),
        (lambda: _click(_value(park_key="")), Refusal.UNVERIFIED),
        (lambda: _click(organization="E-OTHER"), Refusal.WORKSPACE),
        (lambda: _click(channel="C-ELSEWHERE"), Refusal.WORKSPACE),
        (lambda: _click(user="U-OPS"), Refusal.NOT_ALLOWED),
        (lambda: _click(action="reject"), Refusal.NOT_PERMITTED),
    ],
)
async def test_a_click_that_fails_a_check_changes_nothing_and_is_audited(click, refusal):
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records()

    result = await _dispatcher(decisions, records).dispatch(click())

    assert result.refusal is refusal
    assert decisions.applied == []
    assert [entry.reason for entry in records.refusals] == [refusal]
    stored = repr(records.refusals[0])
    assert "v1." not in stored and "beta" not in stored and "beta" not in result.reply
    assert _names_no_command(result.reply)


def _names_no_command(reply: str) -> bool:
    return "command" not in reply.lower() and "Next step" not in reply


def _token_for(tenant: str) -> ActionToken:
    return ActionToken(tenant, "intake-1a2b3c4d", WORKFLOW, PARK, "gate", ("approve",), 2**40)


GROUP = "S0123456789"
REPAIR_PARK = "intake-1a2b3c4d:repair:3:2"


def _group(*members: str, age_seconds: float = 0) -> ApproverGroup:
    return ApproverGroup(
        members=frozenset(members),
        refreshed_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )


def _repair_click(user: str) -> SlackClick:
    value = _value(park_key=REPAIR_PARK, kind="repair", actions=("retry",))
    return _click(value, action="retry", user=user)


def _repair_settings(*approvers: SlackUser | SlackGroup) -> SlackSettings:
    users = tuple(entry for entry in approvers if isinstance(entry, SlackUser))
    groups = tuple(entry for entry in approvers if isinstance(entry, SlackGroup))
    return _settings(allowlist={"repair": Approvers(users=users, groups=groups)})


async def test_a_kind_in_channel_mode_admits_anyone_of_the_organization_in_the_channel():
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records()
    settings = _settings(allowlist={"gate": Approvers(anyone_in_channel=True)})
    dispatcher = _dispatcher(decisions, records, settings)

    admitted = await dispatcher.dispatch(_click(user="U-ANYONE"))
    connect = await dispatcher.dispatch(_click(user="U-ANYONE", organization="E-PARTNER"))

    assert admitted.refusal is None
    assert decisions.applied[0][2] == (PARK, True, "slack:E-ORG/U-ANYONE", "slack", "channel")
    assert connect.refusal is Refusal.WORKSPACE
    assert len(decisions.applied) == 1
    assert records.group_reads == []


async def test_a_named_group_admits_a_fresh_member_and_refuses_a_stale_one_as_stale():
    decisions = _Decisions(outcome=ParkDecisionOutcome("retry", "x", "slack", applied=True))
    records = _Records(groups={("alpha", GROUP): _group("U-MEMBER")})
    dispatcher = _dispatcher(decisions, records, _repair_settings(SlackGroup("E-ORG", GROUP)))

    member = await dispatcher.dispatch(_repair_click("U-MEMBER"))
    outsider = await dispatcher.dispatch(_repair_click("U-OUTSIDER"))
    records.groups[("alpha", GROUP)] = _group("U-MEMBER", age_seconds=GROUP_STALE_SECONDS + 1)
    stale = await dispatcher.dispatch(_repair_click("U-MEMBER"))
    records.groups[("alpha", GROUP)] = _group("U-MEMBER")
    refreshed = await dispatcher.dispatch(_repair_click("U-MEMBER"))

    assert member.refusal is None and refreshed.refusal is None
    assert [args[4] for _, update, args, _ in decisions.applied] == [f"group:{GROUP}"] * 2
    assert {update for _, update, _, _ in decisions.applied} == {"apply_repair_decision"}
    assert outsider.refusal is Refusal.NOT_ALLOWED
    assert stale.refusal is Refusal.GROUP_STALE
    assert "ten minutes" in stale.reply
    assert _names_no_command(stale.reply)
    assert [entry.reason for entry in records.refusals] == [
        Refusal.NOT_ALLOWED,
        Refusal.GROUP_STALE,
    ]


async def test_a_mixed_list_admits_a_named_user_whose_group_record_is_stale():
    decisions = _Decisions(outcome=ParkDecisionOutcome("retry", "x", "slack", applied=True))
    records = _Records(groups={("alpha", GROUP): _group("U-OPS", age_seconds=3600)})
    settings = _repair_settings(SlackUser("E-ORG", "U-OPS"), SlackGroup("E-ORG", GROUP))

    result = await _dispatcher(decisions, records, settings).dispatch(_repair_click("U-OPS"))

    assert result.refusal is None
    assert decisions.applied[0][2][4] == "user"
    assert records.group_reads == []


async def test_another_tenants_record_of_a_group_with_the_same_id_is_not_read():
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records(groups={("beta", GROUP): _group("U-MEMBER")})
    dispatcher = _dispatcher(decisions, records, _repair_settings(SlackGroup("E-ORG", GROUP)))

    result = await dispatcher.dispatch(_repair_click("U-MEMBER"))

    assert result.refusal is Refusal.NOT_ALLOWED
    assert records.group_reads == [("alpha", (GROUP,))]
    assert decisions.applied == []


async def test_a_token_naming_another_tenants_workflow_reaches_no_workflow():
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records(tenants={"intake-1a2b3c4d": "beta"})

    result = await _dispatcher(decisions, records).dispatch(_click())

    assert result.refusal is Refusal.UNVERIFIED
    assert decisions.applied == []


async def test_a_grid_click_with_no_workspace_team_resolves_with_the_enterprise_actor():
    payload = {
        "team": None,
        "enterprise": {"id": "E-ORG"},
        "user": {"id": "U-LEAD", "team_id": "T-WORKSPACE"},
        "channel": {"id": "C-ESCALATE"},
        "actions": [{"action_id": "approve", "value": _value()}],
    }
    decisions = _Decisions(outcome=ACCEPTED)

    result = await _dispatcher(decisions).dispatch(click_from_payload(payload))

    assert result.refusal is None
    assert decisions.applied[0][2][2] == "slack:E-ORG/U-LEAD"


async def test_a_workspace_click_takes_the_organization_from_the_users_team():
    payload = {
        "user": {"id": "U-LEAD", "team_id": "E-ORG"},
        "channel": {"id": "C-ESCALATE"},
        "actions": [{"action_id": "approve", "value": "v"}],
    }

    assert click_from_payload(payload).organization == "E-ORG"


class _Transaction:
    def __init__(self) -> None:
        self.statements: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, statement) -> object:
        self.statements.append(statement)


class _Engine:
    def __init__(self) -> None:
        self.transaction = _Transaction()

    def begin(self):
        return self.transaction


async def test_a_click_on_a_channel_no_tenant_names_is_refused_with_its_route_and_channel():
    engine = _Engine()

    result = await refuse_unrouted(
        _click(channel="C3"), PostgresDecisionRecords(engine), route="/webhook/slack/_shared"
    )

    assert result.refusal is Refusal.UNROUTED
    assert not result.accepted
    assert _names_no_command(result.reply)
    [statement] = engine.transaction.statements
    values = statement.compile().params
    assert values["event_type"] == REFUSAL_EVENT
    assert values["reason"] == Refusal.UNROUTED.value
    assert values["correlation_ids"] == {
        "tenant": "",
        "park_digest": "",
        "route": "/webhook/slack/_shared",
        "channel": "C3",
    }


async def test_a_refusal_is_audited_for_the_tenant_the_click_names():
    from services.integration.slack.dispatcher import RefusalRecord

    engine = _Engine()

    await PostgresDecisionRecords(engine).record_refusal(
        RefusalRecord(tenant="alpha", reason=Refusal.NOT_ALLOWED, organization="E", user="U")
    )

    [statement] = engine.transaction.statements
    assert statement.compile().params["tenant"] == "alpha"


class _Rows:
    def all(self):
        return []


class _Connection(_Transaction):
    async def execute(self, statement):
        self.statements.append(statement)
        return _Rows()


async def test_the_postgres_group_read_selects_only_the_named_groups_of_the_given_tenant():
    connection = _Connection()

    class _ConnectingEngine(_Engine):
        def connect(self):
            return connection

    engine = _ConnectingEngine()

    assert await PostgresDecisionRecords(engine).approver_groups("alpha", [GROUP]) == {}

    [statement] = connection.statements
    assert sorted(statement.compile().params.values(), key=str) == [[GROUP], "alpha"]


async def test_a_click_on_an_earlier_park_is_refused_and_names_the_earlier_park():
    decisions = _Decisions(reject=True, waiting="intake-1a2b3c4d:review:security-review:2")
    records = _Records()

    result = await _dispatcher(decisions, records).dispatch(_click())

    assert result.refusal is Refusal.EARLIER_PARK
    assert "earlier" in result.reply
    assert [entry.reason for entry in records.refusals] == [Refusal.EARLIER_PARK]


async def test_a_click_after_the_park_was_decided_reports_the_decision_and_its_actor():
    decided = RecordedDecision(decision="approved", actor="security-lead")
    records = _Records(
        decided={
            "intake-1a2b3c4d:HUMAN_INTERVENTION_DECISION:review:security-review:1": decided,
        }
    )

    result = await _dispatcher(_Decisions(reject=True), records).dispatch(_click())

    assert result.refusal is Refusal.ALREADY_DECIDED
    assert (result.decision, result.actor) == ("approved", "security-lead")
    assert "security-lead" in result.reply


async def test_an_update_that_outlasts_the_bound_reports_the_decision_as_unconfirmed():
    decisions = _Decisions(outcome=ACCEPTED, delay=1.0)

    result = await _dispatcher(decisions, bound=0.05).dispatch(_click())

    assert result.pending
    assert result.refusal is None
    assert "click again" in result.reply.lower()


class _StalledUpdateClient:
    def get_workflow_handle(self, workflow_id):
        return self

    async def execute_update(self, *args, **kwargs):
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError as exc:
            raise WorkflowUpdateRPCTimeoutOrCancelledError() from exc


async def test_a_temporal_update_cancelled_at_the_bound_reports_the_decision_as_unconfirmed():
    dispatcher = _dispatcher(TemporalWorkflowDecisions(_StalledUpdateClient()), bound=0.05)

    result = await dispatcher.dispatch(_click())

    assert result.pending
    assert result.refusal is None


class _RecordingUpdateClient:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def get_workflow_handle(self, workflow_id):
        return self

    async def execute_update(self, *args, **kwargs):
        self._events.append("update")
        return ParkDecisionOutcome(
            decision="approved", actor="slack:U1", actor_type="slack", applied=True
        )


async def test_a_decision_moves_its_run_first_and_still_lands_when_the_move_outlasts_the_bound():
    events: list[str] = []

    async def repin(workflow_id: str) -> None:
        await asyncio.sleep(0.2)
        events.append(f"repin {workflow_id}")

    decisions = TemporalWorkflowDecisions(_RecordingUpdateClient(events), repin=repin)
    dispatcher = _dispatcher(decisions, bound=0.05)

    result = await dispatcher.dispatch(_click())
    await asyncio.sleep(0.3)

    assert result.pending
    assert events == [f"repin {WORKFLOW}", "update"]


async def test_a_decision_still_lands_when_moving_its_run_fails():
    events: list[str] = []

    async def repin(workflow_id: str) -> None:
        events.append(f"repin {workflow_id}")
        raise RuntimeError("describe failed")

    decisions = TemporalWorkflowDecisions(_RecordingUpdateClient(events), repin=repin)

    result = await _dispatcher(decisions).dispatch(_click())

    assert not result.pending and result.refusal is None
    assert events == [f"repin {WORKFLOW}", "update"]


async def test_a_decision_no_worker_accepts_ends_pending_after_the_delivery_timeout(monkeypatch):
    from services.integration.slack import dispatcher as dispatcher_module

    class _NeverAccepted:
        def get_workflow_handle(self, workflow_id):
            return self

        async def execute_update(self, *args, **kwargs):
            await asyncio.sleep(10)

    monkeypatch.setattr(dispatcher_module, "DELIVERY_TIMEOUT_SECONDS", 0.05)
    decisions = TemporalWorkflowDecisions(_NeverAccepted())

    with pytest.raises(dispatcher_module.DecisionPending):
        await decisions.apply(WORKFLOW, "decide", [], "update-1")
    assert decisions._delivering == set()


async def test_a_tenant_without_slack_settings_takes_no_decisions():
    decisions = _Decisions(outcome=ACCEPTED)
    dispatcher = SlackDispatcher(
        tenant="alpha",
        action_key=KEY,
        slack_settings=lambda: None,
        decisions=decisions,
        records=_Records(),
    )

    result = await dispatcher.dispatch(_click())

    assert result.refusal is Refusal.DISABLED
    assert decisions.applied == []


async def test_two_clicks_on_one_park_apply_one_update_against_the_workflow():
    from temporalio.testing import WorkflowEnvironment
    from tests.unit.test_draft_pull_request_workflow import (
        SUCCESS,
        _await_park_key,
        _ci_input,
        _make_activities,
        _start_ci_worker,
    )

    activities = _make_activities(
        None,
        1,
        [],
        [],
        [],
        ci_result=SUCCESS,
        security_verdict="block",
        review_on_block={"security-review": "pause_for_human"},
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"draft-{uuid.uuid4().hex[:8]}"
        workflow_id = f"wf-{uuid.uuid4().hex[:8]}"
        async with await _start_ci_worker(env, task_queue, activities):
            handle = await env.client.start_workflow(
                DraftPullRequestWorkflow.run,
                _ci_input(run_reviews=True),
                id=workflow_id,
                task_queue=task_queue,
            )
            park_key = await _await_park_key(handle, "review")
            records = _Records(tenants={"exec-1": "alpha"})
            dispatcher = _dispatcher(TemporalWorkflowDecisions(env.client), records)
            value = _value(execution_id="exec-1", workflow_id=workflow_id, park_key=park_key)
            first, second = await asyncio.gather(
                dispatcher.dispatch(_click(value)),
                dispatcher.dispatch(_click(value, user="U-OTHER")),
            )
            await handle.result()

    assert first.decision == second.decision == "approved"
    assert first.actor == second.actor
    assert records.refusals == []


async def test_a_click_after_the_run_closed_is_refused_as_not_waiting():
    from temporalio.testing import WorkflowEnvironment
    from tests.unit.test_draft_pull_request_workflow import (
        SUCCESS,
        _await_park_key,
        _ci_input,
        _make_activities,
        _start_ci_worker,
    )

    activities = _make_activities(
        None,
        1,
        [],
        [],
        [],
        ci_result=SUCCESS,
        security_verdict="block",
        review_on_block={"security-review": "pause_for_human"},
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        task_queue = f"draft-{uuid.uuid4().hex[:8]}"
        workflow_id = f"wf-{uuid.uuid4().hex[:8]}"
        async with await _start_ci_worker(env, task_queue, activities):
            handle = await env.client.start_workflow(
                DraftPullRequestWorkflow.run,
                _ci_input(run_reviews=True),
                id=workflow_id,
                task_queue=task_queue,
            )
            park_key = await _await_park_key(handle, "review")
            await handle.signal(
                "submit_gate_decision", args=["security-review", True, "security-lead"]
            )
            await handle.result()
            records = _Records(tenants={"exec-1": "alpha"})
            dispatcher = _dispatcher(TemporalWorkflowDecisions(env.client), records)
            value = _value(execution_id="exec-1", workflow_id=workflow_id, park_key=park_key)
            result = await dispatcher.dispatch(_click(value))

    assert result.refusal is Refusal.NOT_WAITING
    assert [refusal.reason for refusal in records.refusals] == [Refusal.NOT_WAITING]


PARK_POST = (
    {"type": "section", "text": {"type": "mrkdwn", "text": "*ADSER-24* parked at security-review"}},
    {"type": "section", "text": {"type": "mrkdwn", "text": "*Reason:* review_blocked"}},
    {"type": "actions", "block_id": "adp-actions", "elements": [{"type": "button"}]},
)


@pytest.mark.parametrize(
    ("kind", "park", "action", "decision", "user", "label"),
    [
        ("gate", PARK, "approve", "approved", "U-LEAD", "Approved"),
        ("gate", PARK, "reject", "rejected", "U-LEAD", "Rejected"),
        ("repair", REPAIR_PARK, "retry", "retry", "U-OPS", "Retry requested"),
        ("repair", REPAIR_PARK, "abandon", "abandon", "U-OPS", "Abandoned"),
    ],
)
async def test_a_decided_post_keeps_its_body_and_replaces_its_buttons_with_a_mention_line(
    kind, park, action, decision, user, label
):
    actor = f"slack:E-ORG/{user}"
    decisions = _Decisions(outcome=ParkDecisionOutcome(decision, actor, "slack", applied=True))
    value = _value(park_key=park, kind=kind, actions=(action,))
    click = _click(value, action=action, user=user, message_blocks=PARK_POST)

    message = follow_up_message(await _dispatcher(decisions).dispatch(click))

    blocks = message["blocks"]
    assert message["replace_original"] is True
    assert blocks[:2] == list(PARK_POST[:2])
    assert not any(block["type"] == "actions" for block in blocks)
    assert blocks[-1]["elements"][0]["text"].startswith(f"{label} by <@{user}> at ")
    assert "slack:" not in json.dumps(blocks) and "&lt;@" not in json.dumps(blocks)


async def test_a_decided_post_without_message_blocks_renders_its_title_and_the_status_line():
    click = _click(message_text="ADSER-24 parked <now>")

    message = follow_up_message(await _dispatcher(_Decisions(outcome=ACCEPTED)).dispatch(click))

    title, line = message["blocks"]
    assert title["text"]["text"] == "*ADSER-24 parked &lt;now&gt;*"
    assert line["elements"][0]["text"].startswith("Approved by <@U-LEAD> at ")


def _expired_value(**overrides) -> str:
    return _value(expires_at=int(time.time()) - 5, **overrides)


async def test_an_approvers_expired_clicks_ask_the_run_once_a_minute_for_fresh_buttons(
    monkeypatch,
):
    from services.integration.slack import dispatcher as dispatcher_module

    monkeypatch.setattr(dispatcher_module.time, "time", lambda: 1_700_000_030.0)
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records()
    value = sign_action_token(
        ActionToken("alpha", "intake-1a2b3c4d", WORKFLOW, PARK, "gate", ("approve",), 1_000), KEY
    )

    results = [await _dispatcher(decisions, records).dispatch(_click(value)) for _ in range(3)]

    assert [result.reply for result in results] == [
        "These buttons expired. Fresh buttons are posted in this message's thread."
    ] * 3
    assert {result.refusal for result in results} == {Refusal.EXPIRED}
    assert decisions.applied == []
    assert len({update_id for _, _, update_id in decisions.refreshed}) == 1
    assert {(workflow, park) for workflow, park, _ in decisions.refreshed} == {(WORKFLOW, PARK)}
    assert {entry.park_digest for entry in records.refusals} == {park_digest(PARK)}


@pytest.mark.parametrize(
    "click",
    [
        lambda: _click(_expired_value(), user="U-OPS"),
        lambda: _click(_expired_value(), channel="C-ELSEWHERE"),
        lambda: _click(_expired_value(tenant="beta")),
    ],
)
async def test_an_expired_click_the_park_would_not_admit_is_refused_and_refreshes_nothing(click):
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records()

    result = await _dispatcher(decisions, records).dispatch(click())

    assert result.refusal is Refusal.EXPIRED
    assert result.reply == "This action has expired, so it was not applied."
    assert decisions.refreshed == []
    assert [entry.reason for entry in records.refusals] == [Refusal.EXPIRED]


async def test_an_expired_click_on_a_run_of_another_tenant_refreshes_nothing():
    decisions = _Decisions(outcome=ACCEPTED)
    records = _Records(tenants={"intake-1a2b3c4d": "beta"})

    result = await _dispatcher(decisions, records).dispatch(_click(_expired_value()))

    assert result.refusal is Refusal.EXPIRED
    assert decisions.refreshed == []
    assert [entry.reason for entry in records.refusals] == [Refusal.EXPIRED]


class _RecordingAlerts:
    def __init__(self) -> None:
        self.requests: list = []
        self.renewals: list = []

    async def act(self, request):
        from services.integration.slack.dispatcher import AlertOutcome

        self.requests.append(request)
        return AlertOutcome(reply="acted")

    async def renew(self, request):
        from services.integration.slack.dispatcher import AlertOutcome

        self.renewals.append(request)
        return AlertOutcome(reply="renewed")


def _expired_jobs_click(**overrides) -> SlackClick:
    from services.integration.slack.tokens import RESUME_JOBS, TENANT_JOBS_ALERT

    token = ActionToken(
        "alpha", "", "", "", "repair", (RESUME_JOBS,), 1_000, alert=f"{TENANT_JOBS_ALERT}:1795"
    )
    fields = {"action": RESUME_JOBS, "user": "U-OPS"}
    return _click(sign_action_token(token, KEY), **{**fields, **overrides})


@pytest.mark.parametrize(
    ("overrides", "renewed"),
    [({}, True), ({"user": "U-LEAD"}, False), ({"channel": "C-ELSEWHERE"}, False)],
    ids=["allowlisted", "not on the repair allowlist", "another channel"],
)
async def test_an_expired_tenant_jobs_click_renews_its_button_only_for_an_admitted_click(
    overrides, renewed
):
    alerts = _RecordingAlerts()
    records = _Records()
    dispatcher = SlackDispatcher(
        tenant="alpha",
        action_key=KEY,
        slack_settings=_settings,
        decisions=_Decisions(),
        records=records,
        alert_actions=alerts,
    )

    result = await dispatcher.dispatch(_expired_jobs_click(**overrides))

    assert result.refusal is Refusal.EXPIRED
    assert alerts.requests == []
    assert len(alerts.renewals) == (1 if renewed else 0)
    assert (result.reply == "renewed") is renewed
    assert [entry.reason for entry in records.refusals] == [Refusal.EXPIRED]


LIMIT_PARK = "intake-1a2b3c4d:limit:IMPLEMENTATION_MAX_COST_USD:1"


def _expired_alert_click(subject: str, park_key: str) -> SlackClick:
    from services.integration.slack.tokens import REQUEST_LIMIT, LimitRequestRef

    alert_id = LimitRequestRef(usage=3.9, park_key=park_key).alert_id
    token = ActionToken(
        "alpha",
        "intake-1a2b3c4d",
        WORKFLOW,
        "",
        "repair",
        (REQUEST_LIMIT,),
        1_000,
        alert=f"{subject}:{alert_id}",
    )
    return _click(sign_action_token(token, KEY), action=REQUEST_LIMIT, user="U-OPS")


@pytest.mark.parametrize(
    ("subject", "park_key", "reject", "refusal", "refreshed"),
    [
        ("limit_request", LIMIT_PARK, False, Refusal.EXPIRED, [(WORKFLOW, LIMIT_PARK)]),
        (
            "limit_request",
            "intake-ffffffff:limit:IMPLEMENTATION_MAX_COST_USD:1",
            False,
            Refusal.EXPIRED,
            [],
        ),
        ("run", LIMIT_PARK, False, Refusal.EXPIRED, []),
        ("limit_request", LIMIT_PARK, True, Refusal.NOT_WAITING, [(WORKFLOW, LIMIT_PARK)]),
    ],
    ids=["refreshes its park", "park of another run", "not a limit request", "park not waiting"],
)
async def test_an_expired_limit_request_click_refreshes_only_its_own_waiting_park(
    subject, park_key, reject, refusal, refreshed
):
    decisions = _Decisions(outcome=ACCEPTED, reject=reject)

    result = await _dispatcher(decisions, _Records()).dispatch(
        _expired_alert_click(subject, park_key)
    )

    assert result.refusal is refusal
    assert [(workflow, park) for workflow, park, _ in decisions.refreshed] == refreshed


async def test_an_expired_click_on_a_decided_park_gets_the_decided_refusal():
    token = ActionToken("alpha", "intake-1a2b3c4d", WORKFLOW, PARK, "gate", ("approve",), 0)
    decisions = _Decisions(reject=True)
    records = _Records(
        decided={token.decision_event_id: RecordedDecision("approved", "slack:E-ORG/U-OTHER")}
    )

    result = await _dispatcher(decisions, records).dispatch(_click(_expired_value()))

    assert result.refusal is Refusal.ALREADY_DECIDED
    assert len(decisions.refreshed) == 1


BUILD = "0.3.0.20261201000000"
OLD_BUILD = "0.3.0.20261130000000"
_DIGEST = "sha256:" + "d" * 64


def _floor(**entry):
    return parse_release_floor(
        {
            "config_version": 1,
            "floors": [
                {
                    "minimum_build": "0.3.0.20261130160000",
                    "reason": "the review gate trusted a broken semgrep",
                    "advisory": "Redo the run on the current version",
                    **entry,
                }
            ],
        },
        "release-floor.yaml",
    )


def _release(*, pinned=BUILD, output=BUILD, stage="review", offered=False, floor=None, images=()):
    resolved = floor or _floor()
    return ReleaseCheck(
        build=BUILD,
        pinned_build=pinned,
        output_build=output,
        park_stage=stage,
        floor=resolved,
        invalidated=frozenset(resolved.invalidated_stages(output, images)),
        redo_offered=offered,
        park_key=PARK,
    )


def _redo_click(**overrides) -> SlackClick:
    return _click(_value(actions=("redo",)), action="redo", **overrides)


async def test_an_approve_on_a_run_below_the_floor_is_refused_with_redo_and_reject_offered():
    decisions = _Decisions(release_check=_release(pinned=OLD_BUILD, output=OLD_BUILD))

    result = await _dispatcher(decisions).dispatch(_click())

    assert result.refusal is Refusal.BELOW_FLOOR
    assert "the review gate trusted a broken semgrep" in result.reply
    assert decisions.applied == []
    buttons = [
        b for block in result.reply_blocks if block["type"] == "actions" for b in block["elements"]
    ]
    assert [b["action_id"] for b in buttons] == ["redo", "reject"]
    reply = follow_up_message(result)
    assert reply["blocks"] == list(result.reply_blocks)


async def test_an_approve_on_a_policy_gate_whose_scanner_digest_is_invalidated_is_refused():
    floor = _floor(invalidates=[{"stage": "gates", "digests": [_DIGEST]}])
    release = _release(stage="policy", floor=floor, images=(f"semgrep:1.177.0@{_DIGEST}",))
    decisions = _Decisions(release_check=release)

    result = await _dispatcher(decisions).dispatch(_click())

    assert result.refusal is Refusal.BELOW_FLOOR
    assert "invalidates the gates output" in result.reply
    assert decisions.applied == []


async def test_a_redo_on_a_run_that_moved_sends_the_redo_update_under_the_park_update_id():
    outcome = ParkDecisionOutcome("redo", "slack:E-ORG/U-LEAD", "slack", True)
    decisions = _Decisions(outcome=outcome, release_check=_release(output=OLD_BUILD))

    result = await _dispatcher(decisions).dispatch(_redo_click())

    assert result.accepted
    ((_, update, args, sent_id),) = decisions.applied
    assert update == "apply_redo_decision"
    assert args == (PARK, "slack:E-ORG/U-LEAD", "slack", "user")
    assert sent_id == f"slack-decision:alpha:{park_digest(PARK)}"


async def test_a_redo_that_reaches_a_build_without_the_update_never_rejects_the_gate():
    decisions = _Decisions(reject=True, release_check=_release(output=OLD_BUILD))

    result = await _dispatcher(decisions).dispatch(_redo_click())

    assert result.refusal is Refusal.NOT_WAITING
    assert [update for _, update, _, _ in decisions.applied] == ["apply_redo_decision"]


async def test_a_redo_on_a_run_that_cannot_move_is_forwarded_as_a_restart():
    alerts = _RecordingAlerts()
    decisions = _Decisions(release_check=_release(pinned=OLD_BUILD, output=OLD_BUILD))
    dispatcher = _dispatcher(decisions)
    dispatcher._alert_actions = alerts

    await dispatcher.dispatch(_redo_click())

    (request,) = alerts.requests
    assert (request.subject, request.alert_id, request.action) == (
        "run",
        "intake-1a2b3c4d",
        "redo",
    )
    assert decisions.applied == []


async def test_a_redo_on_a_current_run_is_answered_that_nothing_changes():
    decisions = _Decisions(release_check=_release())

    result = await _dispatcher(decisions).dispatch(_redo_click())

    assert result.refusal is Refusal.REDO_CURRENT
    assert decisions.applied == []


async def test_a_user_outside_the_gate_allowlist_is_refused_a_redo():
    decisions = _Decisions(release_check=_release(output=OLD_BUILD))

    result = await _dispatcher(decisions).dispatch(_redo_click(user="U-STRANGER"))

    assert result.refusal is Refusal.NOT_ALLOWED
    assert decisions.applied == []


async def test_a_reject_on_a_run_that_cannot_move_is_forwarded_to_end_it():
    alerts = _RecordingAlerts()
    decisions = _Decisions(release_check=_release(pinned=OLD_BUILD, output=OLD_BUILD))
    dispatcher = _dispatcher(decisions)
    dispatcher._alert_actions = alerts

    await dispatcher.dispatch(_click(_value(actions=("reject",)), action="reject"))

    (request,) = alerts.requests
    assert (request.subject, request.action, request.park_key) == ("run", "reject", PARK)
    assert decisions.applied == []


async def test_a_reject_on_a_park_already_decided_is_not_forwarded_to_end_the_run():
    alerts = _RecordingAlerts()
    records = _Records()
    records.decided[
        ActionToken(
            "alpha", "intake-1a2b3c4d", WORKFLOW, PARK, "gate", ("reject",), 0
        ).decision_event_id
    ] = RecordedDecision("approved", "slack:E-ORG/U-OTHER")
    decisions = _Decisions(release_check=_release(pinned=OLD_BUILD, output=OLD_BUILD))
    dispatcher = _dispatcher(decisions, records)
    dispatcher._alert_actions = alerts

    result = await dispatcher.dispatch(_click(_value(actions=("reject",)), action="reject"))

    assert result.refusal is Refusal.ALREADY_DECIDED
    assert alerts.requests == []


async def test_a_redo_on_a_run_that_parked_again_is_not_forwarded_to_restart_it():
    from dataclasses import replace

    alerts = _RecordingAlerts()
    release = replace(_release(pinned=OLD_BUILD, output=OLD_BUILD), park_key=f"{PARK}-later")
    dispatcher = _dispatcher(_Decisions(release_check=release))
    dispatcher._alert_actions = alerts

    result = await dispatcher.dispatch(_redo_click())

    assert result.refusal is Refusal.EARLIER_PARK
    assert alerts.requests == []


PLATFORM_KEY = b"platform-action-key"
TENANT_KEY = "acme-action-key"
ADMIN_ORG, ADMIN_CHANNEL, TENANT_CHANNEL = "E0SHARED001", "C0ADMIN", "C0ACME"
ADMIN, OUTSIDER, TENANT_APPROVER = "U0ADMIN", "U0OUTSIDER", "U0APPROVER"
ADMIN_GROUP = "S0ADMINGRP1"
SHARED = SharedSlackApp("A0SHARED001", ADMIN_ORG, "https://slack.com/api/")
HOOK = "https://hooks.slack.com/actions/T0/1/x"
ADMINS = AdminDestination(
    slack_channel=ADMIN_CHANNEL,
    allowlist={REPAIR_KIND: Approvers(users=(SlackUser(ADMIN_ORG, ADMIN),))},
    organization_id=ADMIN_ORG,
)
GROUP_ADMINS = AdminDestination(
    slack_channel=ADMIN_CHANNEL,
    allowlist={REPAIR_KIND: Approvers(groups=(SlackGroup(ADMIN_ORG, ADMIN_GROUP, ""),))},
    organization_id=ADMIN_ORG,
)


LIMIT_REQUEST = alert_ref(LIMIT_ALERT, "req-1")


@dataclass
class _Platform:
    decisions: list = field(default_factory=list)
    ci_decisions: list = field(default_factory=list)
    started: list = field(default_factory=list)
    views: list = field(default_factory=list)

    async def decide_limit_grant(self, decision):
        self.decisions.append(decision)
        return LimitDecisionOutcome(reply="Granted 1 more.", applied=True)

    async def decide_ci_binding(self, decision):
        self.ci_decisions.append(decision)
        return CiBindingOutcome(reply="Bound.", applied=True)

    async def start(self, operation, request, approval):
        self.started.append((operation, request, approval))

    async def open_view(self, trigger_id, view):
        self.views.append((trigger_id, view))
        return True


@dataclass
class _TenantWorker:
    requests: list = field(default_factory=list)

    async def act(self, request):
        self.requests.append(request)
        raise AssertionError("an administrator decision reached a tenant worker")


@dataclass
class _AdminRecords(_Records):
    groups: dict = field(default_factory=dict)

    async def approver_groups(self, tenant, group_ids):
        return {
            group: self.groups[(tenant, group)]
            for group in group_ids
            if (tenant, group) in self.groups
        }


class _Routing:
    def tenants(self):
        return ["acme"]

    def listed_tenants(self):
        return ["acme"]


def _tenant_slack(tenant):
    return SlackSettings(
        transport=WEBHOOK_TRANSPORT,
        channel=TENANT_CHANNEL,
        organization_id=ADMIN_ORG,
        app_id=SHARED.app_id,
        profile="private",
        content="full",
        allowlist={REPAIR_KIND: Approvers(users=(SlackUser(ADMIN_ORG, TENANT_APPROVER),))},
        app=SHARED_APP,
    )


class _AdminWorld:
    def __init__(self, monkeypatch, destination=ADMINS):
        monkeypatch.setenv("ESCALATION_ACTION_KEY_ACME", TENANT_KEY)
        self.platform = _Platform()
        self.records = _AdminRecords()
        self.tenant = _TenantWorker()
        self.route = shared_slack_interactivity(
            hermetic_settings(tenants="acme"),
            cast(TenantRouting, _Routing()),
            slack=_tenant_slack,
            channel_tenant=lambda channel: "acme" if channel == TENANT_CHANNEL else None,
            shared_app=lambda: SHARED,
            decisions=cast(Any, None),
            records=self.records,
            retained_holder=_no_holder,
            alert_actions=self.tenant,
            admin=lambda: destination,
            admin_actions=AdminActions(
                action_key=PLATFORM_KEY, records=self.records, platform=self.platform
            ),
        )

    async def click(
        self,
        action=GRANT_LIMIT,
        *,
        user=ADMIN,
        key=PLATFORM_KEY,
        channel=ADMIN_CHANNEL,
        alert=LIMIT_REQUEST,
    ):
        context = AlertContext(
            tenant="acme",
            alert=alert,
            issued_at=int(time.time()),
            ttl_hours=72,
            action_key=key,
        )
        [button] = [b for b in alert_buttons(context, LIMIT_ACTIONS) if b["action_id"] == action]
        return await self.route.decide(
            {
                "type": "block_actions",
                "api_app_id": SHARED.app_id,
                "user": {"id": user, "team_id": ADMIN_ORG},
                "channel": {"id": ADMIN_CHANNEL},
                "container": {"message_ts": "300.1"},
                "actions": [{"action_id": action, "value": button["value"]}],
                "response_url": HOOK,
            }
        )

    async def command(self, text, *, user=ADMIN):
        return await self.route.decide(
            {
                "type": "slash_command",
                "api_app_id": SHARED.app_id,
                "command": "/adp-tenant",
                "text": text,
                "user_id": user,
                "team_id": ADMIN_ORG,
                "channel_id": ADMIN_CHANNEL,
                "trigger_id": "trigger-1",
                "response_url": HOOK,
            }
        )

    async def submit(self, values, *, user=ADMIN):
        await self.command("onboard", user=user)
        [(_, view)] = self.platform.views
        return await self.route.decide(
            {
                "type": "view_submission",
                "api_app_id": SHARED.app_id,
                "user": {"id": user, "team_id": ADMIN_ORG},
                "view": {
                    "callback_id": ONBOARD_VIEW,
                    "private_metadata": view["private_metadata"],
                    "state": {"values": values},
                },
            }
        )


async def _no_holder(channel):
    return None


def _reply_text(reply) -> str:
    assert reply.follow_up is not None
    return reply.follow_up.message["text"]


@pytest.mark.parametrize(("action", "approve"), [(GRANT_LIMIT, True), (DENY_LIMIT, False)])
async def test_an_administrator_limit_decision_starts_the_platform_decision_and_no_tenant_workflow(
    monkeypatch, action, approve
):
    world = _AdminWorld(monkeypatch)

    reply = await world.click(action)

    [decision] = world.platform.decisions
    assert (decision.tenant, decision.request_id, decision.approve) == ("acme", "req-1", approve)
    assert decision.principal == f"slack:{ADMIN_ORG}/{ADMIN}"
    assert (decision.channel, decision.message_ts) == (ADMIN_CHANNEL, "300.1")
    assert world.tenant.requests == [] and world.records.refusals == []
    assert _reply_text(reply) == "Granted 1 more."


@pytest.mark.parametrize(("action", "approve"), [(GRANT_LIMIT, True), (DENY_LIMIT, False)])
async def test_an_administrator_ci_binding_decision_starts_the_platform_binding_decision(
    monkeypatch, action, approve
):
    world = _AdminWorld(monkeypatch)

    reply = await world.click(action, alert=alert_ref(CI_BINDING_ALERT, "123456"))

    assert world.platform.decisions == []
    [decision] = world.platform.ci_decisions
    assert (decision.tenant, decision.repository_id, decision.approve) == (
        "acme",
        "123456",
        approve,
    )
    assert decision.principal == f"slack:{ADMIN_ORG}/{ADMIN}"
    assert (decision.channel, decision.message_ts) == (ADMIN_CHANNEL, "300.1")
    assert world.tenant.requests == [] and world.records.refusals == []
    assert _reply_text(reply) == "Bound."


async def test_a_ci_binding_decision_reaches_the_platform_workflow_on_the_management_plane_queue():
    client = _TemporalClient()
    platform = TemporalPlatformOperations(client, lambda trigger, view: True)
    decision = CiBindingDecision(
        tenant="acme",
        repository_id="123456",
        approve=True,
        actor="slack:E/U",
        actor_type="slack_admin",
    )

    await platform.decide_ci_binding(decision)

    [(run, ref, options)] = client.started
    assert run == CiBindingDecisionWorkflow.run
    assert (ref.tenant, ref.repository_id) == ("acme", "123456")
    assert options["id"] == "ci-binding-acme-123456"
    assert options["task_queue"] == TASK_QUEUE
    assert client.updates == [(CiBindingDecisionWorkflow.decide, decision)]


class _TemporalClient:
    def __init__(self):
        self.started: list = []
        self.updates: list = []

    async def start_workflow(self, run, ref, **options):
        self.started.append((run, ref, options))
        return self

    async def execute_update(self, update, decision, **options):
        self.updates.append((update, decision))
        return LimitDecisionOutcome(reply="Granted.", applied=True)


async def test_a_limit_decision_reaches_the_platform_workflow_on_the_management_plane_queue():
    client = _TemporalClient()
    platform = TemporalPlatformOperations(client, lambda trigger, view: True)
    decision = await _decision_of(platform)

    [(run, ref, options)] = client.started
    assert run == LimitGrantDecisionWorkflow.run
    assert (ref.tenant, ref.request_id) == ("acme", "req-1")
    assert options["id"] == "limit-grant-acme-req-1"
    assert options["task_queue"] == TASK_QUEUE
    assert client.updates == [(LimitGrantDecisionWorkflow.decide, decision)]


async def _decision_of(platform):
    from services.tenant_admin.limit_grants import LimitDecision

    decision = LimitDecision(
        tenant="acme", request_id="req-1", approve=True, actor="slack:E/U", actor_type="slack_admin"
    )
    await platform.decide_limit_grant(decision)
    return decision


@pytest.mark.parametrize("user", [OUTSIDER, TENANT_APPROVER], ids=["outsider", "tenant-approver"])
async def test_an_administrator_click_from_a_user_off_the_allowlist_is_refused(monkeypatch, user):
    world = _AdminWorld(monkeypatch)

    reply = await world.click(user=user)

    assert world.platform.decisions == [] and world.tenant.requests == []
    [refusal] = world.records.refusals
    assert (refusal.reason, refusal.actor_type) == (Refusal.NOT_ALLOWED, "slack_admin")
    assert "not on the approver list" in _reply_text(reply)


async def test_an_administrator_button_minted_under_a_tenant_action_key_is_refused(monkeypatch):
    world = _AdminWorld(monkeypatch)

    reply = await world.click(key=TENANT_KEY.encode())

    assert world.platform.decisions == [] and world.tenant.requests == []
    assert [refusal.reason for refusal in world.records.refusals] == [Refusal.UNVERIFIED]
    assert "could not be verified" in _reply_text(reply)


@pytest.mark.parametrize(
    ("read_age", "admitted"),
    [(timedelta(minutes=4), True), (timedelta(minutes=11), False)],
    ids=["fresh", "stale"],
)
async def test_an_administrator_group_admits_its_members_only_while_its_read_is_fresh(
    monkeypatch, read_age, admitted
):
    world = _AdminWorld(monkeypatch, destination=GROUP_ADMINS)
    world.records.groups[(ADMIN_GROUP_SCOPE, ADMIN_GROUP)] = ApproverGroup(
        frozenset({ADMIN}), datetime.now(UTC) - read_age
    )

    await world.click()

    assert bool(world.platform.decisions) is admitted
    expected = [] if admitted else [Refusal.GROUP_STALE]
    assert [refusal.reason for refusal in world.records.refusals] == expected


@pytest.mark.parametrize(
    ("text", "operation", "approves"),
    [
        ("disable beta", model.DISABLE, False),
        ("enable beta", model.ENABLE, False),
        ("remove beta", model.REMOVE, True),
        ("purge beta", model.PURGE, True),
    ],
)
async def test_an_administrator_command_starts_the_platform_operation(
    monkeypatch, text, operation, approves
):
    world = _AdminWorld(monkeypatch)

    await world.command(text)

    [(started, request, approval)] = world.platform.started
    assert (started, request.tenant, request.channel) == (operation, "beta", model.SLACK)
    assert (approval is not None) is approves
    if approval is not None:
        assert approval.principal == f"slack:{ADMIN_ORG}/{ADMIN}"


async def test_an_administrator_update_command_starts_the_update_with_its_settings(monkeypatch):
    world = _AdminWorld(monkeypatch)

    reply = await world.command("update beta TICKET_BACKEND=rebar REBAR_PROJECT=")

    [(started, request, approval)] = world.platform.started
    assert (started, request.tenant, request.channel, approval) == (
        model.UPDATE,
        "beta",
        model.SLACK,
        None,
    )
    assert request.settings == {"TICKET_BACKEND": "rebar", "REBAR_PROJECT": ""}
    assert "Updating tenant beta" in _reply_text(reply)


@pytest.mark.parametrize(
    "text",
    ["update beta LITELLM_PROXY_URL=http://elsewhere", "update beta GITHUB_TOKEN=ghp"],
)
async def test_an_administrator_update_naming_a_platform_setting_starts_nothing(monkeypatch, text):
    world = _AdminWorld(monkeypatch)

    reply = await world.command(text)

    assert world.platform.started == []
    assert "The update of tenant beta was refused" in _reply_text(reply)


async def test_an_administrator_command_from_a_user_off_the_allowlist_starts_nothing(monkeypatch):
    world = _AdminWorld(monkeypatch)

    await world.command("remove beta", user=OUTSIDER)
    await world.command("onboard", user=OUTSIDER)

    assert world.platform.started == [] and world.platform.views == []


def _field(value: str) -> dict:
    return {"value": {"type": "plain_text_input", "value": value}}


PRINCIPAL = "arn:aws:iam::222222222222:role/AWSReservedSSO_Upload_0"


async def test_the_onboarding_form_asks_only_for_the_name_principals_and_source_identities(
    monkeypatch,
):
    world = _AdminWorld(monkeypatch)

    await world.command("onboard")

    [(trigger, view)] = world.platform.views
    assert trigger == "trigger-1"
    assert [block["block_id"] for block in view["blocks"]] == [
        "tenant",
        "principal_arns",
        "source_identities",
    ]


async def test_an_onboarding_submission_starts_the_onboarding_with_its_upload_identity(
    monkeypatch,
):
    world = _AdminWorld(monkeypatch)

    reply = await world.submit(
        {
            "tenant": _field("gamma"),
            "principal_arns": _field(f"{PRINCIPAL}\n"),
            "source_identities": _field("alice@example.org\nbob@example.org"),
        }
    )

    assert reply.body == {"response_action": "clear"}
    [(operation, request, approval)] = world.platform.started
    assert (operation, request.tenant, approval) == (model.ONBOARD, "gamma", None)
    assert request.upload_identity == model.UploadIdentity(
        principal_arns=(PRINCIPAL,),
        source_identities=("alice@example.org", "bob@example.org"),
    )


@pytest.mark.parametrize(
    ("values", "block"),
    [
        (
            {
                "tenant": _field("gamma"),
                "principal_arns": _field(PRINCIPAL),
                "description": _field("x"),
            },
            "tenant",
        ),
        (
            {
                "tenant": _field("gamma"),
                "principal_arns": _field(PRINCIPAL),
                "identity_center_group": _field("g-1"),
            },
            "tenant",
        ),
        ({"tenant": _field("gamma"), "principal_arns": _field("")}, "principal_arns"),
        ({"tenant": _field("gamma"), "principal_arns": _field("alice")}, "principal_arns"),
        ({"tenant": _field("Gamma!"), "principal_arns": _field(PRINCIPAL)}, "tenant"),
    ],
    ids=["other-field", "identity-center-group", "no-principal", "not-an-arn", "bad-name"],
)
async def test_an_onboarding_submission_outside_its_fields_or_without_a_principal_is_refused(
    monkeypatch, values, block
):
    world = _AdminWorld(monkeypatch)

    reply = await world.submit(values)

    assert reply.body is not None and reply.body["response_action"] == "errors"
    assert block in reply.body["errors"]
    assert world.platform.started == []


async def test_an_onboarding_submission_without_the_forms_signature_is_refused(monkeypatch):
    world = _AdminWorld(monkeypatch)
    await world.command("onboard")
    [(_, view)] = world.platform.views

    reply = await world.route.decide(
        {
            "type": "view_submission",
            "api_app_id": SHARED.app_id,
            "user": {"id": ADMIN, "team_id": ADMIN_ORG},
            "view": {
                "callback_id": ONBOARD_VIEW,
                "private_metadata": view["private_metadata"].replace(ADMIN, OUTSIDER),
                "state": {
                    "values": {"tenant": _field("gamma"), "principal_arns": _field(PRINCIPAL)}
                },
            },
        }
    )

    assert reply.body is not None and reply.body["response_action"] == "errors"
    assert world.platform.started == []
