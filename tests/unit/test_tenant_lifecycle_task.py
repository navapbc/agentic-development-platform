"""The in-VPC tenant lifecycle task: audit, schedules, run signals, termination, and purge."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sqlalchemy as sa
from scripts import tenant_lifecycle_task as lifecycle
from services.coordination.claims import InMemoryWorkClaimStore, WorkUnit
from services.orchestration.suspension import SuspendReason
from services.orchestration.suspension_store import InMemorySuspensionStore, SuspensionRecord
from services.orchestration.tenant_jobs import TenantDisable
from sqlalchemy.dialects import postgresql
from temporalio.service import RPCError, RPCStatusCode
from tests.support import hermetic_settings

TENANT = "beta"
ACTOR = "arn:aws:sts::111111111111:assumed-role/platform-admin/jdoe"
RUN_TYPE = "DraftPullRequestWorkflow"
_MIGRATIONS = Path(__file__).parents[2] / "database/migrations/versions"


@dataclass(frozen=True)
class _Execution:
    id: str
    task_queue: str
    workflow_type: str = RUN_TYPE
    run_id: str = "run-1"


class _RunHandle:
    def __init__(self, temporal: _Temporal, execution: _Execution) -> None:
        self._temporal = temporal
        self._execution = execution

    async def signal(self, name: str, arg: str) -> None:
        self._temporal.signals.append((self._execution.id, name, arg))
        if arg == "removing":
            self._temporal.removing(self._execution.id).set()

    async def result(self) -> dict[str, str]:
        if self._execution.id not in self._temporal.closes_on_removal:
            await asyncio.Event().wait()
        await self._temporal.removing(self._execution.id).wait()
        return {"status": "tenant_removed", "terminal_reason": "tenant_removed"}


class _ScheduleHandle:
    def __init__(self, temporal: _Temporal, schedule_id: str) -> None:
        self._temporal = temporal
        self._id = schedule_id

    def _require(self) -> None:
        if self._id not in self._temporal.schedules:
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")

    async def pause(self, note: str | None = None) -> None:
        self._require()
        self._temporal.schedules[self._id] = (True, note or "")

    async def unpause(self, note: str | None = None) -> None:
        self._require()
        self._temporal.schedules[self._id] = (False, note or "")

    async def describe(self) -> Any:
        self._require()
        paused, note = self._temporal.schedules[self._id]
        return SimpleNamespace(
            schedule=SimpleNamespace(state=SimpleNamespace(paused=paused, note=note))
        )


class _Temporal:
    """Open executions and schedules, filtered on the queues and workflow type a query names."""

    def __init__(
        self,
        executions: Sequence[_Execution] = (),
        *,
        closes_on_removal: tuple[str, ...] = (),
        schedules: dict[str, tuple[bool, str]] | None = None,
    ) -> None:
        self.executions = list(executions)
        self.closes_on_removal = set(closes_on_removal)
        self.schedules = dict(schedules or {})
        self.signals: list[tuple[str, str, str]] = []
        self._removing: dict[str, asyncio.Event] = {}

    def removing(self, workflow_id: str) -> asyncio.Event:
        return self._removing.setdefault(workflow_id, asyncio.Event())

    def list_workflows(self, query: str):
        assert 'ExecutionStatus = "Running"' in query
        queues = set(re.findall(r'TaskQueue = "([^"]+)"', query))
        types = set(re.findall(r'WorkflowType = "([^"]+)"', query))

        async def _matching():
            for execution in self.executions:
                if execution.task_queue in queues and (
                    not types or execution.workflow_type in types
                ):
                    yield execution

        return _matching()

    def get_workflow_handle(self, workflow_id: str, *, run_id: str | None = None) -> _RunHandle:
        [execution] = [e for e in self.executions if e.id == workflow_id]
        return _RunHandle(self, execution)

    def get_schedule_handle(self, schedule_id: str) -> _ScheduleHandle:
        return _ScheduleHandle(self, schedule_id)


class _Pauses:
    def __init__(self) -> None:
        self.disables: dict[str, TenantDisable] = {}

    async def disabled(self, tenant: str) -> TenantDisable | None:
        return self.disables.get(tenant)

    async def mark_disabled(self, tenant: str, actor: str, at: datetime) -> None:
        self.disables.setdefault(tenant, TenantDisable(tenant, actor, at))

    async def clear_disabled(self, tenant: str) -> bool:
        return self.disables.pop(tenant, None) is not None


class _Store:
    def __init__(self) -> None:
        self.runs: dict[tuple[str, str], lifecycle.RunExecution] = {}
        self.claims: dict[tuple[str, str], list[lifecycle.HeldClaim]] = {}
        self.removed: list[str] = []

    async def run_execution(self, tenant: str, workflow_id: str) -> lifecycle.RunExecution | None:
        return self.runs.get((tenant, workflow_id))

    async def held_claims(self, tenant: str, execution_id: str) -> list[lifecycle.HeldClaim]:
        return self.claims.get((tenant, execution_id), [])

    async def mark_removed(self, execution_id: str) -> None:
        self.removed.append(execution_id)


class _LiteLLM:
    """The tenant broker's management routes the lifecycle operations call."""

    def __init__(self, teams: tuple[str, ...] = ()) -> None:
        self.teams = set(teams)
        self.deleted_keys: list[str] = []
        self.deleted_teams: list[str] = []

    async def delete_keys(
        self, tenant: str, execution_ids: list[str], *, service_key: bool = False
    ) -> int:
        self.deleted_keys += [f"{tenant}:{execution_id}" for execution_id in execution_ids]
        return len(execution_ids)

    async def delete_team(self, tenant: str) -> bool:
        if tenant not in self.teams:
            return False
        self.teams.discard(tenant)
        self.deleted_teams.append(tenant)
        return True

    def client(self) -> _LiteLLM:
        return self


