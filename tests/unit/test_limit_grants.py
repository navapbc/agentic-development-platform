from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from services.integration.slack.dispatcher import AlertRequest, Refusal, click_from_payload
from services.integration.slack.messages import (
    AlertContext,
    actions_block,
    limit_request_elements,
)
from services.integration.slack.tokens import (
    ACKNOWLEDGE,
    DENY_LIMIT,
    GRANT_LIMIT,
    LIMIT_ALERT,
    LIMIT_REQUEST_ALERT,
    REQUEST_LIMIT,
    LimitRequestRef,
    TokenRefused,
    alert_ref,
    verify_action_token,
)
from services.orchestration import notifications
from services.orchestration.alert_actions import TenantAlertActions
from services.orchestration.escalation import DEFAULT_TOKEN_TTL_HOURS
from services.orchestration.limit_grants import (
    DENIED,
    GRANTED,
    LIMIT_INCREASE_DENIED,
    LIMIT_INCREASE_GRANTED,
    LIMIT_INCREASE_REQUESTED,
    PERIOD_SCOPE,
    REQUESTED,
    RUN_SCOPE,
    BudgetPeriod,
    DecisionRefused,
    LimitGrant,
    LimitIncreaseRequest,
    LimitRequests,
    effective_limit,
    request_amounts,
    request_limit_increase,
    tenant_budget_period,
)
from services.orchestration.notifications import SlackPostRef
from services.tenant_admin.limit_grants import LimitDecision, LimitGrantDecisions

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
PERIOD = BudgetPeriod(
    start=datetime(2026, 11, 1, tzinfo=UTC), reset=datetime(2026, 12, 1, tzinfo=UTC)
)
ACTION_KEY = "k" * 32
PLATFORM_KEY = "p" * 32
ADMIN = "slack:T1/UADMIN"


class InMemoryLimitGrants:
    def __init__(self, grants: list[LimitGrant] | None = None) -> None:
        self.rows = {grant.request_id: grant for grant in grants or []}

    async def create(self, grant: LimitGrant) -> None:
        self.rows[grant.request_id] = grant

    async def get(self, tenant: str, request_id: str) -> LimitGrant | None:
        grant = self.rows.get(request_id)
        return grant if grant is not None and grant.tenant == tenant else None

    async def decide(
        self, tenant, request_id, *, state, approver, at, refusal=None, amount=None, expires_at=None
    ):
        grant = await self.get(tenant, request_id)
        if grant is None or grant.state != REQUESTED:
            return None
        if refusal is not None and (
            reason := refusal(grant, await self.for_limit(tenant, grant.limit_name))
        ):
            raise DecisionRefused(reason)
        decided = replace(grant, state=state, approver=approver, decided_at=at)
        if amount is not None:
            decided = replace(decided, amount=amount)
        if expires_at is not None:
            decided = replace(decided, expires_at=expires_at)
        self.rows[request_id] = decided
        return decided

    async def record_post(self, tenant: str, request_id: str, post: SlackPostRef) -> None:
        self.rows[request_id] = replace(
            self.rows[request_id],
            admin_slack_ts=post.ts,
            admin_slack_token=post.owner_token,
            admin_slack_blocks=post.blocks,
        )

    async def for_limit(self, tenant: str, limit_name: str) -> list[LimitGrant]:
        return [g for g in self.rows.values() if g.tenant == tenant and g.limit_name == limit_name]


class RecordingPosts:
    def __init__(self) -> None:
        self.updates: list[tuple[SlackPostRef, str, list[dict[str, Any]]]] = []
        self.replies: list[tuple[SlackPostRef, str]] = []

    async def update(
        self, post: SlackPostRef, *, text: str, blocks: list[dict[str, Any]], tenant: str = ""
    ) -> bool:
        self.updates.append((post, text, blocks))
        return True

    async def reply(self, post: SlackPostRef, *, text: str, tenant: str = "") -> bool:
        self.replies.append((post, text))
        return True


def _settings(**overrides: Any) -> SimpleNamespace:
    values = {
        "tenant": "acme",
        "escalation_action_key": ACTION_KEY,
        "implementation_max_cost_usd": 4.0,
        "implementation_max_tokens": 2_000_000,
        "implementation_max_llm_calls": 200,
        "run_model_budget_usd": 10.0,
        "tenant_model_budget_usd": 100.0,
        "tenant_model_budget_duration": "30d",
        "slack_platform_action_key": PLATFORM_KEY,
        "limit_grant_step_percent": 25.0,
        "limit_grant_period_percent": 100.0,
        "tenant_destruction_approvers": 2,
    }
    return SimpleNamespace(**{**values, **overrides})


def _grant(**overrides: Any) -> LimitGrant:
    values: dict[str, Any] = {
        "request_id": "req-1",
        "tenant": "acme",
        "limit_name": "IMPLEMENTATION_MAX_COST_USD",
        "scope": RUN_SCOPE,
        "amount": 1.0,
        "state": GRANTED,
        "requester": "slack:T1/UTENANT",
        "execution_id": "exec-1",
    }
    return LimitGrant(**{**values, **overrides})


