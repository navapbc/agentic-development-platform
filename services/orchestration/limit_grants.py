"""Limit increase grants, stored in Postgres and added to a configured limit when it is checked.

A tenant asks for more of one limit. A run limit is granted to one execution and ends with it. The
tenant model budget is granted for a budget period. A request outside the platform band is
refused, and its reply states that the configured limit must change. A request inside the band is
recorded as requested, which is all a tenant role may write, and the management plane alerts the
administrators and records their decision.
"""

from __future__ import annotations

import calendar
import json
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any, Protocol

import structlog

from services.integration.slack.dispatcher import AlertOutcome, AlertRequest, Refusal
from services.integration.slack.messages import (
    PostState,
    actor_words,
    status_blocks,
)
from services.integration.slack.tokens import (
    DENY_LIMIT,
    GRANT_LIMIT,
    LIMIT_REQUEST_ALERT,
    REQUEST_LIMIT,
    LimitRequestRef,
)
from services.orchestration import notifications
from services.orchestration.escalation import DEFAULT_TOKEN_TTL_HOURS
from services.orchestration.notifications import (
    SlackPostRef,
)
from services.orchestration.temporal_activities.persistence import AuditEvent

log = structlog.get_logger("limit_grants")

RUN_SCOPE = "run"
PERIOD_SCOPE = "period"
REQUESTED = "requested"
GRANTED = "granted"
RESERVED_STATES = frozenset({REQUESTED, GRANTED})
AMOUNT_QUANTUM = Decimal("0.0001")
"""The states whose amounts count against the band, so pending requests cannot overrun it."""
DENIED = "denied"

RUN_LIMITS = {
    "IMPLEMENTATION_MAX_COST_USD": "implementation_max_cost_usd",
    "IMPLEMENTATION_MAX_TOKENS": "implementation_max_tokens",
    "IMPLEMENTATION_MAX_LLM_CALLS": "implementation_max_llm_calls",
    "RUN_MODEL_BUDGET_USD": "run_model_budget_usd",
}
PERIOD_LIMITS = {"TENANT_MODEL_BUDGET_USD": "tenant_model_budget_usd"}
LIMIT_SETTINGS = {**RUN_LIMITS, **PERIOD_LIMITS}

LIMIT_INCREASE_REQUESTED = "LIMIT_INCREASE_REQUESTED"
LIMIT_INCREASE_GRANTED = "LIMIT_INCREASE_GRANTED"
LIMIT_INCREASE_DENIED = "LIMIT_INCREASE_DENIED"
LIMIT_ALERT_TITLE = "Limit increase requested"

