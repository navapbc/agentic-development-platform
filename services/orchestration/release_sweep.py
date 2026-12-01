"""Carry a tenant's parked runs onto a new build once, and tell each team and the administrators.

A tenant's activity worker on the current build sweeps once after its build becomes current. Each
parked run moves when the build replays its history, its post refreshes so it can offer Redo, and
its park post's thread gets one reply naming the build. A code defect park that moves resumes. A
run parked on this build is skipped, so a restarted worker of the same build sends nothing. Each
reply and the administrator summary are one ledger row each, so a second pod sends neither again.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from services.coordination.idempotency import SideEffectRef
from services.orchestration.redo import COMMIT, PLAN, POLICY, REVIEW
from services.orchestration.release_floor import ReleaseFloor, load_release_floor
from services.orchestration.suspension import (
    REFRESH_PARK_BUTTONS_UPDATE,
    RESUME_SIGNAL,
    SUSPENSION_STATE_QUERY,
    ResumeOn,
    SuspendReason,
)
from services.orchestration.worker_versioning import RepinOutcome, RepinStatus

log = logging.getLogger("release-sweep")

REPLY_OPERATION = "release_sweep_reply"
SUMMARY_OPERATION = "release_sweep_summary"
CURRENT_WAIT = timedelta(minutes=10)
CURRENT_POLL_SECONDS = 15.0
_RPC_TIMEOUT = timedelta(seconds=10)
_GATE_STAGES = frozenset({PLAN, REVIEW, POLICY, COMMIT})
_STAYS = frozenset(
    {RepinStatus.BUSY, RepinStatus.CANNOT_REPLAY, RepinStatus.NOT_DEPLOYMENT_CURRENT}
)


@dataclass(frozen=True)
class ParkedRun:
    workflow_id: str
    execution_id: str
    task_id: str
    reason: str = SuspendReason.AWAITING_HUMAN.value
    stage: str = ""
    park_key: str = ""
    parked_build_id: str = ""
    resume_on: str = ""

    @property
    def gate_park(self) -> bool:
        return self.reason == SuspendReason.AWAITING_HUMAN.value and self.stage in _GATE_STAGES


@dataclass(frozen=True)
class SweptRun:
    run: ParkedRun
    outcome: RepinOutcome
    below_floor: bool

    @property
    def stays(self) -> bool:
        return self.outcome.status in _STAYS


class SweepStore(Protocol):
    async def parked_runs(self) -> list[ParkedRun]: ...

    async def park_post(self, execution_id: str) -> Any:
        """The SlackPostRef of the run's newest park alert, or None."""
        ...


Reply = Callable[[Any, str, Sequence[dict[str, Any]]], Awaitable[bool]]
Summarize = Callable[[str, str], Awaitable[object]]


def reply_text(build: str, swept: SweptRun, floor: ReleaseFloor) -> str:
    pinned = swept.outcome.pinned_build or swept.run.parked_build_id or "an earlier build"
    if not swept.stays:
        lines = [f"Version {build} is deployed, and this run continues on it at its next step."]
        if swept.run.gate_park:
            lines.append(
                "Its decision post is refreshed, and Redo on the current version reruns this "
                "stage with the current version and configuration."
            )
        return " ".join(lines)
    lines = [
        f"Version {build} is deployed, and this run stays on build {pinned}, because "
        f"{_stay_reason(swept.outcome)}."
    ]
    entry = floor.entry_below(pinned) if swept.below_floor else None
    if entry is not None:
        lines.append(
            f"Build {pinned} is below the release floor ({entry.reason}). {entry.advisory}"
        )
    if swept.run.gate_park:
        lines.append("Press Redo to restart it on the current version from its plan, or Reject.")
    return " ".join(lines)


def _stay_reason(outcome: RepinOutcome) -> str:
    if outcome.status is RepinStatus.CANNOT_REPLAY:
        return f"the new version cannot replay its history ({outcome.error.splitlines()[0]})"
    if outcome.status is RepinStatus.BUSY:
        return "it was running a step when the version was deployed"
    return "the new version is not yet the current version"