def _period_grant(**overrides: Any) -> LimitGrant:
    return _grant(
        limit_name="TENANT_MODEL_BUDGET_USD",
        scope=PERIOD_SCOPE,
        execution_id="",
        period_start=PERIOD.start,
        expires_at=PERIOD.reset,
        **overrides,
    )


def test_the_effective_limit_without_a_grant_is_the_configured_limit():
    assert effective_limit(4.0, [], execution_id="exec-1", now=NOW) == 4.0


def test_a_run_grant_raises_only_its_own_execution():
    grants = [_grant(amount=1.0), _grant(request_id="req-2", amount=0.5, state=REQUESTED)]

    assert effective_limit(4.0, grants, execution_id="exec-1", now=NOW) == 5.0
    assert effective_limit(4.0, grants, execution_id="exec-2", now=NOW) == 4.0


def test_a_period_grant_raises_the_limit_until_the_period_reset():
    grants = [_period_grant(amount=20.0), _period_grant(request_id="req-2", state=DENIED)]

    assert effective_limit(100.0, grants, now=NOW) == 120.0
    assert effective_limit(100.0, grants, now=PERIOD.reset) == 100.0
    assert effective_limit(100.0, grants, now=PERIOD.reset + timedelta(days=1)) == 100.0


def test_a_grant_does_not_turn_an_unlimited_budget_into_a_limit():
    assert effective_limit(0.0, [_period_grant(amount=20.0)], now=NOW) == 0.0


@pytest.mark.parametrize("duration", ["30d", "1mo"])
def test_the_budget_period_ends_at_the_team_budget_reset(duration):
    period = tenant_budget_period({"budget_reset_at": "2026-12-01T00:00:00Z"}, duration)

    assert period == BudgetPeriod(
        start=datetime(2026, 11, 1, tzinfo=UTC), reset=datetime(2026, 12, 1, tzinfo=UTC)
    )


class _Harness:
    def __init__(self, monkeypatch, grants: list[LimitGrant] | None = None, **settings: Any):
        monkeypatch.setattr(notifications, "tenant_slack", lambda settings: None)
        self.settings = _settings(**settings)
        self.store = InMemoryLimitGrants(grants)
        self.audits: list[Any] = []

    async def audit(self, event: Any) -> None:
        self.audits.append(event)

    async def request(self, limit_name: str, amount: float, **fields: Any):
        request = LimitIncreaseRequest(
            tenant="acme",
            limit_name=limit_name,
            amount=amount,
            requester="slack:T1/UTENANT",
            usage=fields.pop("usage", 3.9),
            **fields,
        )
        return await request_limit_increase(
            request,
            settings=self.settings,
            store=self.store,
            audit=self.audit,
            now=NOW,
        )


async def test_an_in_band_request_is_recorded_for_the_administrators_without_an_alert(monkeypatch):
    harness = _Harness(monkeypatch, [_grant(request_id="old", amount=0.5)])

    outcome = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.0, execution_id="exec-1")

    assert outcome.accepted
    stored = harness.store.rows[outcome.request_id]
    assert (stored.state, stored.scope, stored.execution_id) == (REQUESTED, RUN_SCOPE, "exec-1")
    assert (stored.approver, stored.decided_at, stored.admin_slack_ts) == ("", None, "")
    [audit] = harness.audits
    assert (audit.event_type, audit.decision) == (LIMIT_INCREASE_REQUESTED, REQUESTED)


class _AlertStore(InMemoryLimitGrants):
    def __init__(self, grants: list[LimitGrant]) -> None:
        super().__init__(grants)
        self.claimed: set[str] = set()

    async def unalerted(self, since):
        return [
            grant
            for grant in self.rows.values()
            if grant.state == REQUESTED and grant.request_id not in self.claimed
        ]

    async def claim_alert(self, tenant, request_id):
        if request_id in self.claimed:
            return False
        self.claimed.add(request_id)
        return True

    async def release_alert(self, tenant, request_id):
        self.claimed.discard(request_id)


class _AdminSlack:
    def __init__(self) -> None:
        self.posts: list[tuple[str, list[dict[str, Any]]]] = []

    async def post_admin(self, *, text, blocks):
        self.posts.append((text, blocks))
        return "171.1", "owner-1"


async def test_the_platform_alerts_a_request_once_with_buttons_only_its_key_verifies():
    from services.tenant_admin.limit_grants import LimitRequestAlerts

    store = _AlertStore([_grant(request_id="old", amount=0.5), _grant(state=REQUESTED)])
    slack = _AdminSlack()
    alerts = LimitRequestAlerts(settings=_settings(), store=store, slack=slack, clock=lambda: NOW)

    assert await alerts.sweep() == 1
    assert await alerts.sweep() == 0

    [(_, blocks)] = slack.posts
    text = json.dumps(blocks)
    for line in ("*Tenant:* acme", "*Effective:* 4.5", "*Requested:* 1", "`req-1`"):
        assert line in text
    [actions] = [block for block in blocks if block["type"] == "actions"]
    assert [button["action_id"] for button in actions["elements"]] == [GRANT_LIMIT, DENY_LIMIT]
    value = actions["elements"][0]["value"]
    token = verify_action_token(value, PLATFORM_KEY.encode(), now=NOW.timestamp())
    assert (token.tenant, token.alert) == ("acme", alert_ref(LIMIT_ALERT, "req-1"))
    with pytest.raises(TokenRefused):
        verify_action_token(value, ACTION_KEY.encode(), now=NOW.timestamp())
    assert (store.rows["req-1"].admin_slack_ts, store.rows["req-1"].admin_slack_token) == (
        "171.1",
        "owner-1",
    )