_DECISIONS = {GRANT_LIMIT: GRANTED, DENY_LIMIT: DENIED}
_DECISION_EVENTS = {GRANTED: LIMIT_INCREASE_GRANTED, DENIED: LIMIT_INCREASE_DENIED}
_DECISION_STATES = {GRANTED: PostState.GRANTED, DENIED: PostState.DENIED}
_DENIED_KEEPS = frozenset({PostState.ABANDONED.value})
"""A denied request leaves the run parked, so the tenant post keeps its Abandon button."""
_REQUESTED_KEEPS = frozenset({PostState.ABANDONED.value})
"""A requested increase leaves the run parked, so the tenant post keeps only its Abandon button."""
_OPTION_FRACTIONS = (0.5,)
"""The fractions of the band ceiling Request increase offers below the ceiling itself."""
_DURATION = re.compile(r"^(\d+)(mo|s|m|h|d|w)$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


@dataclass(frozen=True)
class BudgetPeriod:
    start: datetime
    reset: datetime


@dataclass(frozen=True)
class LimitGrant:
    request_id: str
    tenant: str
    limit_name: str
    scope: str
    amount: float
    state: str
    requester: str
    execution_id: str = ""
    period_start: datetime | None = None
    approver: str = ""
    created_at: datetime | None = None
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    admin_slack_ts: str = ""
    admin_slack_token: str = ""
    admin_slack_blocks: str = ""
    tenant_slack_channel: str = ""
    tenant_slack_ts: str = ""
    tenant_slack_blocks: str = ""

    def active(self, *, execution_id: str, now: datetime) -> bool:
        """Whether this grant raises the limit of ``execution_id`` at ``now``."""
        if self.state != GRANTED:
            return False
        if self.scope == RUN_SCOPE:
            return bool(execution_id) and self.execution_id == execution_id
        return self.expires_at is not None and now < self.expires_at


class DecisionRefused(Exception):
    """A store refused a decision because the refusal check named a reason."""


GrantRefusal = Callable[[LimitGrant, Sequence[LimitGrant]], str]
"""Why a requested grant must not move to its decision, given every grant of its limit."""


class LimitGrants(Protocol):
    async def create(self, grant: LimitGrant) -> None: ...

    async def get(self, tenant: str, request_id: str) -> LimitGrant | None: ...

    async def decide(
        self,
        tenant: str,
        request_id: str,
        *,
        state: str,
        approver: str,
        at: datetime,
        refusal: GrantRefusal | None = None,
        amount: float | None = None,
        expires_at: datetime | None = None,
    ) -> LimitGrant | None:
        """Move a requested grant to ``state`` and return it, or None when it is not requested.

        ``refusal`` runs while no other decision of the same tenant and limit can run, and a
        reason it returns raises DecisionRefused without changing the grant. ``amount`` and
        ``expires_at``, when given, replace what the request stored.
        """
        ...

    async def record_post(self, tenant: str, request_id: str, post: SlackPostRef) -> None: ...

    async def for_limit(self, tenant: str, limit_name: str) -> list[LimitGrant]: ...


class PostgresLimitGrants:
    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    def _get_engine(self) -> Any:
        if self._engine is None:
            from database.engine import shared_platform_engine

            self._engine = shared_platform_engine()
        return self._engine

    async def create(self, grant: LimitGrant) -> None:
        from database.models.schema import limit_grants
        from sqlalchemy import insert

        values = {
            "request_id": grant.request_id,
            "tenant": grant.tenant,
            "limit_name": grant.limit_name,
            "scope": grant.scope,
            "execution_id": grant.execution_id,
            "period_start": grant.period_start,
            "amount": Decimal(str(grant.amount)),
            "state": grant.state,
            "requester": grant.requester[:128],
            "expires_at": grant.expires_at,
            "tenant_slack_channel": grant.tenant_slack_channel,
            "tenant_slack_ts": grant.tenant_slack_ts,
            "tenant_slack_blocks": grant.tenant_slack_blocks,
        }
        async with self._get_engine().begin() as conn:
            await conn.execute(insert(limit_grants).values(**values))

    async def get(self, tenant: str, request_id: str) -> LimitGrant | None:
        from database.models.schema import limit_grants

        stmt = _grant_query().where(
            limit_grants.c.tenant == tenant, limit_grants.c.request_id == request_id
        )
        async with self._get_engine().connect() as conn:
            row = (await conn.execute(stmt)).first()
        return _grant(row) if row is not None else None

    async def decide(
        self,
        tenant: str,
        request_id: str,
        *,
        state: str,
        approver: str,
        at: datetime,
        refusal: GrantRefusal | None = None,
        amount: float | None = None,
        expires_at: datetime | None = None,
    ) -> LimitGrant | None:
        from database.models.schema import limit_grants
        from sqlalchemy import func, select, update

        requested = (
            limit_grants.c.tenant == tenant,
            limit_grants.c.request_id == request_id,
            limit_grants.c.state == REQUESTED,
        )
        decided: dict[str, Any] = {"state": state, "approver": approver[:128], "decided_at": at}
        if amount is not None:
            decided["amount"] = Decimal(str(amount))
        if expires_at is not None:
            decided["expires_at"] = expires_at
        stmt = (
            update(limit_grants)
            .where(*requested)
            .values(**decided)
            .returning(limit_grants.c.request_id)
        )
        async with self._get_engine().begin() as conn:
            if refusal is not None:
                locked = (
                    await conn.execute(
                        _grant_query().where(*requested).with_for_update(of=limit_grants)
                    )
                ).first()
                if locked is None:
                    return None
                grant = _grant(locked)
                lock_key = f"limit_grants:{tenant}:{grant.limit_name}"
                await conn.execute(
                    select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0)))
                )
                rows = (
                    await conn.execute(
                        _grant_query().where(
                            limit_grants.c.tenant == tenant,
                            limit_grants.c.limit_name == grant.limit_name,
                            limit_grants.c.state != DENIED,
                        )
                    )
                ).all()
                reason = refusal(grant, [_grant(row) for row in rows])
                if reason:
                    raise DecisionRefused(reason)
            if (await conn.execute(stmt)).first() is None:
                return None
            row = (
                await conn.execute(
                    _grant_query().where(
                        limit_grants.c.tenant == tenant, limit_grants.c.request_id == request_id
                    )
                )
            ).one()
        return _grant(row)

    async def record_post(self, tenant: str, request_id: str, post: SlackPostRef) -> None:
        from services.orchestration.admin_posts import LIMIT_GRANT_POST, admin_post_upsert

        stmt = admin_post_upsert(
            tenant=tenant,
            kind=LIMIT_GRANT_POST,
            subject=request_id,
            channel=post.channel,
            ts=post.ts,
            token=post.owner_token,
            blocks=post.blocks,
        )
        async with self._get_engine().begin() as conn:
            await conn.execute(stmt)

    async def for_limit(self, tenant: str, limit_name: str) -> list[LimitGrant]:
        from database.models.schema import limit_grants

        stmt = _grant_query().where(
            limit_grants.c.tenant == tenant,
            limit_grants.c.limit_name == limit_name,
            limit_grants.c.state != DENIED,
        )
        async with self._get_engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [_grant(row) for row in rows]


