"""The Restart run lookup of a ticket's runs, run against a migrated Postgres.

The test seeds executions inside one transaction as the ALEMBIC_DATABASE_URL role, which row-level
security does not restrict, and rolls everything back. When the database is unreachable or its
schema predates the row-level security migration, the test fails with REQUIRE_POSTGRES=1, as
inv ci sets it, and is skipped otherwise.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from database.engine import create_platform_engine
from scripts.config import alembic_database_url
from services.orchestration.alert_actions import restart_refusal, ticket_runs
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from tests.support import postgres_unavailable

TENANT = "rstest"
TICKET = "RST-1"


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
            yield connection
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
        await engine.dispose()


async def _execution(
    conn: AsyncConnection, name: str, state: str, created_at: str, tenant: str = TENANT
) -> None:
    await conn.execute(
        text(
            "INSERT INTO agent_platform.executions "
            "(execution_id, task_id, workflow_id, state, tenant, created_at) "
            "VALUES (:id, :task, :id, CAST(:state AS agent_platform.execution_state), :tenant, "
            "CAST(:created_at AS timestamptz))"
        ),
        {"id": name, "task": TICKET, "state": state, "tenant": tenant, "created_at": created_at},
    )


async def test_a_stale_alert_finds_the_newer_run_of_its_tenant_only(conn) -> None:
    await _execution(conn, "rst-old", "FAILED", "2026-12-01T00:00:00Z")
    await _execution(conn, "rst-new", "AWAITING_HUMAN", "2026-12-02T00:00:00Z")
    await _execution(conn, "rst-other", "IMPLEMENTING", "2026-12-03T00:00:00Z", tenant="rsother")

    issue_key, runs = await ticket_runs(conn, "rst-old", TENANT)

    assert issue_key == TICKET
    assert {run.execution_id for run in runs} == {"rst-old", "rst-new"}
    assert restart_refusal(issue_key, "rst-old", runs).startswith(
        f"Run rst-new on {TICKET} started after this alert's run"
    )
    assert await ticket_runs(conn, "rst-other", TENANT) == ("", [])