async def test_a_request_is_checked_and_stored_at_the_four_places_the_store_keeps(monkeypatch):
    harness = _Harness(monkeypatch)

    outcome = await harness.request("IMPLEMENTATION_MAX_COST_USD", 0.99999, execution_id="exec-1")

    assert outcome.accepted
    assert harness.store.rows[outcome.request_id].amount == 0.9999


async def test_a_request_above_the_step_band_is_refused(monkeypatch):
    harness = _Harness(monkeypatch)

    outcome = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.5, execution_id="exec-1")

    assert not outcome.accepted
    assert "step band of 1" in outcome.reply
    assert "The configured limit IMPLEMENTATION_MAX_COST_USD must change." in outcome.reply
    assert harness.store.rows == {}
    [audit] = harness.audits
    assert (audit.event_type, audit.decision) == (LIMIT_INCREASE_REQUESTED, "refused")


async def test_a_request_above_the_run_period_band_is_refused(monkeypatch):
    granted = [_grant(request_id=f"r{n}", amount=1.0) for n in range(4)]
    harness = _Harness(monkeypatch, [*granted, _grant(request_id="other", execution_id="exec-2")])

    within = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.0, execution_id="exec-2")
    over = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.0, execution_id="exec-1")

    assert within.accepted
    assert not over.accepted
    assert "period band of 4" in over.reply and "must change" in over.reply


async def test_a_pending_request_counts_against_the_band_of_the_next_request(monkeypatch):
    pending = [_grant(request_id=f"r{n}", amount=1.0, state=REQUESTED) for n in range(4)]
    harness = _Harness(monkeypatch, pending)

    over = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.0, execution_id="exec-1")

    assert not over.accepted
    assert "4 already granted or requested" in over.reply


async def test_a_pending_request_past_its_button_lifetime_stops_holding_the_band(monkeypatch):
    stale = NOW - timedelta(hours=DEFAULT_TOKEN_TTL_HOURS)
    pending = [
        _grant(request_id=f"r{n}", amount=1.0, state=REQUESTED, created_at=stale) for n in range(4)
    ]
    harness = _Harness(monkeypatch, pending)

    outcome = await harness.request("IMPLEMENTATION_MAX_COST_USD", 1.0, execution_id="exec-1")

    assert outcome.accepted


async def test_an_approval_that_would_overrun_the_band_is_refused_and_leaves_it_pending():
    granted = [_grant(request_id=f"r{n}", amount=1.0) for n in range(4)]
    store = InMemoryLimitGrants([*granted, _grant(request_id="late", state=REQUESTED)])
    audits: list[Any] = []

    outcome = await _decisions(store, audits, RecordingPosts()).decide(
        _decision("late", GRANT_LIMIT)
    )

    assert not outcome.applied
    assert "period band of 4" in outcome.reply and "Deny this request" in outcome.reply
    assert store.rows["late"].state == REQUESTED
    assert audits == []


async def test_an_approval_counts_granted_requests_and_not_a_second_pending_one():
    store = InMemoryLimitGrants(
        [
            *(_grant(request_id=f"r{n}", amount=1.0) for n in range(3)),
            _grant(request_id="first", amount=1.0, state=REQUESTED),
            _grant(request_id="second", amount=1.0, state=REQUESTED),
        ]
    )

    outcome = await _decisions(store, [], RecordingPosts()).decide(_decision("first", GRANT_LIMIT))

    assert outcome.applied
    assert store.rows["first"].state == GRANTED


async def test_the_requester_cannot_approve_their_own_request_but_can_deny_it():
    store = InMemoryLimitGrants([_grant(request_id="own", state=REQUESTED, requester=ADMIN)])
    decisions = _decisions(store, [], RecordingPosts())

    approval = await decisions.decide(_decision("own", GRANT_LIMIT))
    assert not approval.applied
    assert "another administrator must approve it" in approval.reply
    assert store.rows["own"].state == REQUESTED

    denial = await decisions.decide(_decision("own", DENY_LIMIT))
    assert denial.applied
    assert store.rows["own"].state == DENIED


async def test_a_solo_administrator_approves_their_own_request():
    store = InMemoryLimitGrants([_grant(request_id="own", state=REQUESTED, requester=ADMIN)])
    settings = _settings(tenant_destruction_approvers=1)

    approval = await _decisions(store, [], RecordingPosts(), settings).decide(
        _decision("own", GRANT_LIMIT)
    )

    assert approval.applied
    assert (store.rows["own"].state, store.rows["own"].approver) == (GRANTED, ADMIN)


def _run_pinned(cost: float):
    async def pinned_limit(grant: LimitGrant) -> float:
        assert (grant.tenant, grant.execution_id) == ("acme", "exec-1")
        return cost

    return pinned_limit


async def _run_unanswered(grant: LimitGrant) -> float:
    raise RuntimeError("the run did not answer the query")