def _services(
    temporal: _Temporal,
    *,
    pauses: _Pauses | None = None,
    store: Any = None,
    claims: InMemoryWorkClaimStore | None = None,
    suspensions: InMemorySuspensionStore | None = None,
    litellm: _LiteLLM | None = None,
    audits: list | None = None,
) -> lifecycle.LifecycleServices:
    async def audit(event) -> str:
        if audits is not None:
            audits.append(event)
        return event.event_id

    return lifecycle.LifecycleServices(
        temporal=temporal,
        store=cast(lifecycle.LifecycleStore, store or _Store()),
        pauses=pauses or _Pauses(),
        claims=claims or InMemoryWorkClaimStore(),
        suspensions=suspensions or InMemorySuspensionStore(),
        audit=audit,
        litellm=(litellm or _LiteLLM()).client(),
    )


def _settings():
    return hermetic_settings()


def _queue(tenant: str) -> str:
    return f"{_settings().temporal_task_queue}-{tenant}"


async def _run(argv: list[str], services: lifecycle.LifecycleServices, **kwargs: Any) -> int:
    return await lifecycle.run(argv, services=services, settings=_settings(), **kwargs)


async def test_audit_writes_one_event_naming_actor_tenant_transition_phase_and_version():
    audits: list = []
    services = _services(_Temporal(), audits=audits)

    code = await _run(
        [
            "audit",
            "--tenant",
            TENANT,
            "--actor",
            ACTOR,
            "--transition",
            "disable",
            "--phase",
            "start",
            "--record-version",
            "v7",
        ],
        services,
    )

    assert code == 0
    [event] = audits
    assert event.event_type == "TENANT_LIFECYCLE"
    assert event.execution_id == f"tenant:{TENANT}"
    assert event.tenant == TENANT
    assert (event.actor_id, event.decision, event.stage) == (ACTOR, "disable", "start")
    assert event.correlation_ids == {
        "tenant": TENANT,
        "transition": "disable",
        "phase": "start",
        "record_version": "v7",
    }


async def test_pause_schedules_pauses_intake_and_reap_and_writes_the_disable_marker():
    settings = _settings()
    intake = f"rebar-intake-{TENANT}"
    reap = f"{settings.reap_schedule_id}-{TENANT}"
    other = "rebar-intake-adp"
    temporal = _Temporal(schedules={intake: (False, ""), reap: (False, ""), other: (False, "")})
    pauses = _Pauses()

    code = await _run(
        ["pause-schedules", "--tenant", TENANT, "--actor", ACTOR],
        _services(temporal, pauses=pauses),
    )

    assert code == 0
    assert temporal.schedules[intake][0] and temporal.schedules[reap][0]
    assert temporal.schedules[other] == (False, "")
    disable = await pauses.disabled(TENANT)
    assert disable is not None and disable.disabled_by == ACTOR


