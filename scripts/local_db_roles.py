"""Create the local stack's platform and tenant database login roles after the migrations.

The db-migrate container runs this after `alembic upgrade head`, as the Postgres superuser that
ALEMBIC_DATABASE_URL names. The DATABASE_URL user, which every local platform process connects
as, joins platform_service with the DATABASE_URL password. Each tenant of config/local/tenants/
gets its login role tenant_<tenant> with the PGPASSWORD of its settings file, joins
tenant_runtime, and is mapped to the tenant in tenant_db_roles, so the tenant's pods see only the
tenant's rows. `uv run python -m scripts.local_secrets` generates every one of these passwords for
the install.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from database.roles import ROLE_EXISTS, platform_login_statements, tenant_login_statements
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection

from scripts.config import EXAMPLE_CREDENTIAL_VALUE, alembic_database_url
from scripts.tenant_render import tenant_database_role

GENERATE = "Run `uv run python -m scripts.local_secrets` to generate this install's values."


class LocalRolesError(RuntimeError):
    """Raised when the local settings lack a login role's own password."""


@dataclass(frozen=True)
class LocalLogins:
    platform: tuple[str, str]
    tenants: Mapping[str, str]


def _platform_login(database_url: str, superuser: str) -> tuple[str, str]:
    parsed = urlparse(database_url)
    user, password = parsed.username or "", parsed.password or ""
    if not user or user == superuser:
        raise LocalRolesError(
            f"DATABASE_URL connects as {user or 'no user'}, and platform processes connect as a "
            f"platform login that is not the Postgres superuser {superuser}. {GENERATE}"
        )
    if password in ("", EXAMPLE_CREDENTIAL_VALUE):
        raise LocalRolesError(
            f"DATABASE_URL holds no password of this install for {user}. {GENERATE}"
        )
    return user, password


def local_logins(config_dir: Path, env: Mapping[str, str]) -> LocalLogins:
    """Return the platform login of DATABASE_URL and each local tenant's database password."""
    from scripts.local_tenants import local_tenant_names
    from scripts.tenant_config import read_tenant_settings

    directory = config_dir / "tenants"
    tenants: dict[str, str] = {}
    for tenant in local_tenant_names(config_dir):
        password = (read_tenant_settings(directory, tenant) or {}).get("PGPASSWORD", "")
        if password in ("", EXAMPLE_CREDENTIAL_VALUE):
            raise LocalRolesError(
                f"{directory / tenant}.env holds no PGPASSWORD of this install, the password of "
                f"the tenant's database role {tenant_database_role(tenant)}. {GENERATE}"
            )
        tenants[tenant] = password
    superuser = env.get("POSTGRES_USER") or "platform"
    return LocalLogins(_platform_login(env.get("DATABASE_URL", ""), superuser), tenants)


def _exists(connection: Connection, role: str) -> bool:
    return connection.execute(text(ROLE_EXISTS), {"role": role}).first() is not None


def create_roles(connection: Connection, logins: LocalLogins) -> None:
    """Create or update every login role and its mapping, which a second run leaves unchanged."""
    role, password = logins.platform
    statements = platform_login_statements(
        role, exists=_exists(connection, role), password=password
    )
    for tenant, tenant_password in sorted(logins.tenants.items()):
        statements += tenant_login_statements(
            tenant,
            exists=_exists(connection, tenant_database_role(tenant)),
            password=tenant_password,
        )
    for statement in statements:
        connection.exec_driver_sql(statement)


def main() -> int:
    from services.integration.credentials import env_config_dir

    try:
        logins = local_logins(env_config_dir(), os.environ)
    except LocalRolesError as exc:
        raise SystemExit(str(exc)) from None
    engine = create_engine(alembic_database_url(), future=True)
    try:
        with engine.begin() as connection:
            create_roles(connection, logins)
    finally:
        engine.dispose()
    tenants = ", ".join(tenant_database_role(tenant) for tenant in sorted(logins.tenants))
    print(f"[db-migrate] platform login {logins.platform[0]}, tenant logins {tenants or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
