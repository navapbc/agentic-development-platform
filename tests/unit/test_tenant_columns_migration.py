"""Data checks of the tenant columns migration, run against SQLite through a stand-in for op.

The stand-in executes the migration's SQL, adds columns, creates tables, and refuses to require
a column that still holds a NULL, as Postgres does. It records every other schema change without
applying it.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

_MIGRATION = Path(__file__).parents[2] / "database/migrations/versions/0030_tenant_columns.py"

_EXECUTION_CHILDREN = (
    "task_snapshots",
    "audit_events",
    "usage_metrics",
    "side_effects",
    "run_file_impact",
)


class _SqliteOp:
    def __init__(self, connection: sa.Connection) -> None:
        self._connection = connection
        self.ddl: list[str] = []

    def f(self, name: str) -> str:
        return name

    def get_bind(self) -> sa.Connection:
        return self._connection

    def execute(self, statement: str | sa.Executable) -> None:
        if isinstance(statement, str):
            self._connection.exec_driver_sql(statement)
        else:
            self._connection.execute(statement)

    def add_column(self, table: str, column: sa.Column, schema: str) -> None:
        self.ddl.append("add_column")
        self._connection.exec_driver_sql(f"ALTER TABLE {schema}.{table} ADD COLUMN {column.name}")
        if not column.nullable and column.server_default is None:
            self._refuse_nulls(schema, table, column.name)

    def alter_column(self, table: str, column: str, *, nullable: bool, schema: str, **_) -> None:
        self.ddl.append("alter_column")
        if not nullable:
            self._refuse_nulls(schema, table, column)

    def _refuse_nulls(self, schema: str, table: str, column: str) -> None:
        nulls = self._connection.exec_driver_sql(
            f"SELECT count(*) FROM {schema}.{table} WHERE {column} IS NULL"
        ).scalar()
        if nulls:
            raise IntegrityError(f"{table}.{column} holds NULL", None, Exception())

    def create_table(self, name: str, *columns: sa.Column, schema: str) -> None:
        self.ddl.append("create_table")
        sa.Table(name, sa.MetaData(), *columns, schema=schema).create(self._connection)

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: self.ddl.append(name)


@pytest.fixture
def connection() -> Iterator[sa.Connection]:
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        connection.exec_driver_sql("ATTACH DATABASE ':memory:' AS agent_platform")
        for statement in (
            "CREATE TABLE agent_platform.executions (execution_id, workflow_id, tenant)",
            "CREATE TABLE agent_platform.task_snapshots (snapshot_id, execution_id)",
            "CREATE TABLE agent_platform.audit_events (event_id, execution_id)",
            "CREATE TABLE agent_platform.usage_metrics (stage, execution_id)",
            "CREATE TABLE agent_platform.side_effects (side_effect_key, execution_id)",
            "CREATE TABLE agent_platform.run_file_impact (task_id, execution_id)",
            "CREATE TABLE agent_platform.suspended_flows (workflow_id)",
            "CREATE TABLE agent_platform.limit_grants (request_id)",
            "CREATE TABLE agent_platform.model_path_health (tenant)",
        ):
            connection.exec_driver_sql(statement)
        yield connection
    engine.dispose()


@pytest.fixture
def op(connection: sa.Connection) -> _SqliteOp:
    return _SqliteOp(connection)


@pytest.fixture
def migration(op: _SqliteOp, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("tenant_columns_migration", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "op", op)
    return module


def _insert(connection: sa.Connection, table: str, *values: str | None) -> None:
    placeholders = ", ".join("?" for _ in values)
    connection.exec_driver_sql(
        f"INSERT INTO agent_platform.{table} VALUES ({placeholders})", values
    )


def _seed_execution_rows(connection: sa.Connection, execution_id: str) -> None:
    for table in _EXECUTION_CHILDREN:
        _insert(connection, table, f"{table}-{execution_id}", execution_id)


def _tenants(connection: sa.Connection, table: str) -> set[str]:
    return {
        tenant
        for (tenant,) in connection.exec_driver_sql(f"SELECT tenant FROM agent_platform.{table}")
    }


def test_rows_of_an_execution_without_a_tenant_take_the_empty_tenant(connection, migration):
    _insert(connection, "executions", "e-old", "wf-old", None)
    _seed_execution_rows(connection, "e-old")

    migration.upgrade()

    assert _tenants(connection, "executions") == {""}
    for table in _EXECUTION_CHILDREN:
        assert _tenants(connection, table) == {""}, table


def test_rows_of_a_tenant_execution_take_its_tenant(connection, migration):
    _insert(connection, "executions", "e-adp", "wf-adp", "adp")
    _seed_execution_rows(connection, "e-adp")

    migration.upgrade()

    for table in _EXECUTION_CHILDREN:
        assert _tenants(connection, table) == {"adp"}, table


def test_rows_without_a_matching_execution_take_the_empty_tenant(connection, migration):
    _insert(connection, "executions", "e-adp", "wf-adp", "adp")
    _seed_execution_rows(connection, "e-gone")
    _insert(connection, "suspended_flows", "wf-gone")

    migration.upgrade()

    for table in (*_EXECUTION_CHILDREN, "suspended_flows"):
        assert _tenants(connection, table) == {""}, table


def test_a_suspended_flow_takes_the_tenant_of_its_workflow_with_several_executions(
    connection, migration
):
    _insert(connection, "executions", "e-first", "wf-adp", "adp")
    _insert(connection, "executions", "e-retry", "wf-adp", "adp")
    _insert(connection, "suspended_flows", "wf-adp")

    migration.upgrade()

    assert list(
        connection.exec_driver_sql("SELECT workflow_id, tenant FROM agent_platform.suspended_flows")
    ) == [("wf-adp", "adp")]


@pytest.mark.parametrize(
    ("statement", "evidence"),
    [
        (
            "INSERT INTO agent_platform.platform_audit_events "
            "(event_id, task_id, execution_id, event_type, tenant) "
            "VALUES ('ev-1', 'ADEV-1', 'e-1', 'tenant.created', '')",
            "platform_audit_events",
        ),
        (
            "INSERT INTO agent_platform.audit_events VALUES ('ev-2', 'e-1', '', 's3://evidence')",
            "audit_events.location",
        ),
        (
            "INSERT INTO agent_platform.audit_events VALUES ('ev-3', 'e-1', 'adp', NULL)",
            "audit_events.tenant",
        ),
    ],
)
def test_the_downgrade_refuses_to_drop_audit_evidence(
    connection, op, migration, statement, evidence
):
    migration.upgrade()
    connection.exec_driver_sql(statement)
    op.ddl.clear()

    with pytest.raises(
        RuntimeError, match=rf"drops {evidence} \(1 row\)\. Audit events are append-only"
    ):
        migration.downgrade()
    assert op.ddl == []


def test_the_downgrade_proceeds_without_audit_evidence(connection, op, migration):
    migration.upgrade()
    _insert(connection, "audit_events", "ev-1", "e-1", "", None)
    op.ddl.clear()

    migration.downgrade()

    assert "drop_table" in op.ddl
