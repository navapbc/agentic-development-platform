"""The optional tenant backfill of docs/tenant-config.md, run against a migrated Postgres.

The test reads the SQL block of the Optional backfill section, seeds rows inside one transaction
as the ALEMBIC_DATABASE_URL role, which row-level security does not restrict, runs the block, and
rolls everything back. When the database is unreachable or its schema predates the row-level
security migration, the test fails with REQUIRE_POSTGRES=1, as inv ci sets it, and is skipped
otherwise.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from database.engine import create_platform_engine
from database.models import schema
from scripts.config import alembic_database_url
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from tests.support import postgres_unavailable

TENANT = "bftest"
UPGRADE_TIME = "2026-01-01T00:00:00Z"
BEFORE = "2025-06-01T00:00:00Z"
AFTER = "2026-06-01T00:00:00Z"
_DOC = Path(__file__).parents[2] / "docs/tenant-config.md"


def _backfill_statements() -> list[str]:
    section = _DOC.read_text(encoding="utf-8").split("### Optional backfill", 1)[1]
    block = re.search(r"```sql\n(.*?)```", section, re.S)
    assert block is not None
    sql = block[1].replace("<tenant>", TENANT).replace("<upgrade time>", UPGRADE_TIME)
    return [statement for statement in sql.split(";\n") if statement.strip()]


@pytest.fixture
async def conn() -> AsyncIterator[AsyncConnection]:
    engine = create_platform_engine(alembic_database_url())
    try:
        connection = await engine.connect()
    except (OSError, DBAPIError) as exc:
        await engine.dispose()
        postgres_unavailable(f"no Postgres at ALEMBIC_DATABASE_URL: {exc}")
    try:
        transaction = await connection.begin()
        try:
            mapping = text("SELECT to_regclass('agent_platform.tenant_db_roles')")
            if (await connection.execute(mapping)).scalar() is None:
                postgres_unavailable(
                    "the database schema predates the row-level security migration"
                )
            await _seed(connection)
            yield connection
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
        await engine.dispose()


async def _insert(conn: AsyncConnection, table: str, **values: object) -> None:
    await conn.execute(insert(getattr(schema, table)).values(**values))


async def _execution(
    conn: AsyncConnection, name: str, tenant: str, created_at: str, task: str = ""
) -> None:
    await conn.execute(
        text(
            "INSERT INTO agent_platform.executions "
            "(execution_id, task_id, workflow_id, state, tenant, created_at) "
            "VALUES (:id, :task, :id, 'COMPLETED', :tenant, CAST(:created_at AS timestamptz))"
        ),
        {"id": name, "task": task or f"T-{name}", "tenant": tenant, "created_at": created_at},
    )


async def _seed(conn: AsyncConnection) -> None:
    await _execution(conn, "bf-pre", "", BEFORE)
    await _execution(conn, "bf-post", "", AFTER)
    await _execution(conn, "bf-held", TENANT, BEFORE)
    await _execution(conn, "bf-pre-shared", "", BEFORE, task="T-bf-shared")
    await _execution(conn, "bf-post-shared", "", AFTER, task="T-bf-shared")
    await _insert(
        conn,
        "orphan_artifacts",
        id="orphan-bf-shared",
        artifact_type="branch",
        external_id="agent/T-bf-shared",
        owning_workflow="T-bf-shared",
        tenant="",
    )
    for execution in ("bf-pre", "bf-post"):
        await _insert(
            conn,
            "audit_events",
            event_id=f"ev-{execution}",
            task_id=f"T-{execution}",
            execution_id=execution,
            event_type="TEST",
            tenant="",
        )
    await _insert(
        conn,
        "task_snapshots",
        snapshot_id="snap-bf-pre",
        execution_id="bf-pre",
        task_id="T-bf-pre",
        jira_project="BF",
        jira_source="test",
        content_hash="h",
        payload={},
        tenant="",
    )
    await _insert(
        conn, "usage_metrics", execution_id="bf-pre", stage="plan", task_id="T-bf-pre", tenant=""
    )
    await _insert(
        conn,
        "evidence_artifacts",
        artifact_id="art-bf-pre",
        execution_id="bf-pre",
        content_hash="h",
        source_component="test",
        tenant="",
    )
    await _insert(
        conn, "suspended_flows", workflow_id="bf-pre", reason="TEST", resume_on="TEST", tenant=""
    )
    await _insert(
        conn,
        "orphan_artifacts",
        id="orphan-bf-pre",
        artifact_type="branch",
        external_id="agent/T-bf-pre",
        owning_workflow="T-bf-pre",
        tenant="",
    )
    for key, execution, tenant in (
        ("bf-own", "bf-pre", ""),
        ("bf-collide", "bf-pre", ""),
        ("bf-collide", "bf-held", TENANT),
        ("bf-intake", "", ""),
    ):
        await _insert(
            conn,
            "side_effects",
            side_effect_key=key,
            task_id="T-bf-pre",
            execution_id=execution,
            operation="test",
            target="test",
            tenant=tenant,
        )
    for task, execution, tenant in (
        ("T-bf-own", "bf-pre", ""),
        ("T-bf-collide", "bf-pre", ""),
        ("T-bf-collide", "bf-held", TENANT),
    ):
        await _insert(
            conn, "run_file_impact", task_id=task, execution_id=execution, paths=[], tenant=tenant
        )


async def _tenant(conn: AsyncConnection, query: str) -> str:
    return (await conn.execute(text(query))).scalar_one()


async def test_the_backfill_moves_only_the_rows_of_executions_recorded_before_the_upgrade(
    conn: AsyncConnection,
) -> None:
    for statement in _backfill_statements():
        await conn.exec_driver_sql(statement)

    moved = {
        "executions": "SELECT tenant FROM agent_platform.executions WHERE execution_id = 'bf-pre'",
        "audit_events": "SELECT tenant FROM agent_platform.audit_events "
        "WHERE event_id = 'ev-bf-pre'",
        "task_snapshots": "SELECT tenant FROM agent_platform.task_snapshots "
        "WHERE snapshot_id = 'snap-bf-pre'",
        "usage_metrics": "SELECT tenant FROM agent_platform.usage_metrics "
        "WHERE execution_id = 'bf-pre'",
        "evidence_artifacts": "SELECT tenant FROM agent_platform.evidence_artifacts "
        "WHERE artifact_id = 'art-bf-pre'",
        "suspended_flows": "SELECT tenant FROM agent_platform.suspended_flows "
        "WHERE workflow_id = 'bf-pre'",
        "orphan_artifacts": "SELECT tenant FROM agent_platform.orphan_artifacts "
        "WHERE id = 'orphan-bf-pre'",
        "side_effects": "SELECT tenant FROM agent_platform.side_effects "
        "WHERE side_effect_key = 'bf-own'",
        "run_file_impact": "SELECT tenant FROM agent_platform.run_file_impact "
        "WHERE task_id = 'T-bf-own'",
    }
    kept = {
        "execution after the upgrade": "SELECT tenant FROM agent_platform.executions "
        "WHERE execution_id = 'bf-post'",
        "audit event after the upgrade": "SELECT tenant FROM agent_platform.audit_events "
        "WHERE event_id = 'ev-bf-post'",
        "colliding side effect": "SELECT min(tenant) FROM agent_platform.side_effects "
        "WHERE side_effect_key = 'bf-collide' AND execution_id = 'bf-pre'",
        "colliding file impact": "SELECT min(tenant) FROM agent_platform.run_file_impact "
        "WHERE task_id = 'T-bf-collide' AND execution_id = 'bf-pre'",
        "intake record": "SELECT tenant FROM agent_platform.side_effects "
        "WHERE side_effect_key = 'bf-intake'",
        "orphan of a task an execution after the upgrade holds": "SELECT tenant "
        "FROM agent_platform.orphan_artifacts WHERE id = 'orphan-bf-shared'",
    }
    assert {name: await _tenant(conn, query) for name, query in moved.items()} == dict.fromkeys(
        moved, TENANT
    )
    assert {name: await _tenant(conn, query) for name, query in kept.items()} == dict.fromkeys(
        kept, ""
    )
