"""Administrator decisions on the limit increases tenants request, run in the management plane.

A tenant records a request in limit_grants, and a tenant role may write nothing else there. The
management plane alerts the administrators of each request it has not alerted yet, with Approve
and Deny buttons signed under the platform action key, so only the inbound webhook and the
management plane can mint a decision. A click, or the operator fallback, reaches the
LimitGrantDecisionWorkflow of the request in the platform namespace as its decide update, whose
activity writes the decision under the management plane's platform database role.

The decided amount and expiry come from the decision and platform settings, never from what the
request stored. Approve grants the requested amount, or the smaller amount the operator names,
and is refused outside the grant band. A period grant expires one TENANT_MODEL_BUDGET_DURATION
after the decision, or at the reset the request named when that is earlier. A grant of the
tenant model budget raises the tenant's team budget through the tenant broker's team limits
route, and the workflow applies the team limits again once the grant expires.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from services.integration.slack.dispatcher import Refusal
    from services.integration.slack.messages import (
        LIMIT_ACTIONS,
        AlertContext,
        PostState,
        actor_words,
        alert_buttons,
        labeled_blocks,
        status_blocks,
    )
    from services.integration.slack.tokens import LIMIT_ALERT, alert_ref
    from services.orchestration.limit_grants import (
        _DURATION,
        _UNIT_SECONDS,
        DENIED,
        GRANTED,
        LIMIT_INCREASE_DENIED,
        LIMIT_INCREASE_GRANTED,
        PERIOD_SCOPE,
        REQUESTED,
        RUN_SCOPE,
        Band,
        DecisionRefused,
        GrantRefusal,
        LimitGrant,
        LimitGrants,
        PostgresLimitGrants,
        _amount,
        _held,
        configured_limit,
        effective_limit,
        effective_value,
        stored_amount,
    )
    from services.orchestration.notifications import SlackPostRef, stored_blocks
    from services.orchestration.temporal_activities.persistence import AuditEvent

log = logging.getLogger(__name__)

WORKFLOW = "LimitGrantDecisionWorkflow"
DECIDE_UPDATE = "decide_limit_grant"
DECIDE_ACTIVITY = "decide_limit_grant"
TEAM_LIMITS_ACTIVITY = "apply_granted_team_limits"
GRANT_EXPIRY_PATCH = "limit-grant-expiry-after-failed-resume"
LIMIT_ALERT_TITLE = "Limit increase requested"
TENANT_BUDGET = "TENANT_MODEL_BUDGET_USD"
SWEEP_SECONDS = 15.0
PLATFORM_TOKEN_TTL_HOURS = 72
DECISION_WINDOW = timedelta(hours=PLATFORM_TOKEN_TTL_HOURS)
_DECISION_STATES = {GRANTED: PostState.GRANTED, DENIED: PostState.DENIED}
_DECISION_EVENTS = {GRANTED: LIMIT_INCREASE_GRANTED, DENIED: LIMIT_INCREASE_DENIED}
_DENIED_KEEPS = frozenset({PostState.ABANDONED.value})
_STEP = timedelta(minutes=5)
_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1), maximum_attempts=5)
SOLO_APPROVERS = 1

PinnedLimit = Callable[[LimitGrant], Awaitable[float | None]]
"""Read the configured limit a run-scoped request's run pinned at its start, or None."""


async def request_configured_limit(
    settings: Any, grant: LimitGrant, pinned_limit: PinnedLimit | None
) -> float:
    """Return the configured limit a request is measured against.

    A run-scoped request is measured against the limit its run pinned at its start, and against
    the current setting when the run does not answer.
    """
    if grant.scope == RUN_SCOPE and grant.execution_id and pinned_limit is not None:
        try:
            pinned = await pinned_limit(grant)
        except Exception as exc:  # noqa: BLE001  a run that does not answer falls back to settings
            log.warning("reading the pinned limits of run %s failed: %s", grant.execution_id, exc)
            pinned = None
        if pinned is not None:
            return pinned
    return configured_limit(settings, grant.limit_name)


