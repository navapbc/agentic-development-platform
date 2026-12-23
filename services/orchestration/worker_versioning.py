"""Temporal Worker Deployment registration for the platform workers.

Worker Versioning V1, the version sets behind `update_worker_build_id_compatibility`, is
deprecated from Temporal server 1.28.0, sunset in 1.31.0, served in 1.33 only when its dynamic
configuration opts in, and removed in 1.34, and temporalio 1.34.0 marks
`Worker(build_id=..., use_worker_versioning=True)` deprecated in its favour.
Worker Deployments replace it. A deployment version spans every task queue its workers poll,
so a `PINNED` execution keeps its activities on the version that started it even when they run
on another queue.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum

from google.protobuf.field_mask_pb2 import FieldMask
from temporalio.api.common.v1 import WorkflowExecution as WorkflowExecutionProto
from temporalio.api.deployment.v1 import WorkerDeploymentVersion as DeploymentVersionProto
from temporalio.api.enums.v1 import VersionDrainageStatus
from temporalio.api.workflow.v1 import VersioningOverride as VersioningOverrideProto
from temporalio.api.workflow.v1 import WorkflowExecutionOptions as WorkflowExecutionOptionsProto
from temporalio.api.workflowservice.v1 import (
    DeleteWorkerDeploymentVersionRequest,
    DescribeWorkerDeploymentRequest,
    DescribeWorkerDeploymentVersionRequest,
    SetWorkerDeploymentCurrentVersionRequest,
    UpdateWorkflowExecutionOptionsRequest,
)
from temporalio.client import Client
from temporalio.common import VersioningBehavior, WorkerDeploymentVersion
from temporalio.service import RPCError
from temporalio.worker import WorkerDeploymentConfig

from services.orchestration.suspension import is_newer_build

log = logging.getLogger("worker-versioning")

POLLER_WAIT_SECONDS = 120.0
POLLER_POLL_INTERVAL_SECONDS = 2.0
CONFLICT_RETRIES = 5
REPIN_ATTEMPTS = 6
REPIN_RETRY_SECONDS = 10.0


def deployment_config(settings) -> WorkerDeploymentConfig:
    return WorkerDeploymentConfig(
        version=WorkerDeploymentVersion(
            deployment_name=settings.worker_deployment_name,
            build_id=settings.agent_build_id,
        ),
        use_worker_versioning=True,
        default_versioning_behavior=VersioningBehavior.PINNED,
    )


async def _describe_deployment(client: Client, deployment_name: str):
    return await client.workflow_service.describe_worker_deployment(
        DescribeWorkerDeploymentRequest(namespace=client.namespace, deployment_name=deployment_name)
    )


def _current_build_id(described) -> str:
    return described.worker_deployment_info.routing_config.current_deployment_version.build_id


async def _await_version_pollers(
    client: Client,
    settings,
    task_queues: list[str],
    timeout: float,
) -> None:
    """Wait until the server lists this version on every task queue this process polls.

    A version registers when one of its workers polls, so setting it current before then is
    refused. Each worker process waits for its own queues, and the deployment version
    accumulates the queues of every process that shares the build identifier.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    version = DeploymentVersionProto(
        deployment_name=settings.worker_deployment_name, build_id=settings.agent_build_id
    )
    wanted = set(task_queues)
    while True:
        try:
            described = await client.workflow_service.describe_worker_deployment_version(
                DescribeWorkerDeploymentVersionRequest(
                    namespace=client.namespace, deployment_version=version
                )
            )
            listed = {
                info.name for info in described.worker_deployment_version_info.task_queue_infos
            }
            if wanted.issubset(listed):
                return
        except RPCError as exc:
            last = exc
            log.debug("deployment version not registered yet: %s", exc)
        else:
            last = None
        if asyncio.get_running_loop().time() >= deadline:
            raise SystemExit(
                f"build {settings.agent_build_id!r} of worker deployment "
                f"{settings.worker_deployment_name!r} did not register task queues "
                f"{sorted(wanted)} within {timeout:.0f}s, so the server cannot route work to "
                f"it. Check that the Temporal server supports Worker Deployments, or set "
                f"WORKER_VERSIONING_ENABLED=false to run unversioned."
                + (f" Server reported: {last}" if last is not None else "")
            )
        await asyncio.sleep(POLLER_POLL_INTERVAL_SECONDS)


