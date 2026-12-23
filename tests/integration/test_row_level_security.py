"""Row-level security of the platform schema, checked against a migrated Postgres.

The test connects with ALEMBIC_DATABASE_URL, the role the migrations run as, which must be able to
create roles, such as the local stack's superuser. It creates tenant and platform roles inside one
transaction, acts as each with SET ROLE, and rolls everything back, so it leaves no role or row
behind. When the database is unreachable, its schema predates the row-level security policies, or
the role cannot create roles, the test fails with REQUIRE_POSTGRES=1, as inv ci sets it, and is
skipped otherwise.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from database.engine import create_platform_engine
from database.roles import quote_identifier
from scripts.config import alembic_database_url
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from tests.support import postgres_unavailable

ADP = "rls_test_adp"
BETA = "rls_test_beta"
PLATFORM = "rls_test_platform"


async def _rls_ready(conn: AsyncConnection) -> str:
    """Return why the database cannot run these checks, or an empty string when it can."""
    mapping = text("SELECT to_regclass('agent_platform.tenant_db_roles')")
    if (await conn.execute(mapping)).scalar() is None:
        return "the database schema predates the row-level security migration"
    can_create = (
        await conn.execute(
            text("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user")
        )
    ).scalar()
    if not can_create:
        return "the configured database role cannot create the test roles"
    return ""


@asynccontextmanager
async def _migrated_connection(url: str) -> AsyncIterator[AsyncConnection]:
    engine = create_platform_engine(url)
    try:
        connection = await engine.connect()
    except (OSError, DBAPIError) as exc:
        await engine.dispose()
        postgres_unavailable(f"no Postgres at ALEMBIC_DATABASE_URL: {exc}")
    try:
        transaction = await connection.begin()
        try:
            reason = await _rls_ready(connection)
            if reason:
                postgres_unavailable(reason)
            yield connection
        finally:
            await transaction.rollback()
    finally:
        await connection.close()
        await engine.dispose()


@pytest.fixture
async def conn() -> AsyncIterator[AsyncConnection]:
    async with _migrated_connection(alembic_database_url()) as connection:
        await _seed(connection)
        yield connection


async def _seed(conn: AsyncConnection) -> None:
    for role, group in ((ADP, "tenant_runtime"), (BETA, "tenant_runtime")):
        await conn.exec_driver_sql(
            f"CREATE ROLE {quote_identifier(role)} NOLOGIN IN ROLE {quote_identifier(group)}"
        )
    await conn.exec_driver_sql(
        f"CREATE ROLE {quote_identifier(PLATFORM)} NOLOGIN IN ROLE platform_service"
    )
    await conn.execute(
        text(
            "INSERT INTO agent_platform.tenant_db_roles (role_name, tenant) "
            "VALUES (:adp, 'adp'), (:beta, 'beta')"
        ),
        {"adp": ADP, "beta": BETA},
    )
    for tenant in ("adp", "beta"):
        await conn.execute(
            text(
                "INSERT INTO agent_platform.executions (execution_id, task_id, tenant) "
                "VALUES (:execution, 'T-1', :tenant)"
            ),
            {"execution": f"rls-{tenant}", "tenant": tenant},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_platform.limit_grants "
                "(request_id, tenant, limit_name, scope, amount, state, requester) "
                "VALUES (:request, :tenant, 'RUN_MODEL_BUDGET_USD', 'run', 5, 'requested', 'u')"
            ),
            {"request": f"rls-{tenant}", "tenant": tenant},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_platform.tenant_disables (tenant, disabled_by, disabled_at) "
                "VALUES (:tenant, 'admin', now())"
            ),
            {"tenant": tenant},
        )
        await conn.execute(
            text(
                "INSERT INTO agent_platform.audit_events "
                "(event_id, task_id, execution_id, event_type, tenant) "
                "VALUES (:event, 'T-1', :execution, 'seeded', :tenant)"
            ),
            {"event": f"rls-{tenant}", "execution": f"rls-{tenant}", "tenant": tenant},
        )


async def _as(conn: AsyncConnection, role: str, sql: str, **params: Any) -> list[Any]:
    """Run ``sql`` as ``role`` in a savepoint and return its rows, or [] when it returns none."""
    async with conn.begin_nested():
        await conn.exec_driver_sql(f"SET LOCAL ROLE {quote_identifier(role)}")
        result = await conn.execute(text(sql), params)
        rows = list(result.all()) if result.returns_rows else []
        await conn.execute(text("RESET ROLE"))
    return rows


async def _refused(conn: AsyncConnection, role: str, sql: str, **params: Any) -> str:
    with pytest.raises(DBAPIError) as refused:
        await _as(conn, role, sql, **params)
    return str(refused.value.orig)


async def test_every_platform_table_forces_row_level_security(conn):
    rows = (
        await conn.execute(
            text(
                "SELECT relname FROM pg_class "
                "WHERE relnamespace = 'agent_platform'::regnamespace AND relkind = 'r' "
                "AND relname <> 'alembic_version' "
                "AND NOT (relrowsecurity AND relforcerowsecurity)"
            )
        )
    ).all()
    assert rows == []


async def test_a_tenant_role_reads_only_its_own_limit_grants(conn):
    rows = await _as(conn, ADP, "SELECT tenant FROM agent_platform.limit_grants")
    assert {row.tenant for row in rows} == {"adp"}


async def test_a_tenant_role_cannot_approve_a_limit_grant(conn):
    reason = await _refused(
        conn,
        ADP,
        "UPDATE agent_platform.limit_grants SET state = 'granted' WHERE request_id = 'rls-adp'",
    )
    assert "permission denied" in reason


async def test_a_tenant_role_cannot_request_a_limit_grant_for_another_tenant(conn):
    insert = (
        "INSERT INTO agent_platform.limit_grants "
        "(request_id, tenant, limit_name, scope, amount, state, requester) "
        "VALUES (:request, :tenant, 'RUN_MODEL_BUDGET_USD', 'run', 5, :state, 'u')"
    )
    await _as(conn, ADP, insert, request="rls-adp-own", tenant="adp", state="requested")
    reason = await _refused(
        conn, ADP, insert, request="rls-adp-beta", tenant="beta", state="requested"
    )
    assert "row-level security" in reason
    reason = await _refused(
        conn, ADP, insert, request="rls-adp-granted", tenant="adp", state="granted"
    )
    assert "row-level security" in reason


async def test_a_tenant_role_cannot_clear_its_disable(conn):
    reason = await _refused(
        conn, ADP, "DELETE FROM agent_platform.tenant_disables WHERE tenant = 'adp'"
    )
    assert "permission denied" in reason


async def test_a_tenant_role_cannot_write_platform_approver_groups(conn):
    reason = await _refused(
        conn,
        ADP,
        "INSERT INTO agent_platform.slack_approver_groups "
        "(tenant, group_id, members, refreshed_at) VALUES ('_platform', 'G1', '[]', now())",
    )
    assert "row-level security" in reason


async def test_two_tenants_keep_their_own_file_impact_for_one_issue_key(conn):
    upsert = (
        "INSERT INTO agent_platform.run_file_impact (tenant, task_id, execution_id, paths) "
        "VALUES (:tenant, 'T-1', :execution, CAST(:paths AS json)) "
        "ON CONFLICT (tenant, task_id) DO UPDATE SET paths = excluded.paths"
    )
    await _as(conn, ADP, upsert, tenant="adp", execution="rls-adp", paths='["adp.py"]')
    await _as(conn, BETA, upsert, tenant="beta", execution="rls-beta", paths='["beta.py"]')
    rows = (
        await conn.execute(
            text(
                "SELECT tenant, paths::text AS paths FROM agent_platform.run_file_impact "
                "WHERE task_id = 'T-1' AND tenant IN ('adp', 'beta') ORDER BY tenant"
            )
        )
    ).all()
    assert [(row.tenant, row.paths) for row in rows] == [
        ("adp", '["adp.py"]'),
        ("beta", '["beta.py"]'),
    ]


async def test_a_tenant_role_cannot_rewrite_its_own_audit_trail(conn):
    reason = await _refused(
        conn,
        ADP,
        "UPDATE agent_platform.audit_events SET reason = 'rewritten' WHERE event_id = 'rls-adp'",
    )
    assert "permission denied" in reason
    reason = await _refused(
        conn, ADP, "DELETE FROM agent_platform.audit_events WHERE event_id = 'rls-adp'"
    )
    assert "permission denied" in reason


async def test_a_platform_service_role_reads_every_tenants_executions(conn):
    rows = await _as(
        conn,
        PLATFORM,
        "SELECT tenant FROM agent_platform.executions WHERE execution_id LIKE 'rls-%'",
    )
    assert {row.tenant for row in rows} == {"adp", "beta"}


_UNREACHABLE = "postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none"


async def test_an_unreachable_database_fails_the_checks_when_postgres_is_required(monkeypatch):
    monkeypatch.setenv("REQUIRE_POSTGRES", "1")

    with pytest.raises(pytest.fail.Exception, match="no Postgres at ALEMBIC_DATABASE_URL"):
        async with _migrated_connection(_UNREACHABLE):
            pass


async def test_an_unreachable_database_skips_the_checks_when_postgres_is_not_required(
    monkeypatch,
):
    monkeypatch.delenv("REQUIRE_POSTGRES", raising=False)

    with pytest.raises(pytest.skip.Exception, match="no Postgres at ALEMBIC_DATABASE_URL"):
        async with _migrated_connection(_UNREACHABLE):
            pass


class _PreRowLevelSecuritySchema:
    async def connect(self) -> _PreRowLevelSecuritySchema:
        return self

    async def begin(self) -> _PreRowLevelSecuritySchema:
        return self

    async def execute(self, _statement: Any) -> _PreRowLevelSecuritySchema:
        return self

    def scalar(self) -> None:
        return None

    async def rollback(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def dispose(self) -> None:
        pass


async def test_a_schema_before_row_level_security_fails_the_checks_when_postgres_is_required(
    monkeypatch,
):
    monkeypatch.setenv("REQUIRE_POSTGRES", "1")
    monkeypatch.setattr(
        sys.modules[__name__], "create_platform_engine", lambda _url: _PreRowLevelSecuritySchema()
    )

    with pytest.raises(pytest.fail.Exception, match="predates the row-level security migration"):
        async with _migrated_connection(_UNREACHABLE):
            pass