@pytest.mark.parametrize(
    ("pinned_limit", "configured", "effective", "band"),
    [
        (_run_pinned(0.16), "0.16", "0.66", "up to 0.04 per request"),
        (_run_unanswered, "4", "4.5", "up to 1 per request"),
    ],
)
async def test_a_run_request_alert_shows_the_limits_the_run_pinned_or_else_the_settings(
    pinned_limit, configured, effective, band
):
    from services.tenant_admin.limit_grants import LimitRequestAlerts

    store = _AlertStore([_grant(request_id="old", amount=0.5), _grant(state=REQUESTED)])
    slack = _AdminSlack()
    alerts = LimitRequestAlerts(
        settings=_settings(),
        store=store,
        slack=slack,
        clock=lambda: NOW,
        pinned_limit=pinned_limit,
    )

    assert await alerts.sweep() == 1

    [(_, blocks)] = slack.posts
    text = json.dumps(blocks)
    assert f"*Configured:* {configured}" in text
    assert f"*Effective:* {effective}" in text
    assert f"*Grant limits:* {band}" in text


@pytest.mark.parametrize(
    ("pinned_limit", "applied"), [(_run_pinned(0.16), False), (_run_unanswered, True)]
)
async def test_a_run_request_approval_is_held_to_the_band_of_the_limit_the_run_pinned(
    pinned_limit, applied
):
    store = InMemoryLimitGrants([_grant(request_id="run", amount=0.5, state=REQUESTED)])

    outcome = await _decisions(store, [], RecordingPosts(), pinned_limit=pinned_limit).decide(
        _decision("run", GRANT_LIMIT)
    )

    assert outcome.applied is applied
    assert store.rows["run"].state == (GRANTED if applied else REQUESTED)
    if not applied:
        assert "step band of 0.04" in outcome.reply


async def test_a_request_above_the_budget_period_band_is_refused(monkeypatch):
    earlier = replace(
        _period_grant(request_id="earlier", amount=90.0),
        period_start=PERIOD.start - timedelta(days=30),
        expires_at=PERIOD.start,
    )
    harness = _Harness(monkeypatch, [earlier, _period_grant(request_id="this", amount=80.0)])

    within = await harness.request("TENANT_MODEL_BUDGET_USD", 20.0, period=PERIOD)
    over = await harness.request("TENANT_MODEL_BUDGET_USD", 25.0, period=PERIOD)

    assert within.accepted
    assert harness.store.rows[within.request_id].expires_at == PERIOD.reset
    assert not over.accepted
    assert "period band of 100" in over.reply


def _decision(request_id: str, action: str, **overrides: Any) -> LimitDecision:
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Limit increase requested*"}},
        {"type": "actions", "block_id": "adp-actions", "elements": []},
    ]
    values: dict[str, Any] = {
        "tenant": "acme",
        "request_id": request_id,
        "approve": action == GRANT_LIMIT,
        "actor": ADMIN,
        "actor_type": "slack_admin",
        "basis": "user",
        "channel": "CADMIN",
        "message_ts": "171.1",
        "message_blocks": blocks,
    }
    return LimitDecision(**{**values, **overrides})


def _decisions(
    store: InMemoryLimitGrants,
    audits: list[Any],
    posts: RecordingPosts,
    settings: SimpleNamespace | None = None,
    **kwargs,
):
    async def audit(event: Any) -> None:
        audits.append(event)

    return LimitGrantDecisions(
        settings=settings or _settings(),
        store=store,
        audit=audit,
        posts=posts,
        clock=lambda: NOW,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("action", "state", "event", "line"),
    [
        (GRANT_LIMIT, GRANTED, LIMIT_INCREASE_GRANTED, "Granted by <@UADMIN>"),
        (DENY_LIMIT, DENIED, LIMIT_INCREASE_DENIED, "Denied by <@UADMIN>"),
    ],
)
async def test_an_administrator_decision_is_recorded_audited_and_shown_on_the_post(
    action, state, event, line
):
    store = InMemoryLimitGrants(
        [_grant(state=REQUESTED, admin_slack_ts="171.1", admin_slack_token="owner-1")]
    )
    audits: list[Any] = []
    posts = RecordingPosts()

    outcome = await _decisions(store, audits, posts).decide(_decision("req-1", action))
    again = await _decisions(store, audits, posts).decide(_decision("req-1", GRANT_LIMIT))

    assert outcome.applied
    assert outcome.reply.startswith(line.split()[0])
    assert (store.rows["req-1"].state, store.rows["req-1"].approver) == (state, ADMIN)
    [audit] = audits
    assert (audit.event_type, audit.actor_id, audit.actor_type) == (event, ADMIN, "slack_admin")
    [(post, _, blocks)] = posts.updates
    assert (post.ts, post.admin, post.owner_token) == ("171.1", True, "owner-1")
    assert not any(block["type"] == "actions" for block in blocks)
    assert line in json.dumps(blocks)
    assert again.refused == Refusal.ALREADY_DECIDED.value
    assert effective_limit(4.0, list(store.rows.values()), execution_id="exec-1", now=NOW) == (
        5.0 if state == GRANTED else 4.0
    )


