"""Worker Deployment pinning against a Temporal dev server.

Covers what a recording double cannot. The workflow runs on one task queue and its review
activity on another, and a `PINNED` execution has to keep both on the version that started it
after a newer version becomes current.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta

import pytest
from services.orchestration.suspension import (
    RESUME_SIGNAL,
    SUSPENSION_STATE_QUERY,
    ResumeOn,
    SuspendReason,
)
from services.orchestration.worker_versioning import (
    deployment_config,
    move_to_current_version,
    pinned_executions,
    set_current_version,
)
from temporalio import activity, workflow
from temporalio.api.enums.v1 import VersioningBehavior as VersioningBehaviorProto
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

MAIN_QUEUE = "versioning-main"
REVIEW_QUEUE = "versioning-review"
MAIN_ACTIVITY = "report_main_build"
REVIEW_ACTIVITY = "report_review_build"


@dataclass(frozen=True)
class _VersionSettings:
    agent_build_id: str
    worker_deployment_name: str
    worker_versioning_enabled: bool = True
    tenant: str = "adp"


@workflow.defn(name="BuildPinningWorkflow")
class BuildPinningWorkflow:
    def __init__(self) -> None:
        self._released = False

    @workflow.run
    async def run(self) -> dict[str, str]:
        await workflow.wait_condition(lambda: self._released)
        return {
            "workflow_queue": await workflow.execute_activity(
                MAIN_ACTIVITY, start_to_close_timeout=timedelta(seconds=30)
            ),
            "review_queue": await workflow.execute_activity(
                REVIEW_ACTIVITY,
                task_queue=REVIEW_QUEUE,
                start_to_close_timeout=timedelta(seconds=30),
            ),
        }

    @workflow.signal
    def release(self) -> None:
        self._released = True


@workflow.defn(name="CodeDefectParkWorkflow")
class CodeDefectParkWorkflow:
    """A run parked for a code defect until a newer build resumes it."""

    def __init__(self) -> None:
        self._resumed = False
        self._parked_build = ""

    @workflow.run
    async def run(self, parked_build: str) -> str:
        self._parked_build = parked_build
        await workflow.wait_condition(lambda: self._resumed)
        return await workflow.execute_activity(
            MAIN_ACTIVITY, start_to_close_timeout=timedelta(seconds=30)
        )

    @workflow.signal(name=RESUME_SIGNAL)
    def resume(self, trigger: str = "") -> None:
        self._resumed = True

    @workflow.query(name=SUSPENSION_STATE_QUERY)
    def suspension_state(self) -> dict[str, str]:
        return {
            "reason": SuspendReason.AWAITING_FIX.value,
            "stage": "push_branch",
            "parked_build_id": self._parked_build,
            "resume_on": ResumeOn.NEWER_BUILD.value,
        }


def _reporter(name: str, build_id: str):
    @activity.defn(name=name)
    async def report() -> str:
        return build_id

    return report


def _workers(client: Client, settings: _VersionSettings) -> list[Worker]:
    config = deployment_config(settings)
    return [
        Worker(
            client,
            task_queue=MAIN_QUEUE,
            workflows=[BuildPinningWorkflow, CodeDefectParkWorkflow],
            activities=[_reporter(MAIN_ACTIVITY, settings.agent_build_id)],
            deployment_config=config,
        ),
        Worker(
            client,
            task_queue=REVIEW_QUEUE,
            activities=[_reporter(REVIEW_ACTIVITY, settings.agent_build_id)],
            deployment_config=config,
        ),
    ]


async def _deploy(client: Client, settings: _VersionSettings, stack) -> None:
    for worker in _workers(client, settings):
        await stack.enter_async_context(worker)
    await set_current_version(client, settings, [MAIN_QUEUE, REVIEW_QUEUE])


@pytest.mark.asyncio
async def test_a_pinned_execution_keeps_both_queues_on_the_build_that_started_it() -> None:
    deployment = f"versioning-test-{uuid.uuid4().hex[:8]}"
    first = _VersionSettings("0.3.0.20261028093000", deployment)
    second = _VersionSettings("0.3.0.20261029093000", deployment)

    async with await WorkflowEnvironment.start_local() as env, AsyncExitStack() as stack:
        await _deploy(env.client, first, stack)

        in_flight = await env.client.start_workflow(
            BuildPinningWorkflow.run, id=f"pinned-{uuid.uuid4().hex[:8]}", task_queue=MAIN_QUEUE
        )
        versioning = await _await_version_claim(in_flight)
        assert versioning.behavior == VersioningBehaviorProto.VERSIONING_BEHAVIOR_PINNED
        assert versioning.deployment_version.build_id == first.agent_build_id

        await _deploy(env.client, second, stack)

        await in_flight.signal(BuildPinningWorkflow.release)
        assert await in_flight.result() == {
            "workflow_queue": first.agent_build_id,
            "review_queue": first.agent_build_id,
        }

        started_after = await env.client.start_workflow(
            BuildPinningWorkflow.run, id=f"current-{uuid.uuid4().hex[:8]}", task_queue=MAIN_QUEUE
        )
        await started_after.signal(BuildPinningWorkflow.release)
        assert await started_after.result() == {
            "workflow_queue": second.agent_build_id,
            "review_queue": second.agent_build_id,
        }


@pytest.mark.asyncio
async def test_a_parked_execution_moves_to_the_current_build_before_it_is_resumed() -> None:
    deployment = f"versioning-move-{uuid.uuid4().hex[:8]}"
    parked_on = _VersionSettings("0.3.0.20261028093000", deployment)
    resumed_on = _VersionSettings("0.3.0.20261029093000", deployment)

    async with await WorkflowEnvironment.start_local() as env, AsyncExitStack() as stack:
        async with AsyncExitStack() as retired:
            await _deploy(env.client, parked_on, retired)
            parked = await env.client.start_workflow(
                BuildPinningWorkflow.run,
                id=f"parked-{uuid.uuid4().hex[:8]}",
                task_queue=MAIN_QUEUE,
            )
            claimed = await _await_version_claim(parked)
            assert claimed.deployment_version.build_id == parked_on.agent_build_id

        await _deploy(env.client, resumed_on, stack)
        assert await pinned_executions(env.client, deployment, parked_on.agent_build_id) == [
            parked.id
        ]
        await move_to_current_version(env.client, resumed_on, parked.id)
        assert await pinned_executions(env.client, deployment, parked_on.agent_build_id) == []

        await parked.signal(BuildPinningWorkflow.release)
        assert await parked.result() == {
            "workflow_queue": resumed_on.agent_build_id,
            "review_queue": resumed_on.agent_build_id,
        }


class _ParkedStore:
    def __init__(self, runs: list) -> None:
        self._runs = runs

    async def parked_runs(self) -> list:
        return list(self._runs)

    async def park_post(self, execution_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_the_release_sweep_resumes_code_defect_parks_a_deploy_moved_first() -> None:
    from services.coordination.idempotency import InMemorySideEffectLedger
    from services.orchestration.release_floor import ReleaseFloor
    from services.orchestration.release_sweep import ParkedRun, sweep_release

    deployment = f"versioning-sweep-{uuid.uuid4().hex[:8]}"
    parked_on = _VersionSettings("0.3.0.20261028093000", deployment)
    resumed_on = _VersionSettings("0.3.0.20261029093000", deployment)

    async with await WorkflowEnvironment.start_local() as env, AsyncExitStack() as stack:
        async with AsyncExitStack() as retired:
            await _deploy(env.client, parked_on, retired)
            parked = [
                await env.client.start_workflow(
                    CodeDefectParkWorkflow.run,
                    parked_on.agent_build_id,
                    id=f"defect-{index}-{uuid.uuid4().hex[:8]}",
                    task_queue=MAIN_QUEUE,
                )
                for index in range(3)
            ]
            for handle in parked:
                await _await_version_claim(handle)

        await _deploy(env.client, resumed_on, stack)
        for handle in parked:
            await move_to_current_version(env.client, resumed_on, handle.id)

        async def reply(post, text, blocks) -> bool:
            return True

        async def summarize(subject, body) -> None:
            return None

        await sweep_release(
            env.client,
            resumed_on,
            store=_ParkedStore(
                [
                    ParkedRun(
                        workflow_id=handle.id,
                        execution_id=handle.id,
                        task_id=handle.id,
                        reason=SuspendReason.AWAITING_FIX.value,
                        parked_build_id=parked_on.agent_build_id,
                        resume_on=ResumeOn.NEWER_BUILD.value,
                    )
                    for handle in parked
                ]
            ),
            ledger=InMemorySideEffectLedger(),
            reply=reply,
            summarize=summarize,
            floor=ReleaseFloor(),
        )

        results = await asyncio.wait_for(
            asyncio.gather(*(handle.result() for handle in parked)), timeout=60
        )
        assert results == [resumed_on.agent_build_id] * 3


async def _await_version_claim(handle, timeout: float = 30.0):
    """Return the versioning the server recorded once a worker claimed the execution."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        described = await handle.describe()
        versioning = described.raw_description.workflow_execution_info.versioning_info
        if versioning.deployment_version.build_id:
            return versioning
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("no worker claimed the execution")
        await asyncio.sleep(0.5)
