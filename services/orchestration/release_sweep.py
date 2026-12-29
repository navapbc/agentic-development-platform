"""Carry a tenant's parked runs onto a new build once, and tell each team and the administrators.

A tenant's activity worker on the current build sweeps once after its build becomes current. Each
parked run moves when the build replays its history, its post refreshes so it can offer Redo, and
its park post's thread gets one reply naming the build. A code defect park on an older build that
runs on this one resumes once, whether the sweep moved it or a deploy moved it first. A run parked
on this build is skipped, so a restarted worker of the same build sends nothing. Each
reply and the administrator summary are one ledger row each, so a second pod sends neither again.

The worker also refreshes the posts of gate parks once per config bundle activation and once per
new set of digests their recorded image tags name, so each post can offer Redo.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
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
    is_newer_build,
)
from services.orchestration.worker_versioning import RepinOutcome, RepinStatus

log = logging.getLogger("release-sweep")

REPLY_OPERATION = "release_sweep_reply"
REFRESH_OPERATION = "release_sweep_refresh"
RESUME_OPERATION = "release_sweep_resume"
BUNDLE_REFRESH_OPERATION = "config_sweep_refresh"
IMAGE_REFRESH_OPERATION = "image_sweep_refresh"
SUMMARY_OPERATION = "release_sweep_summary"
CURRENT_WAIT = timedelta(minutes=10)
CURRENT_POLL_SECONDS = 15.0
RETRY_POLL_SECONDS = 60.0
_RPC_TIMEOUT = timedelta(seconds=10)
_GATE_STAGES = frozenset({PLAN, REVIEW, POLICY, COMMIT})
_STAYS = frozenset(
    {RepinStatus.BUSY, RepinStatus.CANNOT_REPLAY, RepinStatus.NOT_DEPLOYMENT_CURRENT}
)
_ON_THIS_BUILD = frozenset({RepinStatus.MOVED, RepinStatus.CURRENT})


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


async def await_posting_service(
    settings: Any,
    *,
    wait: timedelta = CURRENT_WAIT,
    poll_seconds: float = CURRENT_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ready: Callable[[Any], bool] | None = None,
) -> bool:
    """Wait until the Slack posting service is ready, so the sweep's posts are not lost.

    A deploy replaces the posting service beside the worker, and a post the sweep makes before
    it is ready is not made again by a later sweep of the same build.
    """
    if not settings.slack_posting_url:
        return True
    if ready is None:
        from services.integration.slack.poster_client import posting_ready

        ready = functools.partial(posting_ready, timeout=poll_seconds)

    deadline = time.monotonic() + wait.total_seconds()
    while not await asyncio.to_thread(ready, settings):
        if time.monotonic() >= deadline:
            return False
        await sleep(poll_seconds)
    return True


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
    retry_wait: timedelta = CURRENT_WAIT,
    retry_poll_seconds: float = RETRY_POLL_SECONDS,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> list[SweptRun]:
    """Move each parked run onto this build, refresh its post, and reply in its thread.

    A deploy replaces the Slack posting service beside the worker, so a reply made while it is
    down is not posted. Each run whose reply was not posted has its post refreshed and its reply
    made again every ``retry_poll_seconds`` until both land or ``retry_wait`` passes.
    """
    from services.orchestration.worker_versioning import repin_if_replayable

    tenant, build = settings.tenant.strip(), settings.agent_build_id
    resolved_floor = floor if floor is not None else load_release_floor()
    move = repin or repin_if_replayable
    swept: list[SweptRun] = []
    unposted: list[SweptRun] = []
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
            await _follow_once(
                ledger,
                _sweep_ref(REFRESH_OPERATION, tenant, build, run),
                lambda r=run: _refresh(client, r),
                run,
            )
        await _resume_once(client, ledger, tenant, build, entry)
        if live is not None:
            again = await _live_state(client, run.workflow_id)
            if again is not None and str(again.get("park_key") or "") != run.park_key:
                continue
        swept.append(entry)
        if not await _replied(ledger, tenant, build, entry, store, reply, resolved_floor, buttons):
            unposted.append(entry)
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
    deadline = time.monotonic() + retry_wait.total_seconds()
    while unposted and time.monotonic() < deadline:
        await sleep(retry_poll_seconds)
        waiting = []
        for entry in unposted:
            if not entry.stays:
                with contextlib.suppress(Exception):
                    await _refresh(client, entry.run)
            await _resume_once(client, ledger, tenant, build, entry)
            if not await _replied(
                ledger, tenant, build, entry, store, reply, resolved_floor, buttons
            ):
                waiting.append(entry)
        unposted = waiting
    for entry in unposted:
        log.warning("the release sweep reply of %s was not posted", entry.run.workflow_id)
    return swept


async def _replied(
    ledger: Any,
    tenant: str,
    build: str,
    entry: SweptRun,
    store: SweepStore,
    reply: Reply,
    floor: ReleaseFloor,
    buttons: Callable[[ParkedRun], Sequence[dict[str, Any]]],
) -> bool:
    """Reply once in the run's thread, and return False when the reply could not be posted."""
    try:
        await _reply_once(
            ledger,
            tenant,
            build,
            entry,
            lambda: _post_reply(store, reply, build, entry, floor, buttons),
        )
    except _NotPosted:
        return False
    return True