async def test_a_tenant_worker_takes_no_limit_decision():
    store = InMemoryLimitGrants([_grant(state=REQUESTED)])
    posts = RecordingPosts()
    actions = TenantAlertActions(
        settings=SimpleNamespace(tenant="acme"),
        gate=None,
        episodes=cast(Any, None),
        ledger=cast(Any, None),
        audit=cast(Any, None),
        posts=posts,
        restart=cast(Any, None),
        validate=cast(Any, None),
        trigger_intake=cast(Any, None),
    )
    click = AlertRequest(
        tenant="acme",
        subject=LIMIT_ALERT,
        alert_id="req-1",
        action=GRANT_LIMIT,
        actor=ADMIN,
        user="UADMIN",
        basis="user",
        channel="CADMIN",
        message_ts="171.1",
        message_blocks=(),
    )

    for admin in (False, True):
        outcome = await actions.act(replace(click, admin=admin))
        assert outcome.refusal in (Refusal.NOT_PERMITTED, Refusal.NOT_ALLOWED)
    assert store.rows["req-1"].state == REQUESTED and posts.updates == []


@pytest.mark.parametrize(("action", "resumes"), [(GRANT_LIMIT, True), (DENY_LIMIT, False)])
async def test_a_grant_resumes_the_parked_run_and_a_deny_leaves_it_parked(action, resumes):
    store = InMemoryLimitGrants([_grant(state=REQUESTED)])
    resumed: list[Any] = []

    async def resume(grant: Any) -> list[str]:
        resumed.append(grant)
        return ["wf-1"]

    async def audit(event: Any) -> None:
        return None

    decisions = _decisions(store, [], RecordingPosts(), resume=resume)
    outcome = await decisions.decide(_decision("req-1", action))

    assert [(grant.request_id, grant.approver) for grant in resumed] == (
        [("req-1", ADMIN)] if resumes else []
    )
    assert ("Resumed wf-1." in outcome.reply) is resumes


async def test_a_grant_whose_resume_failed_keeps_its_post_until_a_second_click_resumes():
    store = InMemoryLimitGrants([_grant(state=REQUESTED, admin_slack_ts="171.1")])
    posts = RecordingPosts()
    attempts: list[str] = []

    async def resume(grant: Any) -> list[str]:
        attempts.append(grant.request_id)
        if len(attempts) == 1:
            raise RuntimeError("deadline exceeded")
        return ["wf-1"]

    async def audit(event: Any) -> None:
        return None

    decisions = _decisions(store, [], posts, resume=resume)

    failed = await decisions.decide(_decision("req-1", GRANT_LIMIT))
    unchanged = list(posts.updates)
    retried = await decisions.decide(_decision("req-1", GRANT_LIMIT))

    assert not failed.applied and "deadline exceeded" in failed.reply
    assert store.rows["req-1"].state == GRANTED and unchanged == []
    assert retried.applied and "Resumed wf-1." in retried.reply
    assert len(posts.updates) == 1


PARK_KEY = "exec-1:repair:IMPLEMENTATION_MAX_COST_USD:2"
LIMIT_REF = LimitRequestRef(usage=4.1, park_key=PARK_KEY)


def _limit_post(amounts: tuple[float, ...]) -> list[dict[str, Any]]:
    context = AlertContext(
        tenant="acme",
        alert=alert_ref(LIMIT_REQUEST_ALERT, LIMIT_REF.alert_id),
        issued_at=int(NOW.timestamp()),
        ttl_hours=72,
        action_key=ACTION_KEY.encode(),
        execution_id="exec-1",
        workflow_id="wf-1",
    )
    abandon = {"type": "button", "action_id": "abandon", "value": "park-token"}
    elements = [*limit_request_elements(context, amounts), abandon]
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": "parked"}},
        *actions_block(elements),
    ]


def _select_click(blocks: list[dict[str, Any]], amount: str) -> AlertRequest:
    payload = {
        "user": {"id": "UTENANT", "team_id": "T1"},
        "channel": {"id": "CTENANT"},
        "container": {"message_ts": "170.1"},
        "message": {"ts": "170.1", "blocks": blocks},
        "actions": [
            {
                "type": "static_select",
                "action_id": REQUEST_LIMIT,
                "block_id": "adp-actions",
                "selected_option": {"value": amount},
            }
        ],
    }
    click = click_from_payload(payload)
    token = verify_action_token(click.value, ACTION_KEY.encode(), now=NOW.timestamp())
    assert click.action in token.actions
    return AlertRequest(
        tenant=token.tenant,
        subject=token.alert_subject,
        alert_id=token.alert_id,
        action=click.action,
        actor=click.actor,
        user=click.user,
        basis="channel",
        channel=click.channel,
        message_ts=click.message_ts,
        message_blocks=click.message_blocks,
        execution_id=token.execution_id,
        workflow_id=token.workflow_id,
        option=click.option,
    )


