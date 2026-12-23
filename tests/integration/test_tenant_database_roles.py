"""Tenant and platform login roles, created against a migrated Postgres.

The test connects with ALEMBIC_DATABASE_URL, the role the migrations run as, which must be able to
create roles, such as the local stack's superuser. Everything runs in one transaction that rolls
back, so it leaves no role or row behind. When the database is unreachable or its schema predates
the row-level security migration, the test fails with REQUIRE_POSTGRES=1, as inv ci sets it, and
is skipped otherwise.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from database.roles import quote_identifier, tenant_login_statements
from scripts.config import alembic_database_url
from scripts.local_db_roles import LocalLogins, create_roles
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from tests.support import postgres_unavailable

TENANTS = {"rolestesta": "a-pw", "rolestestb": "b-pw"}
PLATFORM = "roles_test_platform"
ADMIN = "roles_test_admin"


@contextmanager
def _migrated_connection(url: str) -> Iterator[Connection]:
    engine = create_engine(url, future=True)
    try:
        connection = engine.connect()
    except (OSError, OperationalError) as exc:
        engine.dispose()
        postgres_unavailable(f"no Postgres at ALEMBIC_DATABASE_URL: {exc}")
    try:
        transaction = connection.begin()
        try:
            mapping = text("SELECT to_regclass('agent_platform.tenant_db_roles')")
            if connection.execute(mapping).scalar() is None:
                postgres_unavailable(
                    "the database schema predates the row-level security migration"
                )
            yield connection
        finally:
            transaction.rollback()
    finally:
        connection.close()
        engine.dispose()


@pytest.fixture
def conn() -> Iterator[Connection]:
    with _migrated_connection(alembic_database_url()) as connection:
        yield connection


def _member(conn: Connection, role: str, group: str) -> bool:
    query = text("SELECT pg_has_role(:role, :group, 'MEMBER')")
    return bool(conn.execute(query, {"role": role, "group": group}).scalar())


def _mapped(conn: Connection) -> dict[str, str]:
    rows = conn.execute(text("SELECT role_name, tenant FROM agent_platform.tenant_db_roles"))
    return dict(rows.tuples().all())


def test_the_local_db_migrate_run_creates_a_mapped_login_role_per_tenant(conn):
    logins = LocalLogins(platform=(PLATFORM, "platform-pw"), tenants=TENANTS)

    create_roles(conn, logins)
    create_roles(conn, logins)

    mapped = _mapped(conn)
    for tenant in TENANTS:
        role = f"tenant_{tenant}"
        login = text("SELECT rolcanlogin FROM pg_roles WHERE rolname = :role")
        assert conn.execute(login, {"role": role}).scalar() is True
        assert _member(conn, role, "tenant_runtime")
        assert mapped[role] == tenant
    assert _member(conn, PLATFORM, "platform_service")
    assert not _member(conn, PLATFORM, "tenant_runtime")


def test_platform_admin_onboards_a_tenant_role_with_no_superuser(conn):
    if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'rds_iam'")).first() is None:
        conn.execute(text("CREATE ROLE rds_iam NOLOGIN"))
    admin = quote_identifier(ADMIN)
    conn.exec_driver_sql(
        f"CREATE ROLE {admin} LOGIN CREATEROLE NOSUPERUSER IN ROLE platform_service"
    )
    conn.exec_driver_sql(f"GRANT tenant_runtime TO {admin} WITH ADMIN OPTION")
    conn.exec_driver_sql(f"GRANT rds_iam TO {admin} WITH ADMIN OPTION")

    conn.exec_driver_sql(f"SET LOCAL ROLE {admin}")
    superuser = text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
    assert conn.execute(superuser).scalar() is False
    for statement in tenant_login_statements("rolestesta", exists=False):
        conn.exec_driver_sql(statement)
    conn.execute(text("RESET ROLE"))

    assert _member(conn, "tenant_rolestesta", "tenant_runtime")
    assert _member(conn, "tenant_rolestesta", "rds_iam")
    assert _mapped(conn)["tenant_rolestesta"] == "rolestesta"


def test_a_tenant_login_reads_only_its_own_rows(conn):
    create_roles(conn, LocalLogins(platform=(PLATFORM, "platform-pw"), tenants=TENANTS))
    for tenant in TENANTS:
        conn.execute(
            text(
                "INSERT INTO agent_platform.executions (execution_id, task_id, tenant) "
                "VALUES (:execution, 'T-1', :tenant)"
            ),
            {"execution": f"roles-{tenant}", "tenant": tenant},
        )

    conn.execute(text("SET LOCAL ROLE tenant_rolestesta"))
    seen = conn.execute(
        text("SELECT tenant FROM agent_platform.executions WHERE execution_id LIKE 'roles-%'")
    ).scalars()

    assert set(seen) == {"rolestesta"}


def test_an_unreachable_database_fails_the_role_checks_when_postgres_is_required(monkeypatch):
    monkeypatch.setenv("REQUIRE_POSTGRES", "1")

    with (
        pytest.raises(pytest.fail.Exception, match="no Postgres at ALEMBIC_DATABASE_URL"),
        _migrated_connection("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none"),
    ):
        pass