def _grant_query() -> Any:
    from database.models.schema import limit_grants
    from sqlalchemy import select

    from services.orchestration.admin_posts import (
        LIMIT_GRANT_POST,
        admin_post_columns,
        with_admin_post,
    )

    return select(limit_grants, *admin_post_columns()).select_from(
        with_admin_post(limit_grants, LIMIT_GRANT_POST, limit_grants.c.request_id)
    )


def _grant(row: Any) -> LimitGrant:
    return LimitGrant(
        request_id=row.request_id,
        tenant=row.tenant,
        limit_name=row.limit_name,
        scope=row.scope,
        amount=float(row.amount),
        state=row.state,
        requester=row.requester,
        execution_id=row.execution_id,
        period_start=row.period_start,
        approver=row.approver,
        created_at=row.created_at,
        decided_at=row.decided_at,
        expires_at=row.expires_at,
        admin_slack_ts=row.admin_slack_ts or "",
        admin_slack_token=row.admin_slack_token or "",
        admin_slack_blocks=row.admin_slack_blocks or "",
        tenant_slack_channel=row.tenant_slack_channel,
        tenant_slack_ts=row.tenant_slack_ts,
        tenant_slack_blocks=row.tenant_slack_blocks,
    )


def limit_scope(limit_name: str) -> str:
    if limit_name in RUN_LIMITS:
        return RUN_SCOPE
    if limit_name in PERIOD_LIMITS:
        return PERIOD_SCOPE
    raise ValueError(f"{limit_name} is not a limit that can be raised by a grant")


def configured_limit(settings: Any, limit_name: str) -> float:
    return float(getattr(settings, LIMIT_SETTINGS[limit_name]))


def effective_limit(
    configured: float, grants: Sequence[LimitGrant], *, execution_id: str = "", now: datetime
) -> float:
    """Return ``configured`` plus the grants active for ``execution_id`` at ``now``.

    A limit configured as zero sets no limit, and a grant does not turn it into one.
    """
    if configured <= 0:
        return configured
    return configured + sum(
        grant.amount for grant in grants if grant.active(execution_id=execution_id, now=now)
    )


async def effective_value(
    store: LimitGrants,
    tenant: str,
    limit_name: str,
    configured: float,
    *,
    execution_id: str = "",
    now: datetime | None = None,
) -> float:
    limit_scope(limit_name)
    grants = await store.for_limit(tenant, limit_name)
    return effective_limit(
        configured, grants, execution_id=execution_id, now=now or datetime.now(UTC)
    )


def _subtract_months(moment: datetime, months: int) -> datetime:
    year, month = divmod(moment.year * 12 + moment.month - 1 - months, 12)
    day = min(moment.day, calendar.monthrange(year, month + 1)[1])
    return moment.replace(year=year, month=month + 1, day=day)