@pytest.mark.parametrize(
    ("granted", "state", "offered"),
    [
        (0.0, GRANTED, (0.5, 1.0)),
        (3.5, GRANTED, (0.25, 0.5)),
        (3.5, REQUESTED, (0.25, 0.5)),
        (4.0, GRANTED, ()),
    ],
)
async def test_request_increase_offers_only_amounts_inside_the_band(
    monkeypatch, granted, state, offered
):
    prior = [_grant(request_id="old", amount=granted, state=state)] if granted else []
    harness = _Harness(monkeypatch, prior)

    amounts = await request_amounts(
        harness.settings, harness.store, "IMPLEMENTATION_MAX_COST_USD", execution_id="exec-1"
    )
    [*_, actions] = _limit_post(amounts) if amounts else [{}]

    assert amounts == offered
    if amounts:
        select, acknowledge, _ = actions["elements"]
        assert [option["value"] for option in select["options"]] == [f"{a:g}" for a in offered]
        assert [option["text"]["text"] for option in select["options"]] == [
            f"{a:g} more" for a in offered
        ]
        assert select["confirm"]["confirm"]["text"] == "Request"
        token = verify_action_token(acknowledge["value"], ACTION_KEY.encode(), now=NOW.timestamp())
        assert (acknowledge["action_id"], token.actions) == (
            ACKNOWLEDGE,
            (ACKNOWLEDGE, REQUEST_LIMIT),
        )
    for amount in offered:
        fresh = _Harness(monkeypatch, prior)
        assert (
            await fresh.request("IMPLEMENTATION_MAX_COST_USD", amount, execution_id="exec-1")
        ).accepted


async def test_a_forged_request_amount_outside_the_band_is_refused(monkeypatch):
    harness = _Harness(monkeypatch)
    requests = LimitRequests(settings=harness.settings, store=harness.store, audit=harness.audit)
    blocks = _limit_post((0.4, 1.0))

    forged = await requests.act(_select_click(blocks, "50"))
    chosen = await requests.act(_select_click(blocks, "1"))

    assert not forged.applied
    assert "The configured limit IMPLEMENTATION_MAX_COST_USD must change." in forged.reply
    assert chosen.applied
    [row] = harness.store.rows.values()
    assert (row.amount, row.execution_id, row.requester) == (1.0, "exec-1", "slack:T1/UTENANT")
    assert (row.tenant_slack_channel, row.tenant_slack_ts) == ("CTENANT", "170.1")
    refused, requested = (event.decision for event in harness.audits)
    assert (refused, requested) == ("refused", REQUESTED)


async def test_an_accepted_request_marks_the_tenant_post_and_a_refused_one_leaves_it(monkeypatch):
    harness = _Harness(monkeypatch)
    posts = RecordingPosts()
    requests = LimitRequests(
        settings=harness.settings,
        store=harness.store,
        audit=harness.audit,
        posts=posts,
        clock=lambda: NOW,
    )
    blocks = _limit_post((0.4, 1.0))

    await requests.act(_select_click(blocks, "50"))
    assert posts.updates == []
    await requests.act(_select_click(blocks, "1"))

    [(post, text, edited)] = posts.updates
    assert (post.channel, post.ts) == ("CTENANT", "170.1")
    assert text == "Increase requested by Slack user UTENANT"
    line = json.dumps(edited)
    assert "Increase requested by <@UTENANT>" in line
    assert "1 more of IMPLEMENTATION_MAX_COST_USD." in line
    [actions] = [block for block in edited if block["type"] == "actions"]
    assert [element["action_id"] for element in actions["elements"]] == ["abandon"]
    [row] = harness.store.rows.values()
    assert json.loads(row.tenant_slack_blocks) == edited


def _requested_on_tenant_post() -> LimitGrant:
    return _grant(
        state=REQUESTED,
        admin_slack_ts="171.1",
        admin_slack_token="owner-1",
        tenant_slack_channel="CTENANT",
        tenant_slack_ts="170.1",
        tenant_slack_blocks=json.dumps(_limit_post((0.4, 1.0))),
    )


async def test_a_grant_edits_the_tenant_post_replies_in_its_thread_and_resumes_the_run():
    store = InMemoryLimitGrants([_requested_on_tenant_post()])
    posts = RecordingPosts()
    resumed: list[str] = []

    async def resume(grant: LimitGrant) -> list[str]:
        resumed.append(grant.execution_id)
        return ["wf-1"]

    async def audit(event: Any) -> None:
        return None

    decisions = _decisions(store, [], posts, resume=resume)
    await decisions.decide(_decision("req-1", GRANT_LIMIT))

    admin, tenant = posts.updates
    assert (admin[0].ts, tenant[0].ts, tenant[0].admin) == ("171.1", "170.1", False)
    assert not any(block["type"] == "actions" for block in tenant[2])
    assert "Granted by <@UADMIN>" in json.dumps(tenant[2])
    [(post, text)] = posts.replies
    assert (post.channel, post.ts) == ("CTENANT", "170.1")
    assert (
        text
        == "Granted 1 more of IMPLEMENTATION_MAX_COST_USD by Slack user UADMIN. The run resumes."
    )
    assert resumed == ["exec-1"]


async def test_a_deny_keeps_abandon_on_the_tenant_post_and_tells_the_tenant_in_its_thread():
    store = InMemoryLimitGrants([_requested_on_tenant_post()])
    posts = RecordingPosts()
    audits: list[Any] = []

    await _decisions(store, audits, posts).decide(_decision("req-1", DENY_LIMIT))

    _, (post, _, blocks) = posts.updates
    [actions] = [block for block in blocks if block["type"] == "actions"]
    assert [element["action_id"] for element in actions["elements"]] == ["abandon"]
    assert "Denied by <@UADMIN>" in json.dumps(blocks)
    assert blocks.index(actions) == len(blocks) - 1
    [(replied, text)] = posts.replies
    assert replied == post
    assert "The run stays parked. Press Abandon to end it." in text