async def set_current_version(
    client: Client,
    settings,
    task_queues: list[str],
    *,
    poller_timeout: float = POLLER_WAIT_SECONDS,
) -> None:
    """Route new executions to this build once its workers poll, leaving older ones draining.

    A worker restarted on a superseded build keeps draining the executions pinned to it rather
    than taking routing back from a newer build, so the current version only moves forward.
    """
    deployment_name = settings.worker_deployment_name
    build_id = settings.agent_build_id
    await _await_version_pollers(client, settings, task_queues, poller_timeout)

    for _ in range(CONFLICT_RETRIES):
        described = await _describe_deployment(client, deployment_name)
        current = _current_build_id(described)
        if current == build_id:
            log.info("build %s is already the current version of %s", build_id, deployment_name)
            return
        if current and not is_newer_build(build_id, current):
            log.warning(
                "build %s stays current on %s because it outranks this worker's build %s, so "
                "new executions route to %s and not to the code this worker is running. Run "
                "`inv local-up` to rebuild and restart the workers on a build that outranks "
                "%s.",
                current,
                deployment_name,
                build_id,
                current,
                current,
            )
            return
        try:
            await client.workflow_service.set_worker_deployment_current_version(
                SetWorkerDeploymentCurrentVersionRequest(
                    namespace=client.namespace,
                    deployment_name=deployment_name,
                    build_id=build_id,
                    conflict_token=described.conflict_token,
                    identity=f"worker-{build_id}",
                    # Only the workflow worker reaches this point, and the activity and review
                    # workers of its build may not poll yet, so their queues may be unregistered.
                    ignore_missing_task_queues=True,
                )
            )
        except RPCError as exc:
            if _current_build_id(await _describe_deployment(client, deployment_name)) == build_id:
                log.info(
                    "build %s became current on %s while this worker was setting it",
                    build_id,
                    deployment_name,
                )
                return
            if _is_conflict(exc):
                continue
            raise SystemExit(
                f"could not make build {build_id!r} the current version of worker deployment "
                f"{deployment_name!r}, so the server would route new executions to another "
                f"build. Check that the Temporal server supports Worker Deployments, prune "
                f"drained versions with `inv prune-worker-versions` when the deployment has "
                f"reached its version ceiling, or set WORKER_VERSIONING_ENABLED=false to run "
                f"unversioned. Server reported: {exc}"
            ) from exc
        else:
            log.info("build %s is the current version of %s", build_id, deployment_name)
            return

    raise SystemExit(
        f"could not make build {build_id!r} the current version of worker deployment "
        f"{deployment_name!r} after {CONFLICT_RETRIES} attempts, because another worker kept "
        f"changing it first."
    )


async def current_build(client: Client, deployment_name: str) -> str:
    """The build the worker deployment routes new executions to, or empty when it has none."""
    return _current_build_id(await _describe_deployment(client, deployment_name))


def _is_conflict(exc: RPCError) -> bool:
    return "conflict token" in str(exc).lower()


async def pinned_executions(client: Client, deployment_name: str, build_id: str) -> list[str]:
    """Return the ids of every running execution pinned to one deployment version.

    Stopping that version's workers leaves each of these with nowhere to run its next workflow
    task, so the caller can report them before it replaces the workers. The list is complete,
    because a settle check compares two lists and two partial lists can differ in which
    executions they hold.
    """
    return list(await pinned_execution_queues(client, deployment_name, build_id))


async def pinned_execution_queues(
    client: Client, deployment_name: str, build_id: str
) -> dict[str, str]:
    """Return the task queue of every running execution pinned to one deployment version.

    The deployment spans every tenant, and the queue names the tenant whose workers serve a run.
    """
    query = (
        'ExecutionStatus = "Running" '
        'AND TemporalWorkflowVersioningBehavior = "Pinned" '
        f'AND TemporalWorkerDeploymentVersion = "{deployment_name}:{build_id}"'
    )
    return {execution.id: execution.task_queue async for execution in client.list_workflows(query)}


def pinned_build(description) -> str:
    """The build a run's workflow tasks route to, from its override or else its version."""
    info = description.raw_description.workflow_execution_info.versioning_info
    override = info.versioning_override
    if override.HasField("pinned") and override.pinned.version.build_id:
        return override.pinned.version.build_id
    return info.deployment_version.build_id


class RepinStatus(StrEnum):
    MOVED = "moved"
    CURRENT = "current"
    BUSY = "busy"
    CANNOT_REPLAY = "cannot_replay"
    VERSIONING_OFF = "versioning_off"
    NOT_DEPLOYMENT_CURRENT = "not_deployment_current"


@dataclass(frozen=True)
class RepinOutcome:
    status: RepinStatus
    pinned_build: str = ""
    error: str = ""

    @property
    def moved(self) -> bool:
        return self.status is RepinStatus.MOVED


def _replayer():
    from temporalio.worker import Replayer

    from services.orchestration.workflow_registry import WORKFLOWS, workflow_runner

    return Replayer(workflows=WORKFLOWS, workflow_runner=workflow_runner())


