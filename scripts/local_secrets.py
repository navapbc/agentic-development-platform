"""Generate this install's local platform secrets into the local settings files.

Local pods reach the Compose services by address, so a secret every checkout shares would admit
any of them. This writes a Postgres superuser password, a LiteLLM master key, the model key
derivation secret, the local identity issuer key, and the key that signs the buttons of
administrator Slack posts for this install into config/local/platform.env, and points
ALEMBIC_DATABASE_URL at the superuser password. Platform processes connect as the platform_app
login rather than the superuser, so DATABASE_URL gets that user and a password of its own. Each
tenant's settings file under config/local/tenants/ gets a PGPASSWORD of its own for the tenant's
database login role, and a MinIO login of its own, the user tenant-<tenant> with a secret key, as
EVIDENCE_OBJECT_STORE_ACCESS_KEY, EVIDENCE_OBJECT_STORE_SECRET_KEY, SANDBOX_TRANSFER_ACCESS_KEY, and
SANDBOX_TRANSFER_SECRET_KEY. The db-migrate step creates the database roles and the MinIO users
with these values.
A secret that already holds a value other than its example value is kept, because the Postgres
volume and the keys LiteLLM issued depend on it. Platform services refuse to start while any of
them holds its example value.

Run it once per install, and again after adding a tenant, with
`uv run python -m scripts.local_secrets`.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from database.roles import PLATFORM_LOGIN
from dotenv import dotenv_values

from scripts.config import EXAMPLE_CREDENTIAL_VALUE
from scripts.env_file import PLATFORM_ENV_FILE, TENANTS_DIRECTORY, platform_env_path, set_values

OBJECT_STORE_ACCESS_KEYS = ("EVIDENCE_OBJECT_STORE_ACCESS_KEY", "SANDBOX_TRANSFER_ACCESS_KEY")
OBJECT_STORE_SECRET_KEYS = ("EVIDENCE_OBJECT_STORE_SECRET_KEY", "SANDBOX_TRANSFER_SECRET_KEY")
GENERATORS: dict[str, Callable[[], str]] = {
    "POSTGRES_PASSWORD": lambda: secrets.token_hex(24),
    "LITELLM_MASTER_KEY": lambda: f"sk-{secrets.token_urlsafe(32)}",
    "MODEL_KEY_DERIVATION_SECRET": lambda: secrets.token_urlsafe(32),
    "LOCAL_IDENTITY_ISSUER_KEY": lambda: secrets.token_urlsafe(32),
    "SLACK_PLATFORM_ACTION_KEY": lambda: secrets.token_urlsafe(32),
}


def _database_password() -> str:
    return secrets.token_hex(24)


def _with_credentials(url: str, user: str, password: str) -> str:
    parsed = urlparse(url)
    host = parsed.netloc.rpartition("@")[2]
    return urlunparse(parsed._replace(netloc=f"{user}:{password}@{host}"))


def _unset(value: str | None) -> bool:
    return value in (None, "", EXAMPLE_CREDENTIAL_VALUE)


def _database_urls(current: dict[str, str], password: str) -> dict[str, str]:
    """Point ALEMBIC_DATABASE_URL at the superuser and DATABASE_URL at the platform login."""
    urls = {}
    alembic = current.get("ALEMBIC_DATABASE_URL", "")
    if urlparse(alembic).password == EXAMPLE_CREDENTIAL_VALUE:
        urls["ALEMBIC_DATABASE_URL"] = _with_credentials(
            alembic, urlparse(alembic).username or "", password
        )
    platform = current.get("DATABASE_URL", "")
    parsed = urlparse(platform)
    superuser = current.get("POSTGRES_USER") or "platform"
    if platform and (_unset(parsed.password) or parsed.username in (None, "", superuser)):
        urls["DATABASE_URL"] = _with_credentials(platform, PLATFORM_LOGIN, _database_password())
    return urls


def _object_store_login(tenant: str, current: dict[str, str | None]) -> dict[str, str]:
    """Return the tenant's MinIO login settings the file lacks, one user for both buckets."""
    held = [current.get(name) for name in OBJECT_STORE_SECRET_KEYS]
    secret = next((value for value in held if not _unset(value)), None) or secrets.token_hex(24)
    login = {name: f"tenant-{tenant}" for name in OBJECT_STORE_ACCESS_KEYS}
    login.update(dict.fromkeys(OBJECT_STORE_SECRET_KEYS, secret))
    return {name: value for name, value in login.items() if _unset(current.get(name))}


def _tenant_secrets(tenants: Path) -> dict[Path, list[str]]:
    """Give each tenant settings file the database password and MinIO login it lacks."""
    written = {}
    for path in sorted(tenants.glob("*.env")) if tenants.is_dir() else []:
        if path.name.endswith(".example.env"):
            continue
        current = dotenv_values(path)
        values = _object_store_login(path.name.removesuffix(".env"), current)
        if _unset(current.get("PGPASSWORD")):
            values = {"PGPASSWORD": _database_password(), **values}
        if values:
            set_values(values, path)
            written[path] = list(values)
    return written


def main() -> None:
    path = platform_env_path()
    if not path.is_file():
        raise SystemExit(
            f"{PLATFORM_ENV_FILE} does not exist. Copy {PLATFORM_ENV_FILE}.example to it, then "
            "run this again."
        )
    current = {key: value or "" for key, value in dotenv_values(path).items()}
    generated = {
        name: generate()
        for name, generate in GENERATORS.items()
        if current.get(name, "") in ("", EXAMPLE_CREDENTIAL_VALUE)
    }
    password = generated.get("POSTGRES_PASSWORD") or current["POSTGRES_PASSWORD"]
    urls = _database_urls(current, password)
    if generated or urls:
        set_values({**generated, **urls}, path)
        print(f"Wrote {', '.join([*generated, *urls])} to {PLATFORM_ENV_FILE}.")
    tenants = _tenant_secrets(path.parent / "tenants")
    for tenant, names in tenants.items():
        print(f"Wrote {', '.join(names)} to {TENANTS_DIRECTORY / tenant.name}.")
    if not generated and not urls and not tenants:
        print(f"{PLATFORM_ENV_FILE} and the tenant settings already hold this install's secrets.")
        return
    if "POSTGRES_PASSWORD" in generated:
        print(
            "A Postgres volume keeps the password it was created with, so recreate an existing "
            "local Postgres volume before the stack starts."
        )
    if "DATABASE_URL" in urls or tenants:
        print(
            "Run `inv db-migrate` so the database and MinIO hold the logins of the new passwords."
        )
    print("Restart the local stack so every service reads the new values.")


if __name__ == "__main__":
    main()