@dataclass
class LimitGrantRef:
    tenant: str
    request_id: str


@dataclass
class LimitDecision:
    """An administrator's Approve or Deny of one request.

    A Slack click carries the post it was made on. An operator command carries none, and the
    decision edits the administrators' post of the request. ``amount`` zero approves the
    requested amount.
    """

    tenant: str
    request_id: str
    approve: bool
    actor: str
    actor_type: str
    principal: str = ""
    basis: str = ""
    channel: str = ""
    message_ts: str = ""
    message_blocks: list[dict[str, Any]] = field(default_factory=list)
    amount: float = 0.0


@dataclass
class LimitDecisionOutcome:
    reply: str
    applied: bool = False
    refused: str = ""
    expires_at: str = ""
    """When the tenant budget a period grant raised lapses, as ISO 8601."""
    granted: bool = False
    """The grant took effect, even when resuming its parked runs failed."""


def limit_workflow_id(tenant: str, request_id: str) -> str:
    return f"limit-grant-{tenant}-{request_id}"


def add_duration(moment: datetime, duration: str) -> datetime | None:
    """Return ``moment`` one TENANT_MODEL_BUDGET_DURATION later, or None for a duration this
    does not read."""
    matched = _DURATION.match(duration.strip())
    if matched is None:
        return None
    count, unit = int(matched.group(1)), matched.group(2)
    if unit != "mo":
        return moment + timedelta(seconds=count * _UNIT_SECONDS[unit])
    year, month = divmod(moment.year * 12 + moment.month - 1 + count, 12)
    day = min(moment.day, calendar.monthrange(year, month + 1)[1])
    return moment.replace(year=year, month=month + 1, day=day)