def tenant_budget_period(team: dict[str, Any] | None, duration: str) -> BudgetPeriod | None:
    """Return the tenant team's current budget period from its LiteLLM team record.

    LiteLLM resets a team's spend at ``budget_reset_at`` and moves the reset one
    TENANT_MODEL_BUDGET_DURATION later, so the period started one duration before the reset.
    """
    reset_text = str((team or {}).get("budget_reset_at") or "")
    matched = _DURATION.match(duration.strip())
    if not reset_text or matched is None:
        return None
    reset = datetime.fromisoformat(reset_text)
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=UTC)
    count, unit = int(matched.group(1)), matched.group(2)
    if unit == "mo":
        return BudgetPeriod(start=_subtract_months(reset, count), reset=reset)
    return BudgetPeriod(start=reset - timedelta(seconds=count * _UNIT_SECONDS[unit]), reset=reset)


@dataclass(frozen=True)
class Band:
    step_percent: float
    period_percent: float

    @classmethod
    def from_settings(cls, settings: Any) -> Band:
        return cls(
            step_percent=float(settings.limit_grant_step_percent),
            period_percent=float(settings.limit_grant_period_percent),
        )

    def step(self, configured: float) -> float:
        return configured * self.step_percent / 100

    def period(self, configured: float) -> float:
        return configured * self.period_percent / 100

    def describe(self, configured: float) -> str:
        return (
            f"up to {_amount(self.step(configured))} per request and "
            f"{_amount(self.period(configured))} in total"
        )

    def options(
        self, configured: float, already_reserved: float, quantum: float
    ) -> tuple[float, ...]:
        """Return the amounts Request increase offers, each a whole ``quantum`` inside the band.

        The offer is half of the band left to the request and all of it, the step band or the
        remaining period band when that is smaller.
        """
        if configured <= 0:
            return ()
        ceiling = min(self.step(configured), self.period(configured) - already_reserved)
        candidates = {ceiling * fraction for fraction in _OPTION_FRACTIONS} | {ceiling}
        amounts = {round(math.floor(c / quantum) * quantum, 2) for c in candidates if c > 0}
        return tuple(sorted(amount for amount in amounts if 0 < amount <= ceiling))

    def refusal(self, configured: float, amount: float, already_reserved: float) -> str:
        """Return why ``amount`` falls outside the band, or an empty string inside it.

        ``already_reserved`` is what the scope already holds, granted or still requested.
        """
        if amount > self.step(configured):
            return (
                f"The request of {_amount(amount)} exceeds the step band of "
                f"{_amount(self.step(configured))}, {self.step_percent:g} percent of the "
                "configured limit."
            )
        if already_reserved + amount > self.period(configured):
            return (
                f"The request of {_amount(amount)} with {_amount(already_reserved)} already "
                f"granted or requested exceeds the period band of "
                f"{_amount(self.period(configured))}, "
                f"{self.period_percent:g} percent of the configured limit."
            )
        return ""


def _amount(value: float) -> str:
    return f"{value:g}"


def _quantum(limit_name: str) -> float:
    return 0.01 if limit_name.endswith("_USD") else 1.0


def pending_lifetime(settings: Any) -> timedelta:
    """How long a pending request holds its part of the band, the lifetime of its Approve button."""
    slack = notifications.tenant_slack(settings)
    return timedelta(hours=slack.token_ttl_hours if slack else DEFAULT_TOKEN_TTL_HOURS)


def _held(
    grants: Sequence[LimitGrant],
    scope: str,
    *,
    execution_id: str = "",
    period_start: datetime | None = None,
    states: frozenset[str] = RESERVED_STATES,
    exclude: str = "",
    stale_before: datetime | None = None,
) -> float:
    """Sum the amounts ``grants`` hold in one run or one budget period, in ``states``.

    A pending request created before ``stale_before`` holds nothing.
    """
    return sum(
        grant.amount
        for grant in grants
        if grant.state in states
        and not (
            stale_before is not None
            and grant.state == REQUESTED
            and grant.created_at is not None
            and grant.created_at <= stale_before
        )
        and grant.scope == scope
        and grant.request_id != exclude
        and (
            grant.execution_id == execution_id
            if scope == RUN_SCOPE
            else grant.period_start == period_start
        )
    )


def period_request_key(tenant: str, period: BudgetPeriod) -> str:
    """Return the key a Request increase on the period budget signs, which names the period."""
    return f"period:{tenant}:TENANT_MODEL_BUDGET_USD:{int(period.start.timestamp())}"