@pytest.mark.parametrize("state", [GRANTED, DENIED])
async def test_an_operator_decision_edits_the_administrators_post_and_audits_the_operator(state):
    store = InMemoryLimitGrants(
        [_grant(state=REQUESTED, admin_slack_ts="171.1", admin_slack_token="owner-1")]
    )
    audits: list[Any] = []
    posts = RecordingPosts()

    outcome = await _decisions(store, audits, posts).decide(
        LimitDecision(
            tenant="acme",
            request_id="req-1",
            approve=state == GRANTED,
            actor="jrobinson",
            actor_type="operator",
            basis="command",
        )
    )

    assert outcome.applied
    assert store.rows["req-1"].state == state
    [(post, _, _), *_] = posts.updates
    assert (post.ts, post.admin, post.owner_token) == ("171.1", True, "owner-1")
    [audit] = audits
    assert (audit.actor_type, audit.actor_id) == ("operator", "jrobinson")
    assert audit.event_type == (
        LIMIT_INCREASE_GRANTED if state == GRANTED else LIMIT_INCREASE_DENIED
    )


class _StatementEngine:
    """Capture each statement and answer every read with ``rows``."""

    def __init__(self, rows: list[Any] | None = None) -> None:
        self.statements: list[Any] = []
        self._rows = rows or []

    def _connection(self):
        engine = self

        class _Connection:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def execute(self, statement):
                engine.statements.append(statement)
                return SimpleNamespace(
                    first=lambda: engine._rows[0] if engine._rows else None,
                    all=lambda: list(engine._rows),
                )

        return _Connection()

    def begin(self):
        return self._connection()

    def connect(self):
        return self._connection()


def _sql(statement) -> str:
    from sqlalchemy.dialects import postgresql

    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


async def test_the_postgres_store_records_the_admin_post_apart_from_the_grant():
    from services.orchestration.limit_grants import PostgresLimitGrants

    engine = _StatementEngine()
    post = SlackPostRef("CADMIN", "171.1", admin=True, owner_token="owner-1", blocks="[]")

    await PostgresLimitGrants(engine).record_post("acme", "req-1", post)

    [statement] = engine.statements
    sql = _sql(statement)
    assert sql.startswith("INSERT INTO agent_platform.admin_posts")
    assert "ON CONFLICT (tenant, subject_kind, subject_id) DO UPDATE" in sql
    for value in ("'acme'", "'limit_grant'", "'req-1'", "'CADMIN'", "'171.1'", "'owner-1'"):
        assert value in sql


async def test_the_postgres_store_reads_a_grant_with_its_admin_post():
    from services.orchestration.limit_grants import PostgresLimitGrants

    row = SimpleNamespace(
        request_id="req-1",
        tenant="acme",
        limit_name="RUN_MODEL_BUDGET_USD",
        scope=RUN_SCOPE,
        amount=5,
        state=REQUESTED,
        requester="u",
        execution_id="exec-1",
        period_start=None,
        approver="",
        created_at=None,
        decided_at=None,
        expires_at=None,
        tenant_slack_channel="",
        tenant_slack_ts="",
        tenant_slack_blocks="",
        admin_slack_ts="171.1",
        admin_slack_token="owner-1",
        admin_slack_blocks="[]",
    )
    engine = _StatementEngine([row])

    grant = await PostgresLimitGrants(engine).get("acme", "req-1")

    assert grant is not None
    assert (grant.admin_slack_ts, grant.admin_slack_token) == ("171.1", "owner-1")
    sql = _sql(engine.statements[0])
    assert "LEFT OUTER JOIN agent_platform.admin_posts" in sql
    assert "agent_platform.admin_posts.subject_kind = 'limit_grant'" in sql


async def test_a_budget_grant_takes_its_amount_and_expiry_from_the_decision_not_the_request():
    forged = NOW + timedelta(days=400)
    store = InMemoryLimitGrants(
        [replace(_period_grant(state=REQUESTED, amount=20.0), expires_at=forged)]
    )
    raised: list[str] = []

    async def team_limits(tenant: str) -> None:
        raised.append(tenant)

    decisions = _decisions(store, [], RecordingPosts(), team_limits=team_limits)
    over = await decisions.decide(_decision("req-1", GRANT_LIMIT, amount=25.0))
    granted = await decisions.decide(_decision("req-1", GRANT_LIMIT, amount=10.0))

    assert not over.applied and over.refused
    grant = store.rows["req-1"]
    assert granted.applied and grant.state == GRANTED
    assert (grant.amount, grant.expires_at) == (10.0, NOW + timedelta(days=30))
    assert granted.expires_at == (NOW + timedelta(days=30)).isoformat()
    assert raised == ["acme"]


