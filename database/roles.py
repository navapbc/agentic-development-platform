"""The platform database's login roles and the statements that create them.

Each tenant process connects as its tenant's login role, a member of tenant_runtime that
tenant_db_roles maps to the tenant, so the row-level security policies admit only that tenant's
rows. Every platform process connects as a member of platform_service. In AWS the management
plane's tenant_admin login runs these statements, which need CREATEROLE and the ADMIN OPTION on
tenant_runtime and rds_iam but no superuser, and a tenant role authenticates through IAM. The
local stack's db-migrate container runs them with a password per role.
"""

from __future__ import annotations

import re

from scripts.tenant_render import tenant_database_role
from sqlalchemy.dialects import postgresql

from database.models.schema import tenant_db_roles

TENANT_RUNTIME = "tenant_runtime"
PLATFORM_SERVICE = "platform_service"
RDS_IAM = "rds_iam"
PLATFORM_LOGIN = "platform_app"
ROLE_EXISTS = "SELECT 1 FROM pg_roles WHERE rolname = :role"

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
# A pyformat dialect doubles each % of a literal, and exec_driver_sql runs the statement unbound.
_STATEMENT_DIALECT = postgresql.dialect(paramstyle="named")


def quote_identifier(name: str) -> str:
    if not _IDENTIFIER.match(name):
        raise ValueError(f"{name!r} is not a lowercase PostgreSQL identifier")
    return f'"{name}"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _login(role: str, *, exists: bool, password: str | None) -> list[str]:
    name = quote_identifier(role)
    statements = [f"ALTER ROLE {name} WITH LOGIN" if exists else f"CREATE ROLE {name} LOGIN"]
    if password is not None:
        statements.append(f"ALTER ROLE {name} WITH PASSWORD {_literal(password)}")
    return statements


def _mapping_statement(role: str, tenant: str) -> str:
    mapping = (
        postgresql.insert(tenant_db_roles)
        .values(role_name=role, tenant=tenant)
        .on_conflict_do_nothing(index_elements=[tenant_db_roles.c.role_name])
    )
    return str(mapping.compile(dialect=_STATEMENT_DIALECT, compile_kwargs={"literal_binds": True}))


def tenant_login_statements(tenant: str, *, exists: bool, password: str | None = None) -> list[str]:
    """Create or update the tenant's login role, add it to tenant_runtime, and map it.

    A role without a password joins rds_iam, which limits it to IAM database authentication.
    """
    role = tenant_database_role(tenant)
    name = quote_identifier(role)
    statements = _login(role, exists=exists, password=password)
    statements.append(f"GRANT {TENANT_RUNTIME} TO {name}")
    if password is None:
        statements.append(f"GRANT {RDS_IAM} TO {name}")
    statements.append(_mapping_statement(role, tenant))
    return statements


def platform_login_statements(role: str, *, exists: bool, password: str) -> list[str]:
    """Create or update a platform login role with its password and add it to platform_service."""
    statements = _login(role, exists=exists, password=password)
    statements.append(f"GRANT {PLATFORM_SERVICE} TO {quote_identifier(role)}")
    return statements
