"""row-level security on every platform table, keyed on the tenant each login role maps to

Tenant login roles join tenant_runtime and see only the rows of the tenant tenant_db_roles maps
them to. Platform processes join platform_service, which reads and writes every row, or
platform_readonly, which reads every row. Every table forces row-level security, so its owner
is held to the policies too.

The group roles are created here when absent. A database whose migrator cannot create roles
needs them created first by a role that can.

Revision ID: 0031_row_level_security
Revises: 0030_tenant_columns
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031_row_level_security"
down_revision: str | None = "0030_tenant_columns"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "agent_platform"
TENANT_RUNTIME = "tenant_runtime"
PLATFORM_SERVICE = "platform_service"
PLATFORM_READONLY = "platform_readonly"
GROUP_ROLES = (TENANT_RUNTIME, PLATFORM_SERVICE, PLATFORM_READONLY)

TENANT_OWNED = (
    "executions",
    "task_snapshots",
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
    "tenant_pauses",
    "parked_run_caps",
    "tenant_bundle_activations",
)
TENANT_APPEND_ONLY = ("audit_events",)
PLATFORM_OWNED = ("limit_grants", "tenant_disables", "platform_audit_events", "admin_posts")
ROLE_MAPPING = "tenant_db_roles"
ALL_TABLES = (*TENANT_OWNED, *TENANT_APPEND_ONLY, *PLATFORM_OWNED, ROLE_MAPPING)

CREATE_GROUP_ROLES = (
    "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'tenant_runtime') THEN "
    "CREATE ROLE tenant_runtime NOLOGIN; END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'platform_service') THEN "
    "CREATE ROLE platform_service NOLOGIN; END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'platform_readonly') THEN "
    "CREATE ROLE platform_readonly NOLOGIN; END IF; END $$",
)
CREATE_CURRENT_TENANT = (
    "CREATE FUNCTION agent_platform.current_tenant() RETURNS text LANGUAGE sql STABLE AS "
    "$$ SELECT tenant FROM agent_platform.tenant_db_roles WHERE role_name = current_user::text $$"
)

# Quotes an identifier only where PostgreSQL requires it, so these lowercase names render bare.
_quote = postgresql.dialect().identifier_preparer.quote

CURRENT_TENANT = f"{_quote(SCHEMA)}.current_tenant()"
OWN_ROWS = f"tenant = (SELECT {CURRENT_TENANT})"
REQUESTED_GRANT = f"{OWN_ROWS} AND state = 'requested' AND approver = '' AND decided_at IS NULL"


def _qualified(table: str) -> str:
    return f"{_quote(SCHEMA)}.{_quote(table)}"


def _tables(tables: Sequence[str]) -> str:
    return ", ".join(_qualified(table) for table in tables)


def _roles(roles: Sequence[str]) -> str:
    return ", ".join(_quote(role) for role in roles)


def _grants() -> list[str]:
    every_role = _roles(GROUP_ROLES)
    service = _quote(PLATFORM_SERVICE)
    readonly = _quote(PLATFORM_READONLY)
    tenant = _quote(TENANT_RUNTIME)
    return [
        f"GRANT USAGE ON SCHEMA {_quote(SCHEMA)} TO {every_role}",
        f"GRANT SELECT ON {_qualified('alembic_version')} TO {every_role}",
        f"GRANT EXECUTE ON FUNCTION {CURRENT_TENANT} TO {every_role}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {_tables(ALL_TABLES)} TO {service}",
        f"GRANT SELECT ON {_tables(ALL_TABLES)} TO {readonly}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {_tables(TENANT_OWNED)} TO {tenant}",
        f"GRANT SELECT, INSERT ON {_tables(TENANT_APPEND_ONLY)} TO {tenant}",
        f"GRANT SELECT ON {_tables((*PLATFORM_OWNED, ROLE_MAPPING))} TO {tenant}",
        f"GRANT INSERT ON {_qualified('limit_grants')} TO {tenant}",
    ]


def _policy(name: str, table: str, role: str, command: str, using: str, check: str) -> str:
    clauses = [
        f"CREATE POLICY {_quote(name)} ON {_qualified(table)} FOR {command} TO {_quote(role)}"
    ]
    if using:
        clauses.append(f"USING ({using})")
    if check:
        clauses.append(f"WITH CHECK ({check})")
    return " ".join(clauses)


def _policies() -> list[tuple[str, str, str, str, str, str]]:
    """Every policy as its name, table, role, command, USING, and WITH CHECK expressions."""
    policies = []
    for table in ALL_TABLES:
        policies.append(("platform_service_rows", table, PLATFORM_SERVICE, "ALL", "true", "true"))
        policies.append(("platform_readonly_rows", table, PLATFORM_READONLY, "SELECT", "true", ""))
    for table in TENANT_OWNED:
        policies.append(("tenant_own_rows", table, TENANT_RUNTIME, "ALL", OWN_ROWS, OWN_ROWS))
    for table in (*TENANT_APPEND_ONLY, *PLATFORM_OWNED):
        policies.append(("tenant_read_own", table, TENANT_RUNTIME, "SELECT", OWN_ROWS, ""))
    for table in TENANT_APPEND_ONLY:
        policies.append(("tenant_append_own", table, TENANT_RUNTIME, "INSERT", "", OWN_ROWS))
    policies.append(
        ("tenant_request_grant", "limit_grants", TENANT_RUNTIME, "INSERT", "", REQUESTED_GRANT)
    )
    policies.append(
        (
            "tenant_own_mapping",
            ROLE_MAPPING,
            TENANT_RUNTIME,
            "SELECT",
            "role_name = current_user::text",
            "",
        )
    )
    return policies


def _upgrade_statements() -> list[str]:
    statements = [*CREATE_GROUP_ROLES, CREATE_CURRENT_TENANT, *_grants()]
    for table in ALL_TABLES:
        statements.append(f"ALTER TABLE {_qualified(table)} ENABLE ROW LEVEL SECURITY")
        statements.append(f"ALTER TABLE {_qualified(table)} FORCE ROW LEVEL SECURITY")
    statements.extend(_policy(*policy) for policy in _policies())
    return statements


def _downgrade_statements() -> list[str]:
    statements = [
        f"DROP POLICY {_quote(name)} ON {_qualified(table)}" for name, table, *_ in _policies()
    ]
    for table in ALL_TABLES:
        statements.append(f"ALTER TABLE {_qualified(table)} NO FORCE ROW LEVEL SECURITY")
        statements.append(f"ALTER TABLE {_qualified(table)} DISABLE ROW LEVEL SECURITY")
    every_role = _roles(GROUP_ROLES)
    statements.append(f"REVOKE ALL ON {_tables(ALL_TABLES)} FROM {every_role}")
    statements.append(f"REVOKE ALL ON {_qualified('alembic_version')} FROM {every_role}")
    statements.append(f"REVOKE ALL ON SCHEMA {_quote(SCHEMA)} FROM {every_role}")
    statements.append(f"DROP FUNCTION {CURRENT_TENANT}")
    return statements


def upgrade() -> None:
    for statement in _upgrade_statements():
        op.execute(statement)


def downgrade() -> None:
    for statement in _downgrade_statements():
        op.execute(statement)
