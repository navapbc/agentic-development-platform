"""Unit tests for the execution row upsert and the active-execution query contract."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from services.orchestration.intake_runtime import PostgresExecutionSeeder
from services.orchestration.temporal_activities.persistence import (
    ExecutionState,
    execution_state_upsert,
)
from sqlalchemy.dialects import postgresql


def _compiled_upsert() -> str:
    payload = ExecutionState(
        execution_id="intake-abc",
        task_id="T-1",
        state="PR_CREATED",
        workflow_id="wf-1",
    )
    return str(execution_state_upsert(payload).compile(dialect=postgresql.dialect())).lower()


def test_upsert_refreshes_updated_at():
    sql = _compiled_upsert()
    do_update = sql.split("do update set", 1)[1]
    assert "updated_at" in do_update
    assert "now()" in do_update


def test_upsert_still_updates_state_and_workflow():
    do_update = _compiled_upsert().split("do update set", 1)[1]
    assert "state" in do_update
    assert "workflow_id" in do_update
    assert "resolved_models" in do_update


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeConnection:
    def __init__(self, rows):
        self._rows = rows
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, statement):
        self.statements.append(statement)
        return _FakeResult(self._rows)


class _FakeEngine:
    def __init__(self, connection):
        self._connection = connection

    def connect(self):
        return self._connection

    def begin(self):
        return self._connection


class _FakeScalarResult(_FakeResult):
    def __init__(self, value):
        super().__init__([])
        self._value = value

    def scalar_one(self):
        return self._value


class _FakeCountConnection(_FakeConnection):
    async def execute(self, statement):
        self.statements.append(statement)
        return _FakeScalarResult(0)


def _seeder_with_rows(rows):
    seeder = PostgresExecutionSeeder()
    connection = _FakeConnection(rows)
    seeder._get_engine = lambda: _FakeEngine(connection)  # type: ignore[method-assign]
    return seeder, connection


@pytest.mark.asyncio
async def test_active_query_selects_state():
    row = SimpleNamespace(
        execution_id="intake-abc",
        task_id="T-1",
        workflow_id="wf-1",
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        state="PR_CREATED",
        repository="agentic-demo-service",
    )
    seeder, connection = _seeder_with_rows([row])

    active = await seeder.list_active_executions()

    assert "state" in str(connection.statements[0]).lower()
    assert [execution.state for execution in active] == ["PR_CREATED"]
    assert [execution.repository for execution in active] == ["agentic-demo-service"]


@pytest.mark.asyncio
async def test_active_query_tolerates_null_state():
    row = SimpleNamespace(
        execution_id="intake-abc",
        task_id="T-1",
        workflow_id=None,
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        state=None,
        repository=None,
    )
    seeder, _ = _seeder_with_rows([row])

    active = await seeder.list_active_executions()

    assert active[0].state == ""
    assert active[0].workflow_id == ""


@pytest.mark.asyncio
async def test_active_count_excludes_ended_and_parked_executions():
    seeder = PostgresExecutionSeeder()
    connection = _FakeCountConnection([])
    seeder._get_engine = lambda: _FakeEngine(connection)  # type: ignore[method-assign]

    active_count = await seeder.count_active_runs()

    sql = str(
        connection.statements[0].compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert active_count == 0
    assert (
        "state NOT IN ('COMPLETED', 'FAILED', 'CANCELLED', 'TENANT_REMOVED', 'AWAITING_HUMAN')"
        in sql
    )


class _FirstConnection(_FakeConnection):
    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(first=lambda: None)


def _sql(statement) -> str:
    return str(
        statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )


@pytest.mark.asyncio
async def test_an_execution_no_workflow_was_started_for_is_not_an_active_run():
    seeder = PostgresExecutionSeeder()
    connection = _FirstConnection([])
    seeder._get_engine = lambda: _FakeEngine(connection)  # type: ignore[method-assign]

    active = await seeder.active_workflow(issue_key="T-1", repo="repo-a")

    assert active is None
    assert "workflow_id IS NOT NULL" in _sql(connection.statements[0])


@pytest.mark.asyncio
async def test_abandon_fails_only_an_execution_no_workflow_was_started_for():
    seeder = PostgresExecutionSeeder()
    connection = _FirstConnection([])
    seeder._get_engine = lambda: _FakeEngine(connection)  # type: ignore[method-assign]

    await seeder.abandon(execution_id="intake-abc", reason="intake start failed")

    sql = _sql(connection.statements[0])
    assert "SET state='FAILED'" in sql
    assert "execution_id = 'intake-abc'" in sql
    assert "workflow_id IS NULL" in sql


class _CapturingEngine:
    def __init__(self) -> None:
        self.statements: list = []

    def begin(self):
        engine = self

        class _Connection:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def execute(self, statement):
                engine.statements.append(statement)

        return _Connection()


def _params(statement) -> dict:
    return statement.compile(dialect=postgresql.dialect()).params


def test_upsert_names_the_tenant_the_process_serves(monkeypatch):
    monkeypatch.setenv("TENANT", "adp")
    payload = ExecutionState(execution_id="e-1", task_id="T-1", state="PLANNING")
    assert _params(execution_state_upsert(payload))["tenant"] == "adp"


async def test_an_audit_event_names_its_own_tenant_or_the_one_the_process_serves(monkeypatch):
    from services.orchestration.temporal_activities import persistence

    engine = _CapturingEngine()
    monkeypatch.setenv("TENANT", "adp")
    monkeypatch.setattr(persistence, "_get_engine", lambda: engine)

    async def _no_object(body):
        return None

    monkeypatch.setattr("services.review.evidence.persist_audit_object", _no_object)
    event = persistence.AuditEvent(event_id="a", task_id="T-1", execution_id="e-1", event_type="x")

    await persistence.record_audit_event(event)
    await persistence.record_audit_event(
        persistence.AuditEvent(**{**vars(event), "tenant": "beta"})
    )

    assert [_params(statement)["tenant"] for statement in engine.statements] == ["adp", "beta"]


async def test_usage_metrics_name_the_tenant_the_process_serves(monkeypatch):
    from services.orchestration.temporal_activities import persistence

    engine = _CapturingEngine()
    monkeypatch.setenv("TENANT", "adp")
    monkeypatch.setattr(persistence, "_get_engine", lambda: engine)

    await persistence.record_usage_metrics(
        persistence.UsageMetrics(execution_id="e-1", task_id="T-1", stage="implementation")
    )

    [statement] = engine.statements
    assert _params(statement)["tenant"] == "adp"