async def _replay_failure(replayer, handle) -> str:
    replayed = await replayer.replay_workflow(
        await handle.fetch_history(), raise_on_replay_failure=False
    )
    return "" if replayed.replay_failure is None else str(replayed.replay_failure)


def _in_flight(raw) -> bool:
    return bool(raw.pending_activities or raw.pending_children)


async def repin_if_replayable(client: Client, settings, workflow_id: str) -> RepinOutcome:
    """Move a run pinned to an older build onto this one when this build replays its history.

    Only a process on the deployment's current build repins, so the replay checks the code that
    then runs the execution. A run whose history this build cannot replay, because a change since
    its build is not guarded by a patch, stays on its build, which its drain slot keeps serving.
    So does a run with an activity or child workflow in flight, whose history keeps growing on
    its build, and a run whose history grew while the replay ran, which the replay did not see.
    A run whose history grew between that check and the move replays again, and moves back to
    its build when this build cannot replay the longer history. The description that shows each
    of these comes from the server, so a run whose build no longer polls can still move.
    """
    if not settings.worker_versioning_enabled:
        return RepinOutcome(RepinStatus.VERSIONING_OFF)
    current = await current_build(client, settings.worker_deployment_name)
    if not current or current != settings.agent_build_id:
        return RepinOutcome(RepinStatus.NOT_DEPLOYMENT_CURRENT)
    handle = client.get_workflow_handle(workflow_id)
    described = await handle.describe()
    pinned = pinned_build(described)
    if not pinned or not is_newer_build(current, pinned):
        return RepinOutcome(RepinStatus.CURRENT, pinned)
    raw = described.raw_description
    if _in_flight(raw):
        log.info(
            "%s stays on build %s, because it is running rather than parked", workflow_id, pinned
        )
        return RepinOutcome(RepinStatus.BUSY, pinned)
    length = raw.workflow_execution_info.history_length
    replayer = _replayer()
    failure = await _replay_failure(replayer, handle)
    if failure:
        log.warning(
            "%s stays on build %s, because build %s does not replay its history: %s",
            workflow_id,
            pinned,
            current,
            failure,
        )
        return RepinOutcome(RepinStatus.CANNOT_REPLAY, pinned, failure)
    if (await handle.describe()).raw_description.workflow_execution_info.history_length != length:
        log.info(
            "%s stays on build %s, because its history grew during the replay", workflow_id, pinned
        )
        return RepinOutcome(RepinStatus.BUSY, pinned)
    await move_to_current_version(client, settings, workflow_id)
    if (await handle.describe()).raw_description.workflow_execution_info.history_length != length:
        regrown = await _replay_failure(replayer, handle)
        if regrown:
            await _pin_to_build(client, settings, workflow_id, pinned)
            log.warning(
                "%s moved back to build %s, because its history grew before the move and "
                "build %s does not replay it: %s",
                workflow_id,
                pinned,
                current,
                regrown,
            )
            return RepinOutcome(RepinStatus.CANNOT_REPLAY, pinned, regrown)
    log.info("moved %s from build %s to build %s", workflow_id, pinned, current)
    return RepinOutcome(RepinStatus.MOVED, pinned)


@dataclass(frozen=True)
class ReplayFailure:
    workflow_id: str
    pinned_build: str
    error: str


async def unreplayable_parked_runs(
    client: Client, settings, build_id: str = ""
) -> list[ReplayFailure]:
    """Replay every parked run pinned to an older build with this process's workflows.

    A parked run is a running execution with no activity or child workflow in flight, across
    every tenant. None of them moves. A run still running stays on its build's drain worker and
    is not checked. The build comes from each run's description, because a pinning override
    routes the run without changing the version visibility reports.
    """
    build = build_id or settings.agent_build_id
    query = 'ExecutionStatus = "Running" AND TemporalWorkflowVersioningBehavior = "Pinned"'
    replayer = _replayer()
    failures: list[ReplayFailure] = []
    async for execution in client.list_workflows(query):
        handle = client.get_workflow_handle(execution.id)
        described = await handle.describe()
        pinned = pinned_build(described)
        if not is_newer_build(build, pinned):
            continue
        if _in_flight(described.raw_description):
            continue
        failure = await _replay_failure(replayer, handle)
        if failure:
            failures.append(ReplayFailure(execution.id, pinned, failure))
    return failures