async def _follow_once(
    ledger: Any, ref: SideEffectRef, effect: Callable[[], Awaitable[Any]], run: ParkedRun
) -> None:
    """Refresh or resume a run once per ledger key, so a worker restart posts no more buttons.

    A failed refresh releases its ledger entry, and the next sweep tries again.
    """
    try:
        await ledger.run_once(ref, effect)
    except Exception:  # noqa: BLE001  the reply still tells the team
        log.warning("could not refresh or resume %s", run.workflow_id, exc_info=True)


async def current_pin(execution_id: str) -> str:
    """Return the ID of the bundle the run reads now, the last one a Redo adopted or its first."""
    from services.coordination.manifest import recorded_config_bundle

    pinned, epoch = "", 0
    while (recorded := await recorded_config_bundle(execution_id, epoch=epoch)) is not None:
        pinned, epoch = str(recorded[1].get("id") or ""), epoch + 1
    return pinned


async def refresh_for_bundle(
    client: Any,
    settings: Any,
    bundle_id: str,
    *,
    store: SweepStore,
    ledger: Any,
    pin: Callable[[str], Awaitable[str]] = current_pin,
) -> list[str]:
    """Refresh the buttons of each gate park pinned to another bundle, once per run and bundle.

    The refreshed post offers Redo, which moves the run onto the bundle.
    """

    async def other_bundle(run: ParkedRun) -> str:
        return "" if await pin(run.execution_id) in ("", bundle_id) else bundle_id

    return await _refresh_parks(
        client, settings, store, ledger, BUNDLE_REFRESH_OPERATION, other_bundle
    )


async def _refresh_parks(
    client: Any,
    settings: Any,
    store: SweepStore,
    ledger: Any,
    operation: str,
    change: Callable[[ParkedRun], Awaitable[str]],
) -> list[str]:
    """Refresh the buttons of each gate park whose `change` names what moved, once per change.

    `change` returns an empty string for a run whose park nothing moved.
    """
    tenant = settings.tenant.strip()
    refreshed = []
    for listed in await store.parked_runs():
        live = await _live_state(client, listed.workflow_id)
        run = _with_state(listed, live) if live else listed
        if live == {} or not run.gate_park or not run.park_key:
            continue
        changed = await change(run)
        if not changed:
            continue
        await _follow_once(
            ledger,
            SideEffectRef(
                task_id=run.task_id,
                execution_id=run.execution_id,
                operation=operation,
                target=f"{tenant}:{run.workflow_id}:{changed}",
            ),
            lambda r=run: _refresh_buttons(client, r),
            run,
        )
        refreshed.append(run.workflow_id)
    return refreshed


async def _refresh_buttons(client: Any, run: ParkedRun) -> dict[str, Any]:
    await client.get_workflow_handle(run.workflow_id).execute_update(
        REFRESH_PARK_BUTTONS_UPDATE, args=[run.park_key], rpc_timeout=_RPC_TIMEOUT
    )
    return {"refreshed": True}


async def watch_bundle_activations(
    client: Any,
    settings: Any,
    active_bundle: Callable[[], str],
    *,
    interval: float,
    refresh: Callable[[str], Awaitable[list[str]]] | None = None,
) -> None:
    """Refresh the tenant's gate parks for the active bundle now and after each activation.

    The first pass covers a bundle activated while no worker ran.
    """
    run_refresh = refresh or (
        lambda bundle: refresh_for_bundle(
            client,
            settings,
            bundle,
            store=PostgresSweepStore(settings.tenant.strip()),
            ledger=_ledger(),
        )
    )
    seen = ""
    while True:
        bundle = active_bundle()
        if bundle and bundle != seen:
            try:
                refreshed = await run_refresh(bundle)
                seen = bundle
                log.info("bundle %s refreshed %d parked runs", bundle, len(refreshed))
            except Exception:  # noqa: BLE001  the next pass tries the bundle again
                log.exception("could not refresh the parked runs for bundle %s", bundle)
        await asyncio.sleep(interval)


async def current_image_digests(execution_id: str) -> dict[str, str]:
    """Return the image digests the run reads now, those the last Redo adopted or its first."""
    from services.coordination.manifest import recorded_pin

    digests: dict[str, str] = {}
    epoch = 0
    while (recorded := await recorded_pin(execution_id, epoch=epoch)) is not None:
        digests, epoch = recorded.image_digests, epoch + 1
    return digests


