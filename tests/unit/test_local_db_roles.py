"""The local db-migrate run reads the platform and tenant login roles from the local settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import local_db_roles

PLATFORM_URL = "postgresql+asyncpg://platform_app:platform-pw@postgres:5432/agent_platform"


def _config(root: Path, tenants: dict[str, str]) -> Path:
    directory = root / "tenants"
    directory.mkdir(parents=True)
    for tenant, settings in tenants.items():
        (directory / tenant).mkdir()
        (directory / f"{tenant}.env").write_text(settings, encoding="utf-8")
    return root


def _env(database_url: str = PLATFORM_URL) -> dict[str, str]:
    return {"DATABASE_URL": database_url, "POSTGRES_USER": "platform"}


def test_each_local_tenant_logs_in_as_its_own_role_with_its_own_password(tmp_path):
    config = _config(tmp_path, {"adp": "PGPASSWORD=adp-pw\n", "beta": "PGPASSWORD=beta-pw\n"})

    logins = local_db_roles.local_logins(config, _env())

    assert logins.platform == ("platform_app", "platform-pw")
    assert logins.tenants == {"adp": "adp-pw", "beta": "beta-pw"}


@pytest.mark.parametrize("settings", ["", "PGPASSWORD=\n", "PGPASSWORD=change-me-locally\n"])
def test_a_tenant_without_a_password_of_its_own_is_refused(tmp_path, settings):
    config = _config(tmp_path, {"adp": settings})

    with pytest.raises(local_db_roles.LocalRolesError, match=r"adp\.env.*scripts\.local_secrets"):
        local_db_roles.local_logins(config, _env())


@pytest.mark.parametrize(
    "database_url",
    [
        "postgresql+asyncpg://platform:superuser-pw@postgres:5432/agent_platform",
        "postgresql+asyncpg://platform_app:change-me-locally@postgres:5432/agent_platform",
        "postgresql+asyncpg://postgres:5432/agent_platform",
    ],
)
def test_platform_processes_never_connect_as_the_superuser_or_an_example_password(
    tmp_path, database_url
):
    config = _config(tmp_path, {"adp": "PGPASSWORD=adp-pw\n"})

    with pytest.raises(
        local_db_roles.LocalRolesError, match=r"DATABASE_URL.*scripts\.local_secrets"
    ):
        local_db_roles.local_logins(config, _env(database_url))
