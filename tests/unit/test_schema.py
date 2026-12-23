"""Unit tests for the platform's own database schema."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from database.models import SCHEMA, metadata
from sqlalchemy import UniqueConstraint

EXPECTED_TABLES = {
    "executions",
    "task_snapshots",
    "audit_events",
    "evidence_artifacts",
    "work_claims",
    "sequence_gate",
    "orphan_artifacts",
    "side_effects",
    "suspended_flows",
    "usage_metrics",
    "run_file_impact",
    "slack_approver_groups",
    "model_path_health",
    "limit_grants",
    "tenant_pauses",
    "tenant_disables",
    "parked_run_caps",
    "tenant_bundle_activations",
    "tenant_db_roles",
    "admin_posts",
    "platform_audit_events",
}


def test_schema_name_is_agent_platform():
    assert SCHEMA == "agent_platform"
    assert metadata.schema == "agent_platform"


def test_all_expected_tables_present():
    assert {t.name for t in metadata.sorted_tables} == EXPECTED_TABLES


def test_every_table_bound_to_agent_platform_schema():
    for table in metadata.tables.values():
        assert table.schema == "agent_platform", table.name


def test_task_snapshot_is_immutable_per_execution_version():
    snapshots = metadata.tables["agent_platform.task_snapshots"]
    unique_cols = {
        tuple(c.name for c in constraint.columns)
        for constraint in snapshots.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert ("execution_id", "version") in unique_cols


def test_work_claim_unique_per_tenant_task_work_unit():
    claims = metadata.tables["agent_platform.work_claims"]
    unique_cols = {
        tuple(c.name for c in constraint.columns)
        for constraint in claims.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert unique_cols == {("tenant", "task_id", "work_unit")}


def test_sequence_gate_keyed_by_tenant_and_task():
    gate = metadata.tables["agent_platform.sequence_gate"]
    assert tuple(c.name for c in gate.primary_key.columns) == ("tenant", "task_id")


def test_evidence_is_content_addressed_per_execution():
    evidence = metadata.tables["agent_platform.evidence_artifacts"]
    unique_cols = {
        tuple(c.name for c in constraint.columns)
        for constraint in evidence.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert unique_cols == {("execution_id", "content_hash")}
    assert not evidence.c.content_hash.unique


def test_slack_approver_groups_keyed_by_tenant_and_group():
    groups = metadata.tables["agent_platform.slack_approver_groups"]
    assert tuple(c.name for c in groups.primary_key.columns) == ("tenant", "group_id")


def test_every_table_names_its_tenant():
    for table in metadata.tables.values():
        assert "tenant" in table.c, table.name
        assert not table.c.tenant.nullable, table.name


def test_run_file_impact_keyed_by_tenant_and_task():
    impact = metadata.tables["agent_platform.run_file_impact"]
    assert tuple(c.name for c in impact.primary_key.columns) == ("tenant", "task_id")


def test_side_effects_keyed_by_tenant_and_key():
    ledger = metadata.tables["agent_platform.side_effects"]
    assert tuple(c.name for c in ledger.primary_key.columns) == ("tenant", "side_effect_key")


def test_admin_post_columns_live_only_in_admin_posts():
    for name in ("limit_grants", "model_path_health"):
        table = metadata.tables[f"agent_platform.{name}"]
        assert not [c.name for c in table.c if c.name.startswith("admin_slack")], name
    posts = metadata.tables["agent_platform.admin_posts"]
    assert tuple(c.name for c in posts.primary_key.columns) == (
        "tenant",
        "subject_kind",
        "subject_id",
    )


def test_tenant_db_roles_maps_each_role_to_one_tenant():
    roles = metadata.tables["agent_platform.tenant_db_roles"]
    assert tuple(c.name for c in roles.primary_key.columns) == ("role_name",)


class _RecordingOp:
    def __init__(self) -> None:
        self.metadata = sa.MetaData()
        self.added: set[tuple[str, str, bool]] = set()
        self.dropped: set[tuple[str, str]] = set()
        self.primary_keys: dict[str, list[str]] = {}
        self.required: dict[tuple[str, str], Any] = {}
        self.steps: list[tuple[str, str]] = []

    def f(self, name: str) -> str:
        return name

    def execute(self, statement: str) -> None:
        pass

    def create_table(self, name: str, *columns: Any, schema: str) -> None:
        sa.Table(name, self.metadata, *columns, schema=schema)

    def add_column(self, table: str, column: sa.Column, schema: str) -> None:
        self.added.add((table, column.name, column.nullable))
        self.steps.append((table, f"add {column.name}"))

    def drop_column(self, table: str, column: str, schema: str) -> None:
        self.dropped.add((table, column))

    def alter_column(self, table: str, column: str, *, nullable: bool, **kwargs: Any) -> None:
        if not nullable:
            self.required[(table, column)] = kwargs.get("server_default")
            self.steps.append((table, f"require {column}"))

    def create_primary_key(self, name: str, table: str, columns: list[str], schema: str) -> None:
        self.primary_keys[table] = columns
        self.steps.append((table, "primary key"))

    def drop_constraint(self, *args: Any, **kwargs: Any) -> None:
        pass

    def create_index(self, name: str, table: str, columns: list[str], schema: str) -> None:
        self.steps.append((table, "index"))

    def steps_of(self, table: str) -> list[str]:
        return [step for name, step in self.steps if name == table]


def test_the_tenant_columns_migration_builds_the_schema_the_models_declare(monkeypatch):
    path = Path(__file__).parents[2] / "database/migrations/versions/0030_tenant_columns.py"
    spec = importlib.util.spec_from_file_location("tenant_columns", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    op = _RecordingOp()
    monkeypatch.setattr(module, "op", op)

    module.upgrade()

    assert module.down_revision == "0029_tenant_removed_state"
    indexed = ("task_snapshots", "audit_events", "suspended_flows", "usage_metrics")
    rekeyed = ("side_effects", "run_file_impact")
    assert op.required == {(table, "tenant"): None for table in ("executions", *indexed, *rekeyed)}
    assert op.added == {(table, "tenant", True) for table in (*indexed, *rekeyed)} | {
        ("audit_events", "location", True)
    }
    assert op.steps_of("executions") == ["require tenant"]
    for table in indexed:
        assert op.steps_of(table)[:3] == ["add tenant", "require tenant", "index"], table
    for table in rekeyed:
        assert op.steps_of(table) == ["add tenant", "require tenant", "primary key"], table
    assert op.primary_keys == {
        "side_effects": ["tenant", "side_effect_key"],
        "run_file_impact": ["tenant", "task_id"],
    }
    assert {column for _, column in op.dropped} == {
        "admin_slack_channel",
        "admin_slack_ts",
        "admin_slack_token",
        "admin_slack_blocks",
    }
    for name in ("admin_posts", "platform_audit_events", "tenant_db_roles"):
        created = op.metadata.tables[f"agent_platform.{name}"]
        declared = metadata.tables[f"agent_platform.{name}"]
        assert [(c.name, c.nullable, c.primary_key) for c in created.columns] == [
            (c.name, c.nullable, c.primary_key) for c in declared.columns
        ], name