async def stranded_executions(client: Client, settings, outgoing: str, build_id: str) -> list[str]:
    """The executions pinned to ``outgoing`` that a replacement of its workers would stop.

    Those are the runs with a step in flight, and the parked runs this process's workflows cannot
    replay. A parked run that replays moves to this build at the release sweep.
    """
    pinned = await pinned_executions(client, settings.worker_deployment_name, outgoing)
    if not pinned:
        return []
    unreplayable = {
        failure.workflow_id: failure.error.splitlines()[0] if failure.error else ""
        for failure in await unreplayable_parked_runs(client, settings, build_id)
    }
    stranded = []
    for workflow_id in pinned:
        if workflow_id in unreplayable:
            stranded.append(f"{workflow_id} cannot replay: {unreplayable[workflow_id]}")
            continue
        described = await client.get_workflow_handle(workflow_id).describe()
        if _in_flight(described.raw_description):
            stranded.append(f"{workflow_id} has a step in flight")
    return stranded


async def move_pinned_runs(
    client: Client,
    settings,
    build_id: str,
    *,
    attempts: int = REPIN_ATTEMPTS,
    retry_seconds: float = REPIN_RETRY_SECONDS,
) -> dict[str, RepinOutcome]:
    """Move every run pinned to ``build_id`` onto this build, returning each run's outcome.

    A replaced worker finishes its running activities before it exits, so a run with a step in
    flight at one attempt is tried again until ``attempts`` run out.
    """
    pending = await pinned_executions(client, settings.worker_deployment_name, build_id)
    outcomes: dict[str, RepinOutcome] = {}
    for attempt in range(attempts):
        busy = []
        for workflow_id in pending:
            outcomes[workflow_id] = await repin_if_replayable(client, settings, workflow_id)
            if outcomes[workflow_id].status is RepinStatus.BUSY:
                busy.append(workflow_id)
        pending = busy
        if not pending:
            break
        if attempt + 1 < attempts:
            await asyncio.sleep(retry_seconds)
    return outcomes


async def move_to_current_version(client: Client, settings, workflow_id: str) -> None:
    """Repin a parked execution to this build so its next workflow task runs here.

    A signal on its own does not move a pinned execution. The workflow task the signal creates
    routes to the version that pinned the execution, which either no longer polls, leaving the
    execution stalled, or still runs the build the execution parked to escape.
    """
    if not settings.worker_versioning_enabled:
        return
    await _pin_to_build(client, settings, workflow_id, settings.agent_build_id)


async def _pin_to_build(client: Client, settings, workflow_id: str, build_id: str) -> None:
    pinned = VersioningOverrideProto.PinnedOverride(
        behavior=VersioningOverrideProto.PinnedOverrideBehavior.PINNED_OVERRIDE_BEHAVIOR_PINNED,
        version=DeploymentVersionProto(
            build_id=build_id,
            deployment_name=settings.worker_deployment_name,
        ),
    )
    await client.workflow_service.update_workflow_execution_options(
        UpdateWorkflowExecutionOptionsRequest(
            namespace=client.namespace,
            workflow_execution=WorkflowExecutionProto(workflow_id=workflow_id),
            workflow_execution_options=WorkflowExecutionOptionsProto(
                versioning_override=VersioningOverrideProto(pinned=pinned)
            ),
            update_mask=FieldMask(paths=["versioning_override"]),
            identity=f"resume-parked-{settings.agent_build_id}",
        )
    )


async def prune_drained_versions(client: Client, settings) -> tuple[list[str], list[str]]:
    """Delete every drained version of the deployment, returning the deleted and kept builds.

    A version the server keeps counts against the deployment version ceiling, and a drained
    version has no execution left that could be pinned to it. The server refuses to delete a
    version whose task queues still have pollers, which happens when a worker on that build is
    still running, so one refusal leaves the remaining versions to the rest of the pass.
    """
    described = await _describe_deployment(client, settings.worker_deployment_name)
    deleted: list[str] = []
    kept: list[str] = []
    for summary in described.worker_deployment_info.version_summaries:
        status = summary.drainage_info.status or summary.drainage_status
        if status != VersionDrainageStatus.VERSION_DRAINAGE_STATUS_DRAINED:
            continue
        build_id = summary.deployment_version.build_id
        try:
            await client.workflow_service.delete_worker_deployment_version(
                DeleteWorkerDeploymentVersionRequest(
                    namespace=client.namespace,
                    deployment_version=summary.deployment_version,
                    identity="prune-worker-versions",
                )
            )
        except RPCError as exc:
            kept.append(build_id)
            log.warning(
                "kept drained build %s of worker deployment %s, server reported: %s",
                build_id,
                settings.worker_deployment_name,
                exc,
            )
            continue
        deleted.append(build_id)
        log.info(
            "deleted drained build %s of worker deployment %s",
            build_id,
            settings.worker_deployment_name,
        )
    return deleted, kept