async def test_resume_schedules_clears_the_marker_and_unpauses_only_the_disable_pause():
    settings = _settings()
    intake = f"rebar-intake-{TENANT}"
    reap = f"{settings.reap_schedule_id}-{TENANT}"
    temporal = _Temporal(schedules={intake: (False, ""), reap: (True, "paused because no token")})
    pauses = _Pauses()
    services = _services(temporal, pauses=pauses)
    await _run(["pause-schedules", "--tenant", TENANT, "--actor", ACTOR], services)

    code = await _run(["resume-schedules", "--tenant", TENANT, "--actor", ACTOR], services)

    assert code == 0
    assert not temporal.schedules[intake][0]
    assert temporal.schedules[reap] == (True, "paused because no token")
    assert await pauses.disabled(TENANT) is None


async def test_list_executions_prints_only_the_tenant_queues(capsys):
    settings = _settings()
    temporal = _Temporal(
        [
            _Execution("draft-pr-1", _queue(TENANT)),
            _Execution("review-1", f"{settings.review_task_queue}-{TENANT}", "ReviewWorkflow"),
            _Execution("draft-pr-adp", _queue("adp")),
            _Execution("intake-base", settings.temporal_task_queue, "IntakeWorkflow"),
        ]
    )

    code = await _run(["list-executions", "--tenant", TENANT], _services(temporal))

    printed = capsys.readouterr().out
    assert code == 0
    assert "draft-pr-1" in printed and "review-1" in printed
    assert "draft-pr-adp" not in printed and "intake-base" not in printed


async def test_signal_disabled_records_the_park_of_each_run_and_keeps_another_park():
    temporal = _Temporal(
        [
            _Execution("draft-pr-1", _queue(TENANT)),
            _Execution("draft-pr-2", _queue(TENANT)),
            _Execution("intake-1", _queue(TENANT), "IntakeWorkflow"),
            _Execution("draft-pr-adp", _queue("adp")),
        ]
    )
    suspensions = InMemorySuspensionStore()
    await suspensions.record(
        SuspensionRecord("draft-pr-2", SuspendReason.AWAITING_REVIEW.value, "human_approval")
    )
    services = _services(temporal, suspensions=suspensions)

    code = await _run(["signal", "--tenant", TENANT, "--state", "disabled"], services)

    rows = {row.workflow_id: row for row in await suspensions.list_open()}
    assert code == 0
    assert temporal.signals == [
        ("draft-pr-1", "tenant_lifecycle", "disabled"),
        ("draft-pr-2", "tenant_lifecycle", "disabled"),
    ]
    assert (rows["draft-pr-1"].reason, rows["draft-pr-1"].resume_on, rows["draft-pr-1"].tenant) == (
        "tenant_disabled",
        "tenant_enabled",
        TENANT,
    )
    assert rows["draft-pr-2"].reason == "awaiting_review"


async def test_signal_active_clears_only_the_tenant_disabled_parks():
    temporal = _Temporal(
        [_Execution("draft-pr-1", _queue(TENANT)), _Execution("draft-pr-2", _queue(TENANT))]
    )
    suspensions = InMemorySuspensionStore()
    await suspensions.record(
        SuspensionRecord("draft-pr-2", SuspendReason.AWAITING_REVIEW.value, "human_approval")
    )
    services = _services(temporal, suspensions=suspensions)
    await _run(["signal", "--tenant", TENANT, "--state", "disabled"], services)

    code = await _run(["signal", "--tenant", TENANT, "--state", "active"], services)

    assert code == 0
    assert [row.workflow_id for row in await suspensions.list_open()] == ["draft-pr-2"]


def test_signal_refuses_the_removing_state():
    with pytest.raises(SystemExit):
        lifecycle.parse_args(["signal", "--tenant", TENANT, "--state", "removing"])


async def _claimed(claims: InMemoryWorkClaimStore, execution_id: str, owner: str) -> str:
    outcome = await claims.try_claim(
        WorkUnit(
            task_id=f"task-{execution_id}",
            work_unit="unit",
            execution_id=execution_id,
            agent_id="agent",
            workflow_id=owner,
            tenant=TENANT,
        )
    )
    return outcome.claim_id


async def _reclaimable(claims: InMemoryWorkClaimStore, execution_id: str) -> bool:
    outcome = await claims.try_claim(
        WorkUnit(
            task_id=f"task-{execution_id}",
            work_unit="unit",
            execution_id="other",
            agent_id="agent",
            workflow_id="another-run",
            tenant=TENANT,
        )
    )
    return outcome.won


