"""Role selection and worker construction for the Temporal worker entry point."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from typing import Any, cast

import pytest
from scripts.config import get_settings
from scripts.tenant_registry import State
from services.orchestration import worker as worker_module
from services.orchestration.task_queues import WorkflowNamespaces
from services.orchestration.worker import (
    WORKER_ROLE_ACTIVITY,
    WORKER_ROLE_ALL,
    WORKER_ROLE_REVIEW,
    WORKER_ROLE_WORKFLOW,
    NamespaceWorkers,
    _resolve_role,
    _scrub_workspace_credentials,
    _shut_down_on_sigterm,
    build_worker,
)
from services.orchestration.worker_versioning import prune_drained_versions, set_current_version
from temporalio.api.enums.v1 import VersionDrainageStatus
from temporalio.client import Client
from temporalio.common import VersioningBehavior
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from tests.registry_fakes import RegistryBucket, platform_settings, record, serve_registry


def test_resolve_role_defaults_to_all(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WORKER_ROLE", raising=False)
    assert _resolve_role() == WORKER_ROLE_ALL


def test_resolve_role_normalizes_case_and_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_ROLE", "  Workflow  ")
    assert _resolve_role() == WORKER_ROLE_WORKFLOW


def test_resolve_role_rejects_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_ROLE", "bogus")
    with pytest.raises(SystemExit):
        _resolve_role()


async def test_build_worker_workflow_role_runs_only_its_platform_local_activities() -> None:
    from services.orchestration.temporal_activities.limits import read_run_budget
    from services.review.verifier import ReviewVerificationWorkflow, request_review_verification

    async with await WorkflowEnvironment.start_time_skipping() as env:
        tenant = Client(**{**env.client.config(), "namespace": "tenant-adp"})
        async with build_worker(tenant, "q-workflow", WORKER_ROLE_WORKFLOW) as worker:
            config = worker.config()
        assert "workflows" in config
        assert "activities" in config
        assert "no_remote_activities" in config
        assert config["workflows"]
        assert ReviewVerificationWorkflow not in config["workflows"]
        assert list(config["activities"]) == [read_run_budget, request_review_verification]
        assert config["no_remote_activities"] is True


async def test_only_the_platform_namespace_worker_runs_the_review_verification() -> None:
    from services.review.verifier import (
        ReviewVerificationWorkflow,
        deliver_review_verification,
        verify_review_verdict,
    )

    async with await WorkflowEnvironment.start_time_skipping() as env:
        platform = Client(**{**env.client.config(), "namespace": "platform"})
        async with build_worker(platform, "q-workflow", WORKER_ROLE_WORKFLOW) as worker:
            config = worker.config()
        assert "workflows" in config
        assert "activities" in config
        assert ReviewVerificationWorkflow in config["workflows"]
        assert {verify_review_verdict, deliver_review_verification} <= set(config["activities"])


async def test_build_worker_activity_role_registers_only_activities() -> None:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with build_worker(env.client, "q-activity", WORKER_ROLE_ACTIVITY) as worker:
            config = worker.config()
        assert "activities" in config
        assert "workflows" in config
        assert config["activities"]
        assert not config["workflows"]


@pytest.mark.parametrize("role", [WORKER_ROLE_ACTIVITY, WORKER_ROLE_REVIEW, WORKER_ROLE_ALL])
async def test_an_activity_worker_lets_the_longest_single_attempt_activity_finish_on_shutdown(
    role: str,
) -> None:
    from datetime import timedelta

    from services.orchestration.temporal_workflows.draft_pull_request import (
        DraftPullRequestInput,
    )

    longest = timedelta(seconds=DraftPullRequestInput.activity_timeout_seconds)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        build_worker(env.client, f"q-{role}", role) as worker,
    ):
        config = worker.config()
    assert "graceful_shutdown_timeout" in config
    assert config["graceful_shutdown_timeout"] >= longest


class _SlotServices:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started: list[str] = []

        async def install(client, settings) -> None:
            self.started.append("schedules")

        async def socket_mode(settings, client):
            self.started.append("socket_mode")
            return "socket"

        def approver_refresh(settings):
            self.started.append("approver_refresh")
            return "refresh"

        monkeypatch.setattr(
            "services.orchestration.tenant_pinning.install_tenant_schedules", install
        )
        monkeypatch.setattr(
            "services.integration.slack.socket_client.start_socket_mode", socket_mode
        )
        monkeypatch.setattr(
            "services.integration.slack.approver_groups.start_approver_group_refresh",
            approver_refresh,
        )


async def test_a_drain_slot_worker_installs_no_schedule_and_takes_no_slack_interaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _SlotServices(monkeypatch)
    monkeypatch.setenv("WORKER_SLOT", "drain")

    started = await worker_module._start_current_slot_services(
        cast(Client, object()), get_settings(), WORKER_ROLE_ACTIVITY
    )

    assert started == (None, None)
    assert services.started == []


async def test_a_current_slot_worker_installs_its_schedules_and_opens_slack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = _SlotServices(monkeypatch)
    monkeypatch.delenv("WORKER_SLOT", raising=False)

    started = await worker_module._start_current_slot_services(
        cast(Client, object()), get_settings(), WORKER_ROLE_ACTIVITY
    )

    assert started == ("socket", "refresh")
    assert services.started == ["schedules", "socket_mode", "approver_refresh"]


async def test_build_worker_all_role_registers_both() -> None:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with build_worker(env.client, "q-all", WORKER_ROLE_ALL) as worker:
            config = worker.config()
        assert "workflows" in config
        assert "activities" in config
        assert config["workflows"]
        assert config["activities"]


async def test_build_worker_pins_the_build_id_when_versioning_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKER_VERSIONING_ENABLED", "true")
    monkeypatch.setenv("AGENT_BUILD_ID", "0.3.0.20261028093000")
    monkeypatch.setenv("WORKER_DEPLOYMENT_NAME", "agent-platform")
    get_settings.cache_clear()
    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with build_worker(env.client, "q-versioned", WORKER_ROLE_ACTIVITY) as worker:
                config = worker.config()
            assert "deployment_config" in config
            assert "build_id" in config
            deployment = config["deployment_config"]
            assert deployment is not None
            assert deployment.use_worker_versioning is True
            assert deployment.default_versioning_behavior is VersioningBehavior.PINNED
            assert deployment.version.build_id == "0.3.0.20261028093000"
            assert deployment.version.deployment_name == "agent-platform"
            assert not config["build_id"]
    finally:
        get_settings.cache_clear()


async def test_build_worker_leaves_versioning_off_when_the_setting_is_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKER_VERSIONING_ENABLED", "false")
    get_settings.cache_clear()
    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with build_worker(env.client, "q-unversioned", WORKER_ROLE_ACTIVITY) as worker:
                config = worker.config()
            assert "deployment_config" in config
            assert "build_id" in config
            assert config["deployment_config"] is None
            assert not config["build_id"]
    finally:
        get_settings.cache_clear()


async def test_set_current_version_routes_new_work_to_this_build() -> None:
    client = _RecordingClient(queues={"0.3.0.20261028093000": {"q-one", "q-two"}})

    await set_current_version(
        cast(Client, client),
        _BuildSettings("0.3.0.20261028093000"),
        ["q-one", "q-two"],
        poller_timeout=1.0,
    )

    assert client.workflow_service.set_calls == [("agent-platform", "0.3.0.20261028093000")]


async def test_set_current_version_waits_for_the_queues_this_worker_polls() -> None:
    client = _RecordingClient(
        queues={"0.3.0.20261028093000": {"q-one"}},
        queues_after_describes=(2, {"0.3.0.20261028093000": {"q-one", "q-two"}}),
    )

    await set_current_version(
        cast(Client, client),
        _BuildSettings("0.3.0.20261028093000"),
        ["q-one", "q-two"],
        poller_timeout=30.0,
    )

    assert client.workflow_service.set_calls == [("agent-platform", "0.3.0.20261028093000")]


async def test_set_current_version_refuses_a_build_the_server_never_registers() -> None:
    client = _RecordingClient(queues={})

    with pytest.raises(SystemExit, match="did not register task queues"):
        await set_current_version(
            cast(Client, client),
            _BuildSettings("0.3.0.20261028093000"),
            ["q-one"],
            poller_timeout=1.0,
        )


async def test_set_current_version_leaves_a_newer_build_current() -> None:
    client = _RecordingClient(
        queues={"0.3.0.20261028093000": {"q-one"}}, current="0.3.0.20261029093000"
    )

    await set_current_version(
        cast(Client, client), _BuildSettings("0.3.0.20261028093000"), ["q-one"], poller_timeout=1.0
    )

    assert client.workflow_service.set_calls == []


async def test_set_current_version_accepts_a_build_already_current() -> None:
    client = _RecordingClient(
        queues={"0.3.0.20261028093000": {"q-one"}}, current="0.3.0.20261028093000"
    )

    await set_current_version(
        cast(Client, client), _BuildSettings("0.3.0.20261028093000"), ["q-one"], poller_timeout=1.0
    )

    assert client.workflow_service.set_calls == []


async def test_set_current_version_retries_a_token_another_worker_consumed() -> None:
    client = _RecordingClient(
        queues={"0.3.0.20261028093000": {"q-one"}},
        set_errors=[RPCError("conflict token mismatch", RPCStatusCode.FAILED_PRECONDITION, b"")],
    )

    await set_current_version(
        cast(Client, client), _BuildSettings("0.3.0.20261028093000"), ["q-one"], poller_timeout=1.0
    )

    assert len(client.workflow_service.set_calls) == 2


async def test_set_current_version_refuses_to_start_when_the_server_rejects_it() -> None:
    client = _RecordingClient(
        queues={"0.3.0.20261028093000": {"q-one"}},
        set_errors=[RPCError("deployments disabled", RPCStatusCode.PERMISSION_DENIED, b"")],
    )

    with pytest.raises(SystemExit, match="WORKER_VERSIONING_ENABLED=false"):
        await set_current_version(
            cast(Client, client),
            _BuildSettings("0.3.0.20261028093000"),
            ["q-one"],
            poller_timeout=1.0,
        )


async def test_prune_drained_versions_deletes_only_the_drained_ones() -> None:
    client = _RecordingClient(
        queues={},
        summaries=[
            ("0.3.0.20261026093000", VersionDrainageStatus.VERSION_DRAINAGE_STATUS_DRAINED),
            ("0.3.0.20261027093000", VersionDrainageStatus.VERSION_DRAINAGE_STATUS_DRAINING),
            ("0.3.0.20261028093000", VersionDrainageStatus.VERSION_DRAINAGE_STATUS_UNSPECIFIED),
        ],
    )

    deleted, kept = await prune_drained_versions(
        cast(Client, client), _BuildSettings("0.3.0.20261028093000")
    )

    assert deleted == ["0.3.0.20261026093000"]
    assert kept == []
    assert client.workflow_service.deleted == ["0.3.0.20261026093000"]


async def test_prune_drained_versions_keeps_a_version_the_server_refuses_to_delete() -> None:
    client = _RecordingClient(
        queues={},
        summaries=[
            ("0.3.0.20261026093000", VersionDrainageStatus.VERSION_DRAINAGE_STATUS_DRAINED),
            ("0.3.0.20261027093000", VersionDrainageStatus.VERSION_DRAINAGE_STATUS_DRAINED),
        ],
        delete_errors={
            "0.3.0.20261026093000": RPCError(
                "Version cannot be deleted since it has active pollers.",
                RPCStatusCode.FAILED_PRECONDITION,
                b"",
            )
        },
    )

    deleted, kept = await prune_drained_versions(
        cast(Client, client), _BuildSettings("0.3.0.20261028093000")
    )

    assert deleted == ["0.3.0.20261027093000"]
    assert kept == ["0.3.0.20261026093000"]


class _BuildSettings:
    def __init__(self, build_id: str) -> None:
        self.agent_build_id = build_id
        self.worker_deployment_name = "agent-platform"


class _RecordingWorkflowService:
    def __init__(self, outer: _RecordingClient) -> None:
        self._outer = outer
        self.set_calls: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.describes = 0

    async def describe_worker_deployment_version(self, request):
        build_id = request.deployment_version.build_id
        self.describes += 1
        threshold, queues = self._outer.queues_after_describes
        listed = queues if self.describes >= threshold else self._outer.queues
        if build_id not in listed:
            raise RPCError("version not found", RPCStatusCode.NOT_FOUND, b"")
        from temporalio.api.deployment.v1 import WorkerDeploymentVersionInfo
        from temporalio.api.workflowservice.v1 import DescribeWorkerDeploymentVersionResponse

        return DescribeWorkerDeploymentVersionResponse(
            worker_deployment_version_info=WorkerDeploymentVersionInfo(
                task_queue_infos=[
                    WorkerDeploymentVersionInfo.VersionTaskQueueInfo(name=name)
                    for name in sorted(listed[build_id])
                ]
            )
        )

    async def describe_worker_deployment(self, request):
        from temporalio.api.deployment.v1 import (
            RoutingConfig,
            VersionDrainageInfo,
            WorkerDeploymentInfo,
            WorkerDeploymentVersion,
        )
        from temporalio.api.workflowservice.v1 import DescribeWorkerDeploymentResponse

        return DescribeWorkerDeploymentResponse(
            conflict_token=b"token",
            worker_deployment_info=WorkerDeploymentInfo(
                name=request.deployment_name,
                routing_config=RoutingConfig(
                    current_deployment_version=WorkerDeploymentVersion(
                        deployment_name=request.deployment_name,
                        build_id=self._outer.current,
                    )
                )
                if self._outer.current
                else RoutingConfig(),
                version_summaries=[
                    WorkerDeploymentInfo.WorkerDeploymentVersionSummary(
                        deployment_version=WorkerDeploymentVersion(
                            deployment_name=request.deployment_name, build_id=build_id
                        ),
                        drainage_info=VersionDrainageInfo(status=status),
                    )
                    for build_id, status in self._outer.summaries
                ],
            ),
        )

    async def set_worker_deployment_current_version(self, request):
        self.set_calls.append((request.deployment_name, request.build_id))
        assert request.ignore_missing_task_queues is True
        if self._outer.set_errors:
            raise self._outer.set_errors.pop(0)
        self._outer.current = request.build_id

    async def delete_worker_deployment_version(self, request):
        build_id = request.deployment_version.build_id
        error = self._outer.delete_errors.get(build_id)
        if error is not None:
            raise error
        self.deleted.append(build_id)


class _RecordingClient:
    def __init__(
        self,
        queues: dict[str, set[str]] | None = None,
        current: str = "",
        set_errors: list[Exception] | None = None,
        summaries: list[tuple[str, VersionDrainageStatus.ValueType]] | None = None,
        queues_after_describes: tuple[int, dict[str, set[str]]] | None = None,
        delete_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.namespace = "default"
        self.queues = queues or {}
        self.current = current
        self.set_errors = set_errors or []
        self.summaries = summaries or []
        self.queues_after_describes = queues_after_describes or (2**30, {})
        self.delete_errors = delete_errors or {}
        self.workflow_service = _RecordingWorkflowService(self)


async def test_activity_worker_startup_clears_a_persisted_workspace_credential(
    tmp_path,
) -> None:
    checkout = tmp_path / "repo" / "ADSER-1" / "exec-1"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            "https://x-access-token:ghs-startup-secret@acme.ghe/acme-org/demo.git",
        ],
        check=True,
        capture_output=True,
    )

    await _scrub_workspace_credentials(str(tmp_path))

    config = (checkout / ".git" / "config").read_text(encoding="utf-8")
    assert "ghs-startup-secret" not in config
    assert "https://acme.ghe/acme-org/demo.git" in config


class _StoppableWorker:
    def __init__(self) -> None:
        self.stopped = asyncio.Event()

    async def run(self) -> None:
        await self.stopped.wait()

    async def shutdown(self) -> None:
        self.stopped.set()


async def test_sigterm_shuts_every_worker_down_so_run_returns() -> None:
    workers = [_StoppableWorker(), _StoppableWorker()]
    _shut_down_on_sigterm(cast("list[Worker]", workers))
    try:
        running = asyncio.gather(*(worker.run() for worker in workers))
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(running, timeout=5)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)

    assert all(worker.stopped.is_set() for worker in workers)


@pytest.mark.parametrize(
    ("role", "moves"),
    [
        (WORKER_ROLE_WORKFLOW, True),
        (WORKER_ROLE_ALL, True),
        (WORKER_ROLE_ACTIVITY, False),
        (WORKER_ROLE_REVIEW, False),
    ],
)
def test_only_a_worker_that_polls_workflow_queues_moves_the_current_version(
    monkeypatch: pytest.MonkeyPatch, role: str, moves: bool
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        worker_module, "set_current_version", lambda _c, _s, queues: calls.append(queues)
    )
    settings = get_settings().model_copy(update={"worker_versioning_enabled": True})

    worker_module._worker_runners(
        cast(Client, object()), settings, role, [], ["agent-platform-adp"]
    )

    assert calls == ([["agent-platform-adp"]] if moves else [])


class _Run:
    def __init__(
        self,
        pinned: str,
        override: str = "",
        *,
        busy: bool = False,
        child: bool = False,
        grows: bool = False,
    ) -> None:
        from temporalio.api.workflow.v1 import WorkflowExecutionVersioningInfo

        self._info = WorkflowExecutionVersioningInfo()
        self._info.deployment_version.build_id = pinned
        if override:
            self._info.versioning_override.pinned.version.build_id = override
        self._pending = ["activity"] if busy else []
        self._children = ["child"] if child else []
        self._grows = grows
        self._length = 10
        self.history_fetched = False

    async def describe(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            raw_description=SimpleNamespace(
                workflow_execution_info=SimpleNamespace(
                    versioning_info=self._info, history_length=self._length
                ),
                pending_activities=self._pending,
                pending_children=self._children,
            )
        )

    async def fetch_history(self):
        self.history_fetched = True
        if self._grows:
            self._length += 3
        return "history"


class _RunClient:
    def __init__(self, run: _Run) -> None:
        self._run = run

    def get_workflow_handle(self, workflow_id):
        return self._run


OLD, CURRENT, NEWER = "0.3.0.20261127211833", "0.3.0.20261128011248", "0.3.0.20261129000000"


@pytest.mark.parametrize(
    ("local", "pinned", "override", "failure", "state", "status", "fetched"),
    [
        (CURRENT, OLD, "", None, "", "moved", True),
        (CURRENT, OLD, "", "nondeterminism", "", "cannot_replay", True),
        (CURRENT, CURRENT, "", None, "", "current", False),
        (CURRENT, NEWER, "", None, "", "current", False),
        (OLD, OLD, "", None, "", "not_deployment_current", False),
        (CURRENT, CURRENT, OLD, None, "", "moved", True),
        (CURRENT, OLD, CURRENT, None, "", "current", False),
        (CURRENT, OLD, "", None, "busy", "busy", False),
        (CURRENT, OLD, "", None, "child", "busy", False),
        (CURRENT, OLD, "", None, "grows", "busy", True),
    ],
    ids=[
        "older build replays",
        "older build fails replay",
        "already on the current build",
        "pinned to a newer build",
        "process not on the current build",
        "override pins an older build",
        "override pins the current build",
        "an activity is in flight",
        "a child workflow is in flight",
        "history grows during the replay",
    ],
)
async def test_a_parked_run_moves_to_the_current_build_only_when_that_build_replays_it(
    monkeypatch: pytest.MonkeyPatch,
    local: str,
    pinned: str,
    override: str,
    failure: str | None,
    state: str,
    status: str,
    fetched: bool,
) -> None:
    from types import SimpleNamespace

    import temporalio.worker
    from services.orchestration import worker_versioning

    current = CURRENT
    moves: list[str] = []

    async def describe(client, name):
        return name

    async def move(client, settings, workflow_id):
        moves.append(workflow_id)

    class _Replayer:
        def __init__(self, **kwargs) -> None:
            pass

        async def replay_workflow(self, history, *, raise_on_replay_failure):
            return SimpleNamespace(replay_failure=failure)

    monkeypatch.setattr(worker_versioning, "_describe_deployment", describe)
    monkeypatch.setattr(worker_versioning, "_current_build_id", lambda described: current)
    monkeypatch.setattr(worker_versioning, "move_to_current_version", move)
    monkeypatch.setattr(temporalio.worker, "Replayer", _Replayer)
    settings = get_settings().model_copy(
        update={"worker_versioning_enabled": True, "agent_build_id": local}
    )
    run = _Run(
        pinned, override, busy=state == "busy", child=state == "child", grows=state == "grows"
    )

    result = await worker_versioning.repin_if_replayable(
        cast(Client, _RunClient(run)), settings, "wf-1"
    )

    assert result.status == status
    assert result.moved is (status == "moved")
    assert moves == (["wf-1"] if result.moved else [])
    assert run.history_fetched is fetched
    assert result.error == (failure or "")
    if status not in ("current", "not_deployment_current"):
        assert result.pinned_build == (override or pinned)


async def test_a_run_whose_history_grows_before_the_move_moves_back_when_it_does_not_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import temporalio.worker
    from services.orchestration import worker_versioning

    run = _Run(OLD)
    failures = iter([None, "nondeterminism"])
    pins: list[tuple[str, str]] = []

    async def describe(client, name):
        return name

    async def move(client, settings, workflow_id):
        pins.append((workflow_id, settings.agent_build_id))
        run._length += 2

    async def pin(client, settings, workflow_id, build_id):
        pins.append((workflow_id, build_id))

    class _Replayer:
        def __init__(self, **kwargs) -> None:
            pass

        async def replay_workflow(self, history, *, raise_on_replay_failure):
            return SimpleNamespace(replay_failure=next(failures))

    monkeypatch.setattr(worker_versioning, "_describe_deployment", describe)
    monkeypatch.setattr(worker_versioning, "_current_build_id", lambda described: CURRENT)
    monkeypatch.setattr(worker_versioning, "move_to_current_version", move)
    monkeypatch.setattr(worker_versioning, "_pin_to_build", pin)
    monkeypatch.setattr(temporalio.worker, "Replayer", _Replayer)
    settings = get_settings().model_copy(
        update={"worker_versioning_enabled": True, "agent_build_id": CURRENT}
    )

    result = await worker_versioning.repin_if_replayable(
        cast(Client, _RunClient(run)), settings, "wf-1"
    )

    assert result.status == "cannot_replay"
    assert result.error == "nondeterminism"
    assert pins == [("wf-1", CURRENT), ("wf-1", OLD)]


async def test_a_repin_with_versioning_off_reports_it_and_moves_nothing() -> None:
    from services.orchestration import worker_versioning

    settings = get_settings().model_copy(update={"worker_versioning_enabled": False})

    result = await worker_versioning.repin_if_replayable(
        cast(Client, _RunClient(_Run(OLD))), settings, "wf-1"
    )

    assert result.status == "versioning_off"
    assert not result.moved


async def test_the_release_replay_checks_only_parked_runs_on_older_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import temporalio.worker
    from services.orchestration import worker_versioning

    runs = {
        "parked-old": _Run(OLD),
        "busy-old": _Run(OLD, busy=True),
        "on-current": _Run(CURRENT),
        "override-current": _Run(OLD, CURRENT),
    }
    queries: list[str] = []

    class _Client:
        async def list_workflows(self, query):
            queries.append(query)
            for workflow_id in runs:
                yield SimpleNamespace(id=workflow_id)

        def get_workflow_handle(self, workflow_id):
            return runs[workflow_id]

    class _Replayer:
        def __init__(self, **kwargs) -> None:
            pass

        async def replay_workflow(self, history, *, raise_on_replay_failure):
            return SimpleNamespace(replay_failure="nondeterminism")

    monkeypatch.setattr(temporalio.worker, "Replayer", _Replayer)
    settings = get_settings().model_copy(
        update={"worker_versioning_enabled": True, "agent_build_id": CURRENT}
    )

    failures = await worker_versioning.unreplayable_parked_runs(cast(Client, _Client()), settings)

    assert failures == [worker_versioning.ReplayFailure("parked-old", OLD, "nondeterminism")]
    assert [name for name, run in runs.items() if run.history_fetched] == ["parked-old"]
    assert 'ExecutionStatus = "Running"' in queries[0]


async def test_a_run_busy_at_the_first_attempt_moves_at_a_later_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.orchestration import worker_versioning
    from services.orchestration.worker_versioning import RepinOutcome, RepinStatus

    answers = {
        "intake-pass": [RepinStatus.BUSY, RepinStatus.MOVED],
        "broken": [RepinStatus.CANNOT_REPLAY],
    }
    attempts: list[str] = []

    async def pinned(client, deployment, build):
        return list(answers)

    async def repin(client, settings, workflow_id):
        attempts.append(workflow_id)
        return RepinOutcome(answers[workflow_id].pop(0), OLD)

    monkeypatch.setattr(worker_versioning, "pinned_executions", pinned)
    monkeypatch.setattr(worker_versioning, "repin_if_replayable", repin)
    outcomes = await worker_versioning.move_pinned_runs(
        cast(Client, object()), get_settings(), OLD, retry_seconds=0
    )

    assert {name: outcome.status for name, outcome in outcomes.items()} == {
        "intake-pass": RepinStatus.MOVED,
        "broken": RepinStatus.CANNOT_REPLAY,
    }
    assert attempts == ["intake-pass", "broken", "intake-pass"]


async def test_a_local_reload_stops_only_for_runs_in_flight_or_that_do_not_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.orchestration import worker_versioning

    runs = {"parked": _Run(OLD), "broken": _Run(OLD), "running": _Run(OLD, busy=True)}

    class _Client:
        def get_workflow_handle(self, workflow_id):
            return runs[workflow_id]

    async def pinned(client, deployment, build):
        return list(runs)

    async def unreplayable(client, settings, build):
        return [worker_versioning.ReplayFailure("broken", OLD, "Nondeterminism\nmore")]

    monkeypatch.setattr(worker_versioning, "pinned_executions", pinned)
    monkeypatch.setattr(worker_versioning, "unreplayable_parked_runs", unreplayable)
    stranded = await worker_versioning.stranded_executions(
        cast(Client, _Client()), get_settings(), OLD, CURRENT
    )

    assert stranded == ["broken cannot replay: Nondeterminism", "running has a step in flight"]


class _NamespaceClient:
    def __init__(self, namespace: str) -> None:
        self.namespace = namespace


class _FailingWorker(_StoppableWorker):
    async def run(self) -> None:
        raise RuntimeError("namespace tenant-gamma is not registered")


def _serve_namespace_workers(monkeypatch: pytest.MonkeyPatch, built: dict[str, list]) -> None:
    monkeypatch.setattr(
        worker_module.temporal_client,
        "for_namespace",
        lambda _client, namespace: _NamespaceClient(namespace),
    )

    def _build(client, queue, role):
        assert role == WORKER_ROLE_WORKFLOW
        worker = _StoppableWorker()
        built.setdefault(client.namespace, []).append((queue, worker))
        return worker

    monkeypatch.setattr(worker_module, "build_worker", _build)


async def test_the_workflow_worker_runs_one_worker_per_registry_namespace_and_follows_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bucket = RegistryBucket(record("beta", State.DISABLED))
    serve_registry(monkeypatch, bucket)
    settings = platform_settings(
        temporal_task_queue="agent-platform",
        tenants="adp",
        tenant_config_refresh_seconds=0,
        worker_versioning_enabled=False,
    )
    built: dict[str, list] = {}
    _serve_namespace_workers(monkeypatch, built)
    pool = NamespaceWorkers(cast(Any, object()), settings, WorkflowNamespaces(settings))

    await pool.reconcile()
    assert {namespace: [queue for queue, _ in workers] for namespace, workers in built.items()} == {
        "platform": ["agent-platform"],
        "tenant-adp": ["agent-platform-adp"],
        "tenant-beta": ["agent-platform-beta"],
    }

    bucket.put(record("gamma"))
    await pool.reconcile()
    await pool.reconcile()
    assert [queue for queue, _ in built["tenant-gamma"]] == ["agent-platform-gamma"]
    gamma = built["tenant-gamma"][0][1]
    assert gamma in pool.workers

    bucket.put(record("gamma", State.REMOVED))
    await pool.reconcile()
    assert gamma.stopped.is_set()
    assert gamma not in pool.workers
    assert len(pool.workers) == 3

    _shut_down_on_sigterm(pool.workers)
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(pool.serve(interval=0.01), timeout=5)
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
    assert all(cast(_StoppableWorker, worker).stopped.is_set() for worker in pool.workers)


async def test_a_namespace_worker_that_fails_starts_again_without_stopping_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    serve_registry(monkeypatch, RegistryBucket(record("gamma")))
    settings = platform_settings(
        temporal_task_queue="agent-platform",
        tenants="",
        tenant_config_refresh_seconds=0,
        worker_versioning_enabled=False,
    )
    built: dict[str, list] = {}
    _serve_namespace_workers(monkeypatch, built)
    original = worker_module.build_worker

    def _build(client, queue, role):
        worker = original(client, queue, role)
        if client.namespace == "tenant-gamma" and len(built["tenant-gamma"]) == 1:
            failing = _FailingWorker()
            built["tenant-gamma"][0] = (queue, failing)
            return failing
        return worker

    monkeypatch.setattr(worker_module, "build_worker", _build)
    pool = NamespaceWorkers(cast(Any, object()), settings, WorkflowNamespaces(settings))

    await pool.reconcile()
    await asyncio.sleep(0.05)
    await pool.reconcile()

    assert len(built["tenant-gamma"]) == 2
    platform = built["platform"][0][1]
    assert not platform.stopped.is_set()
    assert platform in pool.workers and built["tenant-gamma"][1][1] in pool.workers
    for worker in list(pool.workers):
        await worker.shutdown()


async def test_a_fatal_poll_error_ends_the_heartbeat_while_shutdown_waits(monkeypatch) -> None:
    class _Running:
        is_running = True

    callbacks: list[Any] = []

    def construct(*args: Any, **kwargs: Any) -> _Running:
        callbacks.append(kwargs["on_fatal_error"])
        return _Running()

    monkeypatch.setattr(worker_module, "Worker", construct)
    failing = build_worker(cast(Client, None), "agent-platform-adp", WORKER_ROLE_ACTIVITY)
    polling = build_worker(cast(Client, None), "agent-platform-adp-review", WORKER_ROLE_REVIEW)

    await callbacks[0](RuntimeError("Request unauthorized."))

    assert failing.is_running
    assert not worker_module.worker_alive(failing)
    assert worker_module.worker_alive(polling)