async def test_the_decision_workflow_decides_once_and_lowers_the_budget_when_the_grant_expires():
    from services.tenant_admin.limit_grants import (
        LimitGrantActivities,
        LimitGrantDecisionWorkflow,
        limit_workflow_id,
    )
    from services.tenant_admin.requests import decide_limit_grant
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    store = InMemoryLimitGrants([_period_grant(state=REQUESTED, amount=20.0)])
    raised: list[str] = []

    async def team_limits(tenant: str) -> None:
        raised.append(tenant)

    decisions = LimitGrantDecisions(
        settings=_settings(),
        store=store,
        audit=_ignore,
        posts=RecordingPosts(),
        team_limits=team_limits,
    )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="tenant-admin",
            workflows=[LimitGrantDecisionWorkflow],
            activities=LimitGrantActivities(decisions, team_limits).all(),
        ),
    ):
        first = await decide_limit_grant(env.client, _decision("req-1", GRANT_LIMIT))
        again = await decide_limit_grant(env.client, _decision("req-1", DENY_LIMIT))
        assert raised == ["acme"]
        handle = env.client.get_workflow_handle(limit_workflow_id("acme", "req-1"))
        await env.sleep(timedelta(days=31))
        assert await handle.result() == "decided"

    assert first.applied and store.rows["req-1"].state == GRANTED
    assert again.refused == Refusal.ALREADY_DECIDED.value
    assert raised == ["acme", "acme"]


async def _decide_in_workflow(
    grant: LimitGrant, action: str, *, resume_fails: bool, monkeypatch=None
) -> tuple[Any, str, list[str], Any]:
    """Decide one request through its decision workflow, with the grant expiry patch off when
    a monkeypatch is given, and return the outcome, the result, the raises, and the history."""
    from services.tenant_admin.limit_grants import (
        GRANT_EXPIRY_PATCH,
        LimitGrantActivities,
        LimitGrantDecisionWorkflow,
        limit_workflow_id,
    )
    from services.tenant_admin.requests import decide_limit_grant
    from temporalio import workflow
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    store = InMemoryLimitGrants([grant])
    raised: list[str] = []

    async def team_limits(tenant: str) -> None:
        raised.append(tenant)

    async def resume(grant: LimitGrant) -> list[str]:
        if resume_fails:
            raise RuntimeError("deadline exceeded")
        return ["wf-1"]

    decisions = LimitGrantDecisions(
        settings=_settings(),
        store=store,
        audit=_ignore,
        posts=RecordingPosts(),
        resume=resume,
        team_limits=team_limits,
        clock=lambda: NOW,
    )
    if monkeypatch is not None:
        patched = workflow.patched
        monkeypatch.setattr(
            workflow, "patched", lambda name: name != GRANT_EXPIRY_PATCH and patched(name)
        )
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue="tenant-admin",
            workflows=[LimitGrantDecisionWorkflow],
            activities=LimitGrantActivities(decisions, team_limits).all(),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        outcome = await decide_limit_grant(env.client, _decision("req-1", action))
        handle = env.client.get_workflow_handle(limit_workflow_id("acme", "req-1"))
        await env.sleep(timedelta(days=31))
        result = await handle.result()
        history = await handle.fetch_history()
    return outcome, result, raised, history


@pytest.mark.parametrize("resume_fails", [True, False], ids=["resume failed", "resumed"])
async def test_a_period_grant_lowers_the_budget_at_its_expiry_whether_or_not_its_runs_resumed(
    resume_fails,
):
    outcome, result, raised, _ = await _decide_in_workflow(
        _period_grant(state=REQUESTED, amount=20.0), GRANT_LIMIT, resume_fails=resume_fails
    )

    assert outcome.applied is not resume_fails
    assert result == "decided"
    assert raised == ["acme", "acme"]


@pytest.mark.parametrize(
    ("grant", "action", "resume_fails"),
    [
        (_grant(state=REQUESTED), GRANT_LIMIT, True),
        (_period_grant(state=REQUESTED, amount=20.0), DENY_LIMIT, False),
    ],
    ids=["run grant whose resume failed", "deny"],
)
async def test_a_decision_that_raised_no_budget_ends_its_workflow_without_a_revert(
    grant, action, resume_fails
):
    _, result, raised, _ = await _decide_in_workflow(grant, action, resume_fails=resume_fails)

    assert result == "decided"
    assert raised == []


async def test_a_decision_workflow_without_the_grant_expiry_patch_keeps_its_wait_and_replays(
    monkeypatch,
):
    from services.tenant_admin.limit_grants import GRANT_EXPIRY_PATCH, LimitGrantDecisionWorkflow
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner

    with monkeypatch.context() as unpatched:
        _, result, raised, history = await _decide_in_workflow(
            _period_grant(state=REQUESTED, amount=20.0),
            GRANT_LIMIT,
            resume_fails=True,
            monkeypatch=unpatched,
        )

    markers = {
        payload.data.decode()
        for event in history.events
        if event.HasField("marker_recorded_event_attributes")
        for payloads in event.marker_recorded_event_attributes.details.values()
        for payload in payloads.payloads
    }
    assert not any(GRANT_EXPIRY_PATCH in marker for marker in markers)
    assert result == "undecided"
    assert raised == ["acme"]
    replayed = await Replayer(
        workflows=[LimitGrantDecisionWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert replayed.replay_failure is None


async def _ignore(event: Any) -> None:
    return None