async def test_terminate_settles_each_closed_run_and_audits_it():
    temporal = _Temporal(
        [_Execution("draft-pr-1", _queue(TENANT)), _Execution("draft-pr-2", _queue(TENANT))],
        closes_on_removal=("draft-pr-1", "draft-pr-2"),
    )
    store, claims, suspensions, litellm, audits = (
        _Store(),
        InMemoryWorkClaimStore(),
        InMemorySuspensionStore(),
        _LiteLLM(),
        [],
    )
    for number in ("1", "2"):
        execution = f"exec-{number}"
        workflow = f"draft-pr-{number}"
        store.runs[(TENANT, workflow)] = lifecycle.RunExecution(execution, f"task-{execution}")
        claim = await _claimed(claims, execution, f"{workflow}-impl")
        store.claims[(TENANT, execution)] = [lifecycle.HeldClaim(claim, f"{workflow}-impl")]
        await suspensions.record(
            SuspensionRecord(workflow, SuspendReason.TENANT_DISABLED.value, "tenant_enabled")
        )
    services = _services(
        temporal,
        store=store,
        claims=claims,
        suspensions=suspensions,
        litellm=litellm,
        audits=audits,
    )

    code = await _run(
        ["terminate", "--tenant", TENANT, "--actor", ACTOR, "--wait-seconds", "5"], services
    )

    assert code == 0
    assert [signal[2] for signal in temporal.signals] == ["removing", "removing"]
    assert await _reclaimable(claims, "exec-1") and await _reclaimable(claims, "exec-2")
    assert sorted(store.removed) == ["exec-1", "exec-2"]
    assert sorted(litellm.deleted_keys) == [f"{TENANT}:exec-1", f"{TENANT}:exec-2"]
    assert await suspensions.list_open() == []
    assert sorted((event.execution_id, event.event_type, event.new_state) for event in audits) == [
        ("exec-1", "TENANT_REMOVED", "TENANT_REMOVED"),
        ("exec-2", "TENANT_REMOVED", "TENANT_REMOVED"),
    ]
    assert {event.actor_id for event in audits} == {ACTOR}


async def test_terminate_reports_a_run_that_did_not_close_and_exits_non_zero(capsys):
    temporal = _Temporal(
        [_Execution("draft-pr-1", _queue(TENANT)), _Execution("draft-pr-old", _queue(TENANT))],
        closes_on_removal=("draft-pr-1",),
    )
    store = _Store()
    store.runs[(TENANT, "draft-pr-1")] = lifecycle.RunExecution("exec-1", "task-exec-1")
    store.runs[(TENANT, "draft-pr-old")] = lifecycle.RunExecution("exec-old", "task-exec-old")
    audits: list = []
    services = _services(temporal, store=store, audits=audits)

    code = await _run(
        ["terminate", "--tenant", TENANT, "--actor", ACTOR, "--wait-seconds", "0.05"], services
    )

    printed = capsys.readouterr().out
    assert code == 1
    assert "draft-pr-old" in printed
    assert store.removed == ["exec-1"]
    assert [event.execution_id for event in audits] == ["exec-1"]


class _Result:
    rowcount = 1


class _Connection:
    def __init__(self, statements: list) -> None:
        self._statements = statements

    async def execute(self, statement):
        self._statements.append(statement)
        return _Result()


class _Begin:
    def __init__(self, statements: list) -> None:
        self._statements = statements

    async def __aenter__(self) -> _Connection:
        return _Connection(self._statements)

    async def __aexit__(self, *exc) -> None:
        return None


class _Engine:
    def __init__(self) -> None:
        self.statements: list = []

    def begin(self) -> _Begin:
        return _Begin(self.statements)


def _sql(statement) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