async def request_amounts(
    settings: Any,
    store: LimitGrants,
    limit_name: str,
    *,
    execution_id: str,
    period: BudgetPeriod | None = None,
    now: datetime | None = None,
) -> tuple[float, ...]:
    """Return the amounts of ``limit_name`` a Request increase offers.

    A run limit offers the band left to ``execution_id``. The tenant model budget offers the band
    left to ``period``, and nothing without one.
    """
    scope = limit_scope(limit_name)
    if scope == PERIOD_SCOPE and period is None:
        return ()
    grants = await store.for_limit(settings.tenant.strip(), limit_name)
    reserved = _held(
        grants,
        scope,
        execution_id=execution_id,
        period_start=period.start if period is not None else None,
        stale_before=(now or datetime.now(UTC)) - pending_lifetime(settings),
    )
    return Band.from_settings(settings).options(
        configured_limit(settings, limit_name), reserved, _quantum(limit_name)
    )


@dataclass(frozen=True)
class LimitRequestOutcome:
    accepted: bool
    reply: str
    request_id: str = ""


@dataclass(frozen=True)
class LimitIncreaseRequest:
    """A tenant's request for ``amount`` more of ``limit_name``.

    A run limit names the ``execution_id`` it raises. The tenant model budget names the
    current budget ``period``.
    """

    tenant: str
    limit_name: str
    amount: float
    requester: str
    usage: float
    execution_id: str = ""
    period: BudgetPeriod | None = None
    requester_type: str = "slack"
    tenant_post: SlackPostRef | None = None
    """The tenant post the request was made on, which the decision edits and replies to."""


def stored_amount(amount: float) -> float:
    """``amount`` rounded down to the four decimal places limit_grants.amount stores.

    The band check runs on the stored amount, so an Approve that reads the row back checks the
    same amount the request passed.
    """
    return float(Decimal(str(amount)).quantize(AMOUNT_QUANTUM, rounding=ROUND_DOWN))


async def request_limit_increase(
    request: LimitIncreaseRequest,
    *,
    settings: Any,
    store: LimitGrants,
    audit: Callable[[AuditEvent], Awaitable[Any]],
    now: datetime | None = None,
) -> LimitRequestOutcome:
    """Record a limit increase request for the administrators, or refuse it.

    Every request is audited as LIMIT_INCREASE_REQUESTED, with the decision ``requested`` when
    it was recorded and ``refused`` when it was not. The management plane alerts the
    administrators of a recorded request.
    """
    at = now or datetime.now(UTC)
    request = replace(request, amount=stored_amount(request.amount))
    scope = limit_scope(request.limit_name)
    if scope == RUN_SCOPE and not request.execution_id:
        raise ValueError(f"{request.limit_name} is a run limit and needs the run's execution ID")
    if scope == PERIOD_SCOPE and request.period is None:
        raise ValueError(f"{request.limit_name} is a period limit and needs the budget period")
    configured = configured_limit(settings, request.limit_name)
    band = Band.from_settings(settings)
    grants = await store.for_limit(request.tenant, request.limit_name)
    reserved = _held(
        grants,
        scope,
        execution_id=request.execution_id,
        period_start=request.period.start if request.period is not None else None,
        stale_before=at - pending_lifetime(settings),
    )
    if request.amount <= 0:
        refusal = "The requested amount must be greater than zero."
    elif configured <= 0:
        refusal = f"{request.limit_name} sets no limit, so there is no limit to raise."
    else:
        refusal = band.refusal(configured, request.amount, reserved)
    if refusal:
        reply = f"{refusal} The configured limit {request.limit_name} must change."
        await _audit_request(audit, request, scope, "", "refused", reply)
        return LimitRequestOutcome(accepted=False, reply=reply)

    grant = LimitGrant(
        request_id=uuid.uuid4().hex,
        tenant=request.tenant,
        limit_name=request.limit_name,
        scope=scope,
        amount=request.amount,
        state=REQUESTED,
        requester=request.requester,
        execution_id=request.execution_id if scope == RUN_SCOPE else "",
        period_start=request.period.start if request.period else None,
        created_at=at,
        expires_at=request.period.reset if request.period else None,
        tenant_slack_channel=request.tenant_post.channel if request.tenant_post else "",
        tenant_slack_ts=request.tenant_post.ts if request.tenant_post else "",
        tenant_slack_blocks=request.tenant_post.blocks if request.tenant_post else "",
    )
    await store.create(grant)
    await _audit_request(audit, request, scope, grant.request_id, REQUESTED, "")
    reply = (
        f"The request for {_amount(request.amount)} more of {request.limit_name} is with the "
        "administrators."
    )
    return LimitRequestOutcome(accepted=True, reply=reply, request_id=grant.request_id)