class LimitGrantDecisions:
    """Take an administrator's Approve or Deny of a limit increase."""

    def __init__(
        self,
        *,
        settings: Any,
        store: LimitGrants,
        audit: Callable[[AuditEvent], Awaitable[Any]],
        posts: Any,
        resume: Callable[[LimitGrant], Awaitable[Sequence[str]]] | None = None,
        team_limits: Callable[[str], Awaitable[None]] | None = None,
        pinned_limit: PinnedLimit | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._store = store
        self._audit = audit
        self._posts = posts
        self._resume = resume
        self._team_limits = team_limits
        self._pinned_limit = pinned_limit
        self._clock = clock

    async def decide(self, decision: LimitDecision) -> LimitDecisionOutcome:
        at = self._clock()
        existing = await self._store.get(decision.tenant, decision.request_id)
        if existing is None:
            return LimitDecisionOutcome(
                reply="The request names no limit increase of this tenant.",
                refused=Refusal.NOT_PERMITTED.value,
            )
        state = GRANTED if decision.approve else DENIED
        amount: float | None = None
        expires_at: datetime | None = None
        if decision.approve and existing.state == REQUESTED:
            amount = stored_amount(decision.amount) if decision.amount else existing.amount
            if not 0 < amount <= existing.amount:
                return LimitDecisionOutcome(
                    reply=f"An approval grants more than zero and at most the "
                    f"{_amount(existing.amount)} requested.",
                    refused=Refusal.NOT_PERMITTED.value,
                )
            if existing.scope == PERIOD_SCOPE:
                expires_at = self._expiry(existing, at)
                if expires_at is None:
                    return LimitDecisionOutcome(
                        reply="TENANT_MODEL_BUDGET_DURATION is not a duration the platform "
                        "reads, so a budget grant has no expiry. Fix the platform setting.",
                        refused=Refusal.NOT_PERMITTED.value,
                    )
        refusal = None
        if decision.approve:
            configured = await request_configured_limit(
                self._settings, existing, self._pinned_limit
            )
            refusal = self._grant_refusal(decision.actor, amount, configured)
        try:
            decided = await self._store.decide(
                decision.tenant,
                decision.request_id,
                state=state,
                approver=decision.actor,
                at=at,
                refusal=refusal,
                amount=amount,
                expires_at=expires_at,
            )
        except DecisionRefused as exc:
            return LimitDecisionOutcome(reply=str(exc), refused="band")
        if decided is None:
            current = await self._store.get(decision.tenant, decision.request_id) or existing
            if current.state == GRANTED and self._resume is not None:
                resumed, failure = await self._resume_parked(current)
                if resumed or failure:
                    return await self._granted(decision, current, at, resumed, failure)
            return LimitDecisionOutcome(
                reply=f"This request is already {current.state} by "
                f"{actor_words(current.approver)}.",
                refused=Refusal.ALREADY_DECIDED.value,
            )
        await self._record(decision, decided)
        if decided.state == GRANTED:
            resumed, failure = await self._resume_parked(decided)
            return await self._granted(decision, decided, at, resumed, failure)
        await self._edit_post(decision, decided, at)
        await self._notify_tenant(decided, decision.actor, at)
        return LimitDecisionOutcome(
            reply=f"Denied {_amount(decided.amount)} more of {decided.limit_name} "
            f"for {decided.tenant}.",
            applied=True,
        )

    def _expiry(self, grant: LimitGrant, at: datetime) -> datetime | None:
        bound = add_duration(at, str(self._settings.tenant_model_budget_duration))
        if bound is None:
            return None
        if grant.expires_at is not None and at < grant.expires_at < bound:
            return grant.expires_at
        return bound

    def _grant_refusal(self, actor: str, amount: float | None, configured: float) -> GrantRefusal:
        """Refuse an approval by the request's own requester, unless the platform runs with one
        administrator, or one that overruns the band of ``configured``.

        Two requests can each pass the band while both are pending, so the grant counts only
        what the same scope already holds as granted.
        """
        solo = int(self._settings.tenant_destruction_approvers) == SOLO_APPROVERS

        def refusal(grant: LimitGrant, grants: Sequence[LimitGrant]) -> str:
            if actor[:128] == grant.requester and not solo:
                return (
                    f"{actor_words(actor)} requested this increase, so another administrator "
                    "must approve it. Deny this request to withdraw it."
                )
            granted = _held(
                grants,
                grant.scope,
                execution_id=grant.execution_id,
                period_start=grant.period_start,
                states=frozenset({GRANTED}),
                exclude=grant.request_id,
            )
            band = Band.from_settings(self._settings).refusal(
                configured,
                grant.amount if amount is None else amount,
                granted,
            )
            return f"{band} Deny this request, or change the configured limit." if band else ""

        return refusal

    async def _resume_parked(self, grant: LimitGrant) -> tuple[Sequence[str], str]:
        """The runs the grant resumed, or why resuming them failed."""
        if self._resume is None:
            return (), ""
        try:
            return await self._resume(grant), ""
        except Exception as exc:  # noqa: BLE001
            log.warning("resuming the runs of limit grant %s failed: %s", grant.request_id, exc)
            return (), str(exc) or type(exc).__name__

    async def _granted(
        self,
        decision: LimitDecision,
        grant: LimitGrant,
        at: datetime,
        resumed: Sequence[str],
        failure: str,
    ) -> LimitDecisionOutcome:
        """Answer a grant, moving its posts to the decision only once its parked runs resumed.

        A failed resume leaves the posts and their Approve button as they were, so a second
        Approve resumes the runs the first one missed.
        """
        if grant.scope == PERIOD_SCOPE and self._team_limits is not None:
            await self._team_limits(grant.tenant)
        granted = f"Granted {_amount(grant.amount)} more of {grant.limit_name} for {grant.tenant}."
        expires = grant.expires_at.isoformat() if grant.expires_at is not None else ""
        if failure:
            return LimitDecisionOutcome(
                reply=f"{granted} Resuming its parked runs failed ({failure}). Press Approve "
                "again to resume them.",
                expires_at=expires,
                granted=True,
            )
        await self._edit_post(decision, grant, at)
        await self._notify_tenant(grant, grant.approver, at)
        reply = f"{granted} Resumed {', '.join(resumed)}." if resumed else granted
        return LimitDecisionOutcome(reply=reply, applied=True, expires_at=expires, granted=True)

    async def _edit_post(self, decision: LimitDecision, grant: LimitGrant, at: datetime) -> None:
        message_ts = decision.message_ts or grant.admin_slack_ts
        if not message_ts:
            return
        owner_token = grant.admin_slack_token if message_ts == grant.admin_slack_ts else ""
        post = SlackPostRef(decision.channel, message_ts, admin=True, owner_token=owner_token)
        blocks = list(decision.message_blocks) or stored_blocks(grant.admin_slack_blocks) or []
        await self._posts.update(
            post,
            text=f"{LIMIT_ALERT_TITLE}. {grant.state.capitalize()} by "
            f"{actor_words(decision.actor)}",
            blocks=status_blocks(
                blocks, _DECISION_STATES[grant.state], actor=decision.actor, at=at
            ),
        )

    async def _notify_tenant(self, grant: LimitGrant, actor: str, at: datetime) -> None:
        """Move the tenant post the request was made on to the decision, and reply in its thread.

        A grant removes the post's buttons. A denial leaves the run parked, so the post keeps
        Abandon.
        """
        if not grant.tenant_slack_ts:
            return
        post = SlackPostRef(grant.tenant_slack_channel, grant.tenant_slack_ts)
        granted = grant.state == GRANTED
        verb = "Granted" if granted else "Denied"
        blocks = stored_blocks(grant.tenant_slack_blocks)
        if blocks:
            await self._posts.update(
                post,
                text=f"{verb} by {actor_words(actor)}",
                blocks=status_blocks(
                    blocks,
                    _DECISION_STATES[grant.state],
                    actor=actor,
                    at=at,
                    keep=frozenset() if granted else _DENIED_KEEPS,
                ),
                tenant=grant.tenant,
            )
        run = grant.scope == RUN_SCOPE
        if granted:
            effect = "The run resumes." if run else "The parked runs resume."
        elif run:
            effect = "The run stays parked. Press Abandon to end it."
        else:
            effect = "The configured limit must change for more."
        await self._posts.reply(
            post,
            text=f"{verb} {_amount(grant.amount)} more of {grant.limit_name} by "
            f"{actor_words(actor)}. {effect}",
            tenant=grant.tenant,
        )

    async def _record(self, decision: LimitDecision, grant: LimitGrant) -> None:
        event = _DECISION_EVENTS[grant.state]
        await self._audit(
            AuditEvent(
                event_id=f"{grant.tenant}:{event}:{grant.request_id}",
                tenant=grant.tenant,
                task_id="",
                execution_id=grant.execution_id or f"limit:{grant.tenant}",
                event_type=event,
                decision=grant.state,
                actor_type=decision.actor_type,
                actor_id=decision.actor,
                correlation_ids={
                    "tenant": grant.tenant,
                    "request_id": grant.request_id,
                    "limit": grant.limit_name,
                    "scope": grant.scope,
                    "amount": grant.amount,
                    "expires_at": grant.expires_at.isoformat() if grant.expires_at else "",
                    "basis": decision.basis,
                    "principal": decision.principal,
                },
            )
        )


def limit_alert_message(
    settings: Any, grant: LimitGrant, *, configured: float, effective: float, issued_at: int
) -> tuple[str, list[dict[str, Any]], str]:
    """Return the administrators' alert of a request as its text, Slack blocks, and email body.

    Its buttons are signed under the platform action key, and none are offered without it.
    """
    band = Band.from_settings(settings)
    lines = [
        ("Tenant", grant.tenant),
        ("Limit", grant.limit_name),
        ("Scope", f"run {grant.execution_id}" if grant.scope == RUN_SCOPE else "budget period"),
        ("Configured", _amount(configured)),
        ("Effective", _amount(effective)),
        ("Requested", _amount(grant.amount)),
        ("Grant limits", band.describe(configured)),
        ("Requester", actor_words(grant.requester)),
        ("Request ID", f"`{grant.request_id}`"),
    ]
    key = str(getattr(settings, "slack_platform_action_key", "") or "")
    context = (
        AlertContext(
            tenant=grant.tenant,
            alert=alert_ref(LIMIT_ALERT, grant.request_id),
            issued_at=issued_at,
            ttl_hours=PLATFORM_TOKEN_TTL_HOURS,
            action_key=key.encode(),
        )
        if key
        else None
    )
    text = f"{LIMIT_ALERT_TITLE} by {grant.tenant}"
    body = "\n".join(f"{label}: {value}" for label, value in lines)
    email = (
        f"{body}\n\nApprove or deny the request from the administrator Slack channel, or with "
        f"`inv limit-grant --approve --request-id {grant.request_id} --tenant {grant.tenant}`."
    )
    blocks = labeled_blocks(LIMIT_ALERT_TITLE, lines, alert_buttons(context, LIMIT_ACTIONS))
    return text, blocks, email


class PlatformLimitGrants(PostgresLimitGrants):
    """The limit grant store as the management plane reads it, with the requests it has not yet
    alerted the administrators of."""

    async def unalerted(self, since: datetime) -> list[LimitGrant]:
        from database.models.schema import admin_posts, limit_grants
        from sqlalchemy import select

        from services.orchestration.admin_posts import LIMIT_GRANT_POST, with_admin_post

        stmt = (
            select(limit_grants.c.tenant, limit_grants.c.request_id)
            .select_from(with_admin_post(limit_grants, LIMIT_GRANT_POST, limit_grants.c.request_id))
            .where(limit_grants.c.state == REQUESTED)
            .where(limit_grants.c.created_at >= since)
            .where(admin_posts.c.tenant.is_(None))
            .order_by(limit_grants.c.created_at)
        )
        async with self._get_engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
        grants = [await self.get(row.tenant, row.request_id) for row in rows]
        return [grant for grant in grants if grant is not None]

    async def claim_alert(self, tenant: str, request_id: str) -> bool:
        """Mark the request as alerted, and return False when another sweep already did."""
        from database.models.schema import admin_posts
        from sqlalchemy.dialects.postgresql import insert

        from services.orchestration.admin_posts import LIMIT_GRANT_POST

        stmt = (
            insert(admin_posts)
            .values(tenant=tenant, subject_kind=LIMIT_GRANT_POST, subject_id=request_id)
            .on_conflict_do_nothing()
            .returning(admin_posts.c.subject_id)
        )
        async with self._get_engine().begin() as conn:
            return (await conn.execute(stmt)).first() is not None

    async def release_alert(self, tenant: str, request_id: str) -> None:
        from database.models.schema import admin_posts
        from sqlalchemy import delete

        from services.orchestration.admin_posts import LIMIT_GRANT_POST

        stmt = delete(admin_posts).where(
            admin_posts.c.tenant == tenant,
            admin_posts.c.subject_kind == LIMIT_GRANT_POST,
            admin_posts.c.subject_id == request_id,
        )
        async with self._get_engine().begin() as conn:
            await conn.execute(stmt)


class LimitRequestAlerts:
    """Alert the administrators once of each request a tenant recorded."""

    def __init__(
        self,
        *,
        settings: Any,
        store: Any,
        slack: Any,
        email: Callable[[str, str], bool] | None = None,
        pinned_limit: PinnedLimit | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._store = store
        self._slack = slack
        self._email = email
        self._pinned_limit = pinned_limit
        self._clock = clock

    async def sweep(self) -> int:
        now = self._clock()
        alerted = 0
        for grant in await self._store.unalerted(now - DECISION_WINDOW):
            if not await self._store.claim_alert(grant.tenant, grant.request_id):
                continue
            if await self._alert(grant, now):
                alerted += 1
            else:
                await self._store.release_alert(grant.tenant, grant.request_id)
        return alerted

    async def _alert(self, grant: LimitGrant, now: datetime) -> bool:
        grants = await self._store.for_limit(grant.tenant, grant.limit_name)
        configured = await request_configured_limit(self._settings, grant, self._pinned_limit)
        effective = effective_limit(configured, grants, execution_id=grant.execution_id, now=now)
        text, blocks, email = limit_alert_message(
            self._settings,
            grant,
            configured=configured,
            effective=effective,
            issued_at=int(now.timestamp()),
        )
        delivered = False
        if self._email is not None:
            delivered = await asyncio.to_thread(self._email, f"[ADP] {text}", email)
        posted = await self._slack.post_admin(text=text, blocks=blocks) if self._slack else None
        if posted is not None:
            ts, owner_token = posted
            await self._store.record_post(
                grant.tenant,
                grant.request_id,
                SlackPostRef(
                    "", ts, admin=True, owner_token=owner_token, blocks=json.dumps(blocks)
                ),
            )
        return delivered or posted is not None


async def apply_granted_team_limits(broker: Any, limits: Any, store: Any, tenant: str) -> None:
    """Apply the tenant's team limits with its budget raised by the grants active now."""
    budget = await effective_value(store, tenant, TENANT_BUDGET, float(limits.max_budget))
    await broker.apply_team_limits(tenant, replace(limits, max_budget=budget))


class LimitGrantActivities:
    def __init__(
        self, decisions: LimitGrantDecisions, team_limits: Callable[[str], Awaitable[None]]
    ) -> None:
        self._decisions = decisions
        self._team_limits = team_limits

    def all(self) -> list[Callable[..., Any]]:
        return [self.decide, self.apply_team_limits]

    @activity.defn(name=DECIDE_ACTIVITY)
    async def decide(self, decision: LimitDecision) -> LimitDecisionOutcome:
        return await self._decisions.decide(decision)

    @activity.defn(name=TEAM_LIMITS_ACTIVITY)
    async def apply_team_limits(self, ref: LimitGrantRef) -> None:
        await self._team_limits(ref.tenant)


@workflow.defn(name=WORKFLOW)
class LimitGrantDecisionWorkflow:
    """Hold the decisions of one request. Each Approve or Deny is a decide update, so a repeated
    click reaches the same workflow. Once a grant of the tenant budget is decided, the workflow
    waits for its expiry and applies the team limits again, so the budget falls back."""

    @workflow.init
    def __init__(self, ref: LimitGrantRef) -> None:
        self._ref = ref
        self._applied = False
        self._granted = False
        self._expires_at = ""

    @workflow.update(name=DECIDE_UPDATE)
    async def decide(self, decision: LimitDecision) -> LimitDecisionOutcome:
        if (decision.tenant, decision.request_id) != (self._ref.tenant, self._ref.request_id):
            return LimitDecisionOutcome(
                reply="The decision names another request.", refused=Refusal.UNVERIFIED.value
            )
        outcome = await workflow.execute_activity(
            DECIDE_ACTIVITY,
            decision,
            start_to_close_timeout=_STEP,
            retry_policy=_RETRY,
            result_type=LimitDecisionOutcome,
        )
        if outcome.applied:
            self._applied = True
            self._expires_at = outcome.expires_at
        elif outcome.granted and workflow.patched(GRANT_EXPIRY_PATCH):
            self._granted = True
            self._expires_at = outcome.expires_at
        return outcome

    @workflow.run
    async def run(self, ref: LimitGrantRef) -> str:
        grant_ends_wait = workflow.patched(GRANT_EXPIRY_PATCH)
        try:
            await workflow.wait_condition(
                lambda: self._applied or (grant_ends_wait and self._granted),
                timeout=DECISION_WINDOW,
            )
        except TimeoutError:
            return "undecided"
        if self._expires_at:
            lapse = datetime.fromisoformat(self._expires_at) - workflow.now()
            if lapse > timedelta(0):
                await workflow.sleep(lapse)
            await workflow.execute_activity(
                TEAM_LIMITS_ACTIVITY,
                ref,
                start_to_close_timeout=_STEP,
                retry_policy=_RETRY,
            )
        await workflow.wait_condition(workflow.all_handlers_finished)
        return "decided"