async def test_purge_data_removes_rows_team_and_directories_and_keeps_audit_events(tmp_path):
    tenants_root, index_root = tmp_path / "tenants", tmp_path / "index"
    for path in (
        tenants_root / TENANT / "repositories" / "app",
        tenants_root / "adp" / "repositories",
        index_root / "scip" / "index" / TENANT,
        index_root / "zoekt" / "index" / TENANT,
        index_root / "zoekt" / "index" / "adp",
    ):
        path.mkdir(parents=True)
    engine = _Engine()
    litellm = _LiteLLM(teams=(TENANT, "adp"))
    services = _services(
        _Temporal(), litellm=litellm, store=lifecycle.PostgresLifecycleStore(engine)
    )

    code = await _run(
        ["purge-data", "--tenant", TENANT, "--actor", ACTOR],
        services,
        environ={
            lifecycle.TENANTS_ROOT_ENV: str(tenants_root),
            lifecycle.INDEX_ROOT_ENV: str(index_root),
        },
    )

    deleted = {statement.table.name: _sql(statement) for statement in engine.statements}
    assert code == 0
    assert "audit_events" not in deleted
    assert "evidence_artifacts" not in deleted
    assert {
        "executions",
        "task_snapshots",
        "work_claims",
        "usage_metrics",
        "suspended_flows",
        "side_effects",
        "run_file_impact",
        "admin_posts",
    } <= set(deleted)
    assert all(
        sql.endswith(f"WHERE agent_platform.{table}.tenant = '{TENANT}'")
        for table, sql in deleted.items()
    )
    assert [statement.table.name for statement in engine.statements][-1] == "executions"
    assert litellm.teams == {"adp"}
    assert not (tenants_root / TENANT).exists() and (tenants_root / "adp").exists()
    assert not (index_root / "scip" / "index" / TENANT).exists()
    assert not (index_root / "zoekt" / "index" / TENANT).exists()
    assert (index_root / "zoekt" / "index" / "adp").exists()


async def test_purge_data_refuses_without_the_mounted_paths(capsys):
    engine = _Engine()
    services = _services(_Temporal(), store=lifecycle.PostgresLifecycleStore(engine))

    code = await _run(["purge-data", "--tenant", TENANT, "--actor", ACTOR], services, environ={})

    assert code == 1
    assert engine.statements == []
    assert lifecycle.TENANTS_ROOT_ENV in capsys.readouterr().out


def _migration(name: str):
    spec = importlib.util.spec_from_file_location(name, _MIGRATIONS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _CreateOp:
    def __init__(self) -> None:
        self.metadata = sa.MetaData()
        self.dropped: list[str] = []

    def create_table(self, name: str, *columns: Any, schema: str) -> None:
        sa.Table(name, self.metadata, *columns, schema=schema)

    def drop_table(self, name: str, **kwargs: Any) -> None:
        self.dropped.append(name)


def test_the_tenant_disable_migration_creates_the_table_the_schema_declares(monkeypatch):
    from database.models.schema import tenant_disables

    module = _migration("0028_tenant_disable")
    op = _CreateOp()
    monkeypatch.setattr(module, "op", op)

    module.upgrade()
    module.downgrade()

    created = op.metadata.tables["agent_platform.tenant_disables"]
    assert module.down_revision == "0027_tenant_bundle_activation"
    assert [(c.name, c.nullable, c.primary_key) for c in created.columns] == [
        (c.name, c.nullable, c.primary_key) for c in tenant_disables.columns
    ]
    assert op.dropped == ["tenant_disables"]


def test_the_removed_state_migration_adds_the_state_the_schema_declares(monkeypatch):
    from database.models.schema import executions

    module = _migration("0029_tenant_removed_state")
    executed: list[str] = []
    monkeypatch.setattr(module, "op", SimpleNamespace(execute=executed.append))

    module.upgrade()

    assert module.down_revision == "0028_tenant_disable"
    assert "'TENANT_REMOVED'" in executed[0]
    assert "TENANT_REMOVED" in cast(sa.Enum, executions.c.state.type).enums


async def test_the_task_acts_on_the_runs_and_schedules_in_the_tenants_namespace(monkeypatch):
    from services import temporal_client
    from services.tenant_admin import broker

    namespaces: list[str | None] = []

    async def _connect(target_host: str, settings: Any, *, namespace: str | None = None):
        namespaces.append(namespace)
        return object()

    async def _run(argv: Any, *, services: Any, settings: Any) -> int:
        return 0

    monkeypatch.setattr(temporal_client, "connect", _connect)
    monkeypatch.setattr(lifecycle, "get_settings", lambda: hermetic_settings())
    monkeypatch.setattr(lifecycle, "shared_platform_engine", lambda: object())
    monkeypatch.setattr(broker, "management_broker", lambda settings, key: None)
    monkeypatch.setattr(lifecycle, "run", _run)

    await lifecycle._main(["list-executions", "--tenant", TENANT])  # noqa: SLF001

    assert namespaces == ["tenant-beta"]