def summary_text(tenant: str, build: str, swept: Sequence[SweptRun]) -> tuple[str, str]:
    moved = [s.run.task_id for s in swept if not s.stays]
    held = [s for s in swept if s.stays]
    lines = [f"Version {build} reached the parked runs of tenant {tenant}."]
    if moved:
        lines.append(f"Moved onto {build}: {', '.join(sorted(moved))}.")
    for entry in held:
        floor = " It is below the release floor." if entry.below_floor else ""
        lines.append(
            f"{entry.run.task_id} ({entry.run.workflow_id}) stays on "
            f"{entry.outcome.pinned_build or 'its build'}: {_stay_reason(entry.outcome)}.{floor}"
        )
    if held:
        lines.append(
            "The next release waits until the team decides each run that stays, by Redo or "
            "Reject, because both worker slots then hold pinned runs."
        )
    return f"Parked runs of {tenant} on version {build}", "\n".join(lines)


async def await_current_build(
    client: Any,
    settings: Any,
    *,
    wait: timedelta = CURRENT_WAIT,
    poll_seconds: float = CURRENT_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> bool:
    from services.orchestration.worker_versioning import current_build

    if not settings.worker_versioning_enabled:
        return True
    deadline = time.monotonic() + wait.total_seconds()
    while True:
        try:
            if (
                await current_build(client, settings.worker_deployment_name)
                == settings.agent_build_id
            ):
                return True
        except Exception:  # noqa: BLE001  a failed describe is retried until the bound
            log.warning("could not read the current build of the deployment", exc_info=True)
        if time.monotonic() >= deadline:
            return False
        await sleep(poll_seconds)


async def _live_state(client: Any, workflow_id: str) -> dict[str, str] | None:
    try:
        state = await client.get_workflow_handle(workflow_id).query(
            SUSPENSION_STATE_QUERY, rpc_timeout=_RPC_TIMEOUT
        )
    except Exception:  # noqa: BLE001  a run whose build no longer polls answers no query
        return None
    return state if isinstance(state, dict) else {}


def _with_state(run: ParkedRun, state: dict[str, str]) -> ParkedRun:
    return ParkedRun(
        workflow_id=run.workflow_id,
        execution_id=run.execution_id,
        task_id=run.task_id,
        reason=str(state.get("reason") or run.reason),
        stage=str(state.get("stage") or run.stage),
        park_key=str(state.get("park_key") or run.park_key),
        parked_build_id=str(state.get("parked_build_id") or run.parked_build_id),
        resume_on=str(state.get("resume_on") or run.resume_on),
    )


async def sweep_release(
    client: Any,
    settings: Any,
    *,
    store: SweepStore,
    ledger: Any,
    reply: Reply,
    summarize: Summarize,
    buttons: Callable[[ParkedRun], Sequence[dict[str, Any]]] = lambda run: (),
    repin: Callable[[Any, Any, str], Awaitable[RepinOutcome]] | None = None,
    floor: ReleaseFloor | None = None,
) -> list[SweptRun]:
    from services.orchestration.worker_versioning import repin_if_replayable

    tenant, build = settings.tenant.strip(), settings.agent_build_id
    resolved_floor = floor if floor is not None else load_release_floor()
    move = repin or repin_if_replayable
    swept: list[SweptRun] = []
    for listed in await store.parked_runs():
        live = await _live_state(client, listed.workflow_id)
        run = _with_state(listed, live) if live else listed
        if live == {} or run.parked_build_id == build:
            continue
        try:
            outcome = await move(client, settings, run.workflow_id)
        except Exception as exc:  # noqa: BLE001  a run that could not be moved stays put
            outcome = RepinOutcome(RepinStatus.BUSY, run.parked_build_id, str(exc))
        entry = SweptRun(
            run,
            outcome,
            below_floor=resolved_floor.below(outcome.pinned_build or run.parked_build_id),
        )
        if not entry.stays:
            await _follow(client, run, outcome)
        if live is not None:
            again = await _live_state(client, run.workflow_id)
            if again is not None and str(again.get("park_key") or "") != run.park_key:
                continue
        swept.append(entry)
        await _reply_once(
            ledger,
            tenant,
            build,
            entry,
            lambda e=entry: _post_reply(store, reply, build, e, resolved_floor, buttons),
        )
    if swept:
        subject, body = summary_text(tenant, build, swept)
        await ledger.run_once(
            SideEffectRef(
                task_id=f"release-sweep@{tenant}",
                execution_id=f"release-{build}",
                operation=SUMMARY_OPERATION,
                target=f"{tenant}:{build}",
            ),
            lambda: _summary(summarize, subject, body),
        )
    return swept


async def _follow(client: Any, run: ParkedRun, outcome: RepinOutcome) -> None:
    handle = client.get_workflow_handle(run.workflow_id)
    try:
        if run.gate_park and run.park_key:
            await handle.execute_update(
                REFRESH_PARK_BUTTONS_UPDATE, args=[run.park_key], rpc_timeout=_RPC_TIMEOUT
            )
        if (
            outcome.moved
            and run.reason == SuspendReason.AWAITING_FIX.value
            and run.resume_on == ResumeOn.NEWER_BUILD.value
        ):
            await handle.signal(RESUME_SIGNAL, ResumeOn.NEWER_BUILD.value)
    except Exception:  # noqa: BLE001  the reply still tells the team
        log.warning("could not refresh or resume %s", run.workflow_id, exc_info=True)


async def _reply_once(
    ledger: Any, tenant: str, build: str, entry: SweptRun, effect: Callable[[], Awaitable[Any]]
) -> None:
    await ledger.run_once(
        SideEffectRef(
            task_id=entry.run.task_id,
            execution_id=entry.run.execution_id,
            operation=REPLY_OPERATION,
            target=f"{tenant}:{entry.run.workflow_id}:{build}",
        ),
        effect,
    )


async def _post_reply(
    store: SweepStore,
    reply: Reply,
    build: str,
    entry: SweptRun,
    floor: ReleaseFloor,
    buttons: Callable[[ParkedRun], Sequence[dict[str, Any]]],
) -> dict[str, Any]:
    post = await store.park_post(entry.run.execution_id)
    if post is None:
        return {"posted": False}
    offered = buttons(entry.run) if entry.stays and entry.run.gate_park else ()
    text = reply_text(build, entry, floor)
    return {"posted": await reply(post, text, offered)}


async def _summary(summarize: Summarize, subject: str, body: str) -> dict[str, Any]:
    await summarize(subject, body)
    return {"sent": True}


_AWAITING_HUMAN = "AWAITING_HUMAN"
_REQUESTED = "HUMAN_INTERVENTION_REQUESTED"


class PostgresSweepStore:
    def __init__(self, tenant: str, engine: Any = None) -> None:
        self._tenant = tenant
        self._engine = engine

    def _get_engine(self) -> Any:
        if self._engine is None:
            from database.engine import shared_platform_engine

            self._engine = shared_platform_engine()
        return self._engine

    async def parked_runs(self) -> list[ParkedRun]:
        from database.models.schema import executions, suspended_flows
        from sqlalchemy import or_, select

        from services.orchestration.execution_tenant import tenant_executions

        stmt = (
            select(
                executions.c.workflow_id,
                executions.c.execution_id,
                executions.c.task_id,
                suspended_flows.c.reason,
                suspended_flows.c.stage,
                suspended_flows.c.parked_build_id,
                suspended_flows.c.resume_on,
            )
            .select_from(
                executions.outerjoin(
                    suspended_flows, suspended_flows.c.workflow_id == executions.c.workflow_id
                )
            )
            .where(tenant_executions(self._tenant))
            .where(executions.c.workflow_id.is_not(None))
            .where(
                or_(
                    executions.c.state == _AWAITING_HUMAN,
                    suspended_flows.c.workflow_id.is_not(None),
                )
            )
            .order_by(executions.c.workflow_id)
        )
        async with self._get_engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
            runs = []
            for row in rows:
                stage, park_key = await self._requested_park(conn, row.execution_id)
                runs.append(
                    ParkedRun(
                        workflow_id=row.workflow_id,
                        execution_id=row.execution_id,
                        task_id=row.task_id,
                        reason=row.reason or SuspendReason.AWAITING_HUMAN.value,
                        stage=row.stage or stage,
                        park_key=park_key,
                        parked_build_id=row.parked_build_id or "",
                        resume_on=row.resume_on or "",
                    )
                )
        return runs

    async def _requested_park(self, conn: Any, execution_id: str) -> tuple[str, str]:
        """The stage and park key of the run's newest park request, from its audit event ID."""
        from database.models.schema import audit_events
        from sqlalchemy import select

        row = (
            await conn.execute(
                select(audit_events.c.event_id, audit_events.c.stage)
                .where(audit_events.c.execution_id == execution_id)
                .where(audit_events.c.event_type == _REQUESTED)
                .order_by(audit_events.c.created_at.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return "", ""
        _, _, park = str(row.event_id).partition(f":{_REQUESTED}:")
        park_key = f"{execution_id}:{park}" if park.count(":") >= 2 else ""
        return str(row.stage or ""), park_key

    async def park_post(self, execution_id: str) -> Any:
        from database.models.schema import side_effects
        from sqlalchemy import select

        from services.orchestration.notifications import SlackPostRef
        from services.orchestration.temporal_activities.notify import ALERT_DELIVERY

        async with self._get_engine().connect() as conn:
            rows = (
                await conn.execute(
                    select(side_effects.c.result)
                    .where(side_effects.c.execution_id == execution_id)
                    .where(side_effects.c.operation == ALERT_DELIVERY)
                    .order_by(side_effects.c.created_at.desc())
                )
            ).all()
        for row in rows:
            post = row.result.get("park_post") if isinstance(row.result, dict) else None
            if isinstance(post, dict) and post.get("ts"):
                return SlackPostRef(
                    str(post.get("channel") or ""),
                    str(post.get("thread_ts") or post["ts"]),
                    bool(post.get("admin")),
                    str(post.get("owner_token") or ""),
                )
        return None


async def run_release_sweep(client: Any, settings: Any) -> None:
    try:
        if not await await_current_build(client, settings):
            log.warning(
                "build %s did not become current within %s, so its release sweep did not run",
                settings.agent_build_id,
                CURRENT_WAIT,
            )
            return
        swept = await sweep_release(
            client,
            settings,
            store=PostgresSweepStore(settings.tenant.strip()),
            ledger=_ledger(),
            reply=lambda post, text, blocks: asyncio.to_thread(
                _thread_reply, post, text, blocks, settings
            ),
            summarize=lambda subject, body: asyncio.to_thread(
                _admin_summary, subject, body, settings
            ),
            buttons=lambda run: _decision_buttons(run, settings),
        )
        log.info(
            "release sweep of build %s reached %d parked runs", settings.agent_build_id, len(swept)
        )
    except Exception:  # noqa: BLE001  a failed sweep leaves the runs to their next decision
        log.exception("the release sweep of build %s failed", settings.agent_build_id)


def _ledger() -> Any:
    from services.coordination.idempotency import PostgresSideEffectLedger

    return PostgresSideEffectLedger()


def _thread_reply(post: Any, text: str, blocks: Sequence[dict[str, Any]], settings: Any) -> bool:
    from services.orchestration.notifications import post_thread_reply

    return post_thread_reply(post, text=text, settings=settings, blocks=blocks)


def _admin_summary(subject: str, body: str, settings: Any) -> list[str]:
    from services.orchestration.notifications import AlertMessage, deliver_admin_alert

    return deliver_admin_alert(AlertMessage(subject=subject, body=body, issue_key=""), settings)


def _decision_buttons(run: ParkedRun, settings: Any) -> list[dict[str, Any]]:
    from services.integration.slack.messages import ParkContext, park_decision_blocks
    from services.integration.slack.tokens import REDO, REJECT
    from services.orchestration.notifications import tenant_slack

    slack = tenant_slack(settings)
    if slack is None or not run.park_key or not settings.escalation_action_key:
        return []
    park = ParkContext(
        tenant=settings.tenant.strip(),
        execution_id=run.execution_id,
        workflow_id=run.workflow_id,
        park_key=run.park_key,
        issued_at=int(time.time()),
        ttl_hours=slack.token_ttl_hours,
        action_key=settings.escalation_action_key.encode(),
    )
    blocks = park_decision_blocks("", park, (REDO, REJECT))
    return [block for block in blocks if block.get("type") == "actions"]