async def _audit_request(
    audit: Callable[[AuditEvent], Awaitable[Any]],
    request: LimitIncreaseRequest,
    scope: str,
    request_id: str,
    decision: str,
    reason: str,
) -> None:
    await audit(
        AuditEvent(
            event_id=f"{request.tenant}:{LIMIT_INCREASE_REQUESTED}:"
            f"{request_id or uuid.uuid4().hex}",
            task_id="",
            execution_id=request.execution_id or f"limit:{request.tenant}",
            event_type=LIMIT_INCREASE_REQUESTED,
            decision=decision,
            reason=reason or None,
            actor_type=request.requester_type,
            actor_id=request.requester,
            correlation_ids={
                "tenant": request.tenant,
                "request_id": request_id,
                "limit": request.limit_name,
                "scope": scope,
                "amount": request.amount,
            },
        )
    )


class LimitRequests:
    """Take a tenant's Request increase on a run limit park or on a spent period budget.

    The dispatcher verified the token the Acknowledge button of the same post carries, so the
    run, the park, and the usage are signed. A period budget request signs the period's key,
    and a request made after that period ended is refused. The amount is the option the tenant
    chose, and ``request_limit_increase`` refuses one outside the band.
    """

    def __init__(
        self,
        *,
        settings: Any,
        store: LimitGrants,
        audit: Callable[[AuditEvent], Awaitable[Any]],
        period: Callable[[], Awaitable[BudgetPeriod | None]] | None = None,
        posts: Any = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._store = store
        self._audit = audit
        self._period = period
        self._posts = posts
        self._clock = clock

    async def act(self, request: AlertRequest) -> AlertOutcome:
        ref = LimitRequestRef.parse(request.alert_id)
        if (
            request.subject != LIMIT_REQUEST_ALERT
            or request.action != REQUEST_LIMIT
            or request.admin
            or ref is None
            or ref.limit_name not in LIMIT_SETTINGS
        ):
            return AlertOutcome(refusal=Refusal.NOT_PERMITTED)
        period: BudgetPeriod | None = None
        if limit_scope(ref.limit_name) == PERIOD_SCOPE:
            if request.execution_id or self._period is None:
                return AlertOutcome(refusal=Refusal.NOT_PERMITTED)
            period = await self._period()
            if period is None or ref.park_key != period_request_key(request.tenant, period):
                return AlertOutcome(
                    reply="The budget period of this alert has ended. Request an increase from "
                    "the alert of the current period."
                )
        elif not request.execution_id or not ref.park_key.startswith(f"{request.execution_id}:"):
            return AlertOutcome(refusal=Refusal.NOT_PERMITTED)
        try:
            amount = float(request.option)
        except ValueError:
            amount = math.nan
        if not math.isfinite(amount):
            return AlertOutcome(reply="Choose an amount under Request increase.")
        # Sending the post's blocks back also clears the amount the select shows.
        requested = status_blocks(
            request.message_blocks,
            PostState.INCREASE_REQUESTED,
            actor=request.actor,
            at=self._clock(),
            note=f"{_amount(stored_amount(amount))} more of {ref.limit_name}.",
            keep=_REQUESTED_KEEPS,
        )
        outcome = await request_limit_increase(
            LimitIncreaseRequest(
                tenant=request.tenant,
                limit_name=ref.limit_name,
                amount=amount,
                requester=request.actor,
                usage=ref.usage,
                execution_id=request.execution_id,
                period=period,
                requester_type=request.actor_type,
                tenant_post=SlackPostRef(
                    request.channel, request.message_ts, blocks=json.dumps(requested)
                )
                if request.message_ts
                else None,
            ),
            settings=self._settings,
            store=self._store,
            audit=self._audit,
        )
        if outcome.accepted and request.message_ts and self._posts is not None:
            post = SlackPostRef(request.channel, request.message_ts)
            await self._posts.update(
                post, text=f"Increase requested by {actor_words(request.actor)}", blocks=requested
            )
        return AlertOutcome(reply=outcome.reply, applied=outcome.accepted)