def _digest_set_id(digests: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(digests.items())).encode()).hexdigest()


async def refresh_for_image_tags(
    client: Any, settings: Any, *, store: SweepStore, ledger: Any
) -> list[str]:
    """Refresh the buttons of each gate park whose recorded tags moved, once per new digest set.

    The refreshed post offers Redo, which moves the run onto the digests its tags name now. Each
    distinct tag resolves once per pass, however many parked runs record it.
    """
    from services.integration.image_resolution import ImageResolutionError, resolve_digests

    resolved: dict[str, str] = {}
    unresolved: dict[str, str] = {}

    async def resolve(tag: str) -> None:
        try:
            resolved.update(await resolve_digests([tag]))
        except ImageResolutionError as exc:
            unresolved[tag] = str(exc)

    async def moved_set(run: ParkedRun) -> str:
        recorded = await current_image_digests(run.execution_id)
        new = [tag for tag in recorded if tag not in resolved and tag not in unresolved]
        await asyncio.gather(*(resolve(tag) for tag in new))
        failed = [tag for tag in recorded if tag in unresolved]
        if failed:
            log.warning(
                "could not resolve the image tags of %s: %s",
                run.workflow_id,
                "; ".join(unresolved[tag] for tag in failed),
            )
            return ""
        current = {tag: resolved.get(tag, recorded[tag]) for tag in recorded}
        moved = {tag: now for tag, now in current.items() if now != recorded[tag]}
        return _digest_set_id(moved) if moved else ""

    return await _refresh_parks(client, settings, store, ledger, IMAGE_REFRESH_OPERATION, moved_set)


async def watch_image_tags(
    client: Any,
    settings: Any,
    *,
    interval: float,
    refresh: Callable[[], Awaitable[list[str]]] | None = None,
) -> None:
    """Refresh the tenant's gate parks whose recorded image tags moved, on every pass."""
    run_refresh = refresh or (
        lambda: refresh_for_image_tags(
            client, settings, store=PostgresSweepStore(settings.tenant.strip()), ledger=_ledger()
        )
    )
    while True:
        try:
            refreshed = await run_refresh()
            if refreshed:
                log.info("moved image tags refreshed %d parked runs", len(refreshed))
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("could not refresh the parked runs whose image tags moved")
        await asyncio.sleep(interval)


def _sweep_ref(operation: str, tenant: str, build: str, run: ParkedRun) -> SideEffectRef:
    return SideEffectRef(
        task_id=run.task_id,
        execution_id=run.execution_id,
        operation=operation,
        target=f"{tenant}:{run.workflow_id}:{build}",
    )


async def _refresh(client: Any, run: ParkedRun) -> dict[str, Any]:
    if run.gate_park and run.park_key:
        await client.get_workflow_handle(run.workflow_id).execute_update(
            REFRESH_PARK_BUTTONS_UPDATE, args=[run.park_key], rpc_timeout=_RPC_TIMEOUT
        )
    return {"followed": True}


def _resumes(entry: SweptRun, build: str) -> bool:
    """Whether a code defect park from an older build now runs on this build.

    The run is on this build when the sweep moved it or a deploy moved it before the sweep.
    """
    run = entry.run
    return (
        entry.outcome.status in _ON_THIS_BUILD
        and run.reason == SuspendReason.AWAITING_FIX.value
        and run.resume_on == ResumeOn.NEWER_BUILD.value
        and is_newer_build(build, run.parked_build_id)
    )


async def _resume(client: Any, run: ParkedRun) -> dict[str, Any]:
    await client.get_workflow_handle(run.workflow_id).signal(
        RESUME_SIGNAL, ResumeOn.NEWER_BUILD.value
    )
    return {"resumed": True}


async def _resume_once(client: Any, ledger: Any, tenant: str, build: str, entry: SweptRun) -> None:
    """Resume a code defect park once per build.

    A park that waits for a newer build accepts any resume, so a second signal would wake a run
    that parked again on this build.
    """
    if _resumes(entry, build):
        await _follow_once(
            ledger,
            _sweep_ref(RESUME_OPERATION, tenant, build, entry.run),
            lambda r=entry.run: _resume(client, r),
            entry.run,
        )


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
    if not await reply(post, text, offered):
        raise _NotPosted(entry.run.workflow_id)
    return {"posted": True}


class _NotPosted(Exception):
    """A reply the Slack posting path did not take, which releases its ledger entry."""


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
        if not await await_posting_service(settings):
            log.warning(
                "the Slack posting service was not ready within %s, so the release sweep of "
                "build %s posts what it can",
                CURRENT_WAIT,
                settings.agent_build_id,
            )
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
