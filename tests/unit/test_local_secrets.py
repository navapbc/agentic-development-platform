"""Each install generates its own local platform secrets into the local platform settings."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import pytest
import scripts.env_file
from dotenv import dotenv_values
from scripts import local_secrets

GENERATED = (
    "POSTGRES_PASSWORD",
    "LITELLM_MASTER_KEY",
    "MODEL_KEY_DERIVATION_SECRET",
    "LOCAL_IDENTITY_ISSUER_KEY",
    "SLACK_PLATFORM_ACTION_KEY",
)
EXAMPLE = (
    "LOG_LEVEL=INFO\n"
    "POSTGRES_PASSWORD=change-me-locally\n"
    "DATABASE_URL=postgresql+asyncpg://platform_app:change-me-locally@postgres:5432/agent_platform\n"
    "ALEMBIC_DATABASE_URL=postgresql+psycopg://platform:change-me-locally@postgres:5432/agent_platform\n"
    "LITELLM_MASTER_KEY=change-me-locally\n"
    "MODEL_KEY_DERIVATION_SECRET=change-me-locally\n"
    "LOCAL_IDENTITY_ISSUER_KEY=change-me-locally\n"
    "SLACK_PLATFORM_ACTION_KEY=change-me-locally\n"
    "SANDBOX_TRANSFER_SECRET_KEY=change-me-locally\n"
)


def _install(root: Path, monkeypatch, body: str = EXAMPLE) -> Path:
    env = root / "config" / "local" / "platform.env"
    env.parent.mkdir(parents=True)
    env.write_text(body, encoding="utf-8")
    monkeypatch.setattr(scripts.env_file, "CHECKOUT_ROOT", root)
    return env


def _values(env: Path) -> dict[str, str]:
    return {key: value or "" for key, value in dotenv_values(env).items()}


def test_an_install_replaces_each_example_secret_with_its_own_value(tmp_path, monkeypatch):
    first = _install(tmp_path / "first", monkeypatch)
    local_secrets.main()
    second = _install(tmp_path / "second", monkeypatch)
    local_secrets.main()

    values, other = _values(first), _values(second)
    assert all(values[name] not in ("", "change-me-locally") for name in GENERATED)
    assert all(values[name] != other[name] for name in GENERATED)
    assert values["LITELLM_MASTER_KEY"].startswith("sk-")
    assert urlparse(values["ALEMBIC_DATABASE_URL"]).password == values["POSTGRES_PASSWORD"]
    assert values["SANDBOX_TRANSFER_SECRET_KEY"] == "change-me-locally"
    assert values["LOG_LEVEL"] == "INFO"


def test_a_second_run_keeps_the_values_the_install_generated(tmp_path, monkeypatch):
    env = _install(tmp_path, monkeypatch)
    local_secrets.main()
    generated = _values(env)

    local_secrets.main()

    assert _values(env) == generated


def test_an_install_without_platform_settings_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(scripts.env_file, "CHECKOUT_ROOT", tmp_path)

    with pytest.raises(SystemExit, match="platform.env.example"):
        local_secrets.main()


def test_platform_processes_connect_as_a_platform_login_with_its_own_password(
    tmp_path, monkeypatch
):
    env = _install(tmp_path, monkeypatch)
    local_secrets.main()

    values = _values(env)
    platform = urlparse(values["DATABASE_URL"])
    assert platform.username == "platform_app"
    assert platform.password not in ("change-me-locally", values["POSTGRES_PASSWORD"])
    assert urlparse(values["ALEMBIC_DATABASE_URL"]).username == "platform"


def test_an_install_whose_platform_processes_connect_as_the_superuser_moves_them_off_it(
    tmp_path, monkeypatch
):
    body = (
        "POSTGRES_PASSWORD=generated\n"
        "DATABASE_URL=postgresql+asyncpg://platform:generated@postgres:5432/agent_platform\n"
    )
    env = _install(tmp_path, monkeypatch, body)

    local_secrets.main()

    values = _values(env)
    assert values["POSTGRES_PASSWORD"] == "generated"
    assert urlparse(values["DATABASE_URL"]).username == "platform_app"
    assert urlparse(values["DATABASE_URL"]).password != "generated"


def test_each_tenant_gets_a_database_password_of_its_own(tmp_path, monkeypatch):
    env = _install(tmp_path, monkeypatch)
    tenants = env.parent / "tenants"
    tenants.mkdir()
    (tenants / "adp.env").write_text("PGPASSWORD=change-me-locally\nTICKET_BACKEND=rebar\n")
    (tenants / "beta.env").write_text("TICKET_BACKEND=rebar\n")
    (tenants / "tenant.example.env").write_text("PGPASSWORD=change-me-locally\n")

    local_secrets.main()
    generated = {name: _values(tenants / f"{name}.env") for name in ("adp", "beta")}
    local_secrets.main()

    passwords = {name: values["PGPASSWORD"] for name, values in generated.items()}
    assert len(set(passwords.values())) == 2
    assert "change-me-locally" not in passwords.values()
    assert _values(env)["POSTGRES_PASSWORD"] not in passwords.values()
    assert generated["adp"]["TICKET_BACKEND"] == "rebar"
    assert {name: _values(tenants / f"{name}.env") for name in generated} == generated
    assert _values(tenants / "tenant.example.env")["PGPASSWORD"] == "change-me-locally"


def test_each_tenant_gets_an_object_store_login_of_its_own(tmp_path, monkeypatch):
    env = _install(tmp_path, monkeypatch)
    tenants = env.parent / "tenants"
    tenants.mkdir()
    (tenants / "adp.env").write_text(
        "EVIDENCE_OBJECT_STORE_SECRET_KEY=change-me-locally\nSANDBOX_TRANSFER_SECRET_KEY=\n"
    )
    (tenants / "beta.env").write_text("PGPASSWORD=beta-password\n")
    (tenants / "tenant.example.env").write_text("SANDBOX_TRANSFER_SECRET_KEY=change-me-locally\n")

    local_secrets.main()
    generated = {name: _values(tenants / f"{name}.env") for name in ("adp", "beta")}
    local_secrets.main()

    for name, values in generated.items():
        assert values["EVIDENCE_OBJECT_STORE_ACCESS_KEY"] == f"tenant-{name}"
        assert values["SANDBOX_TRANSFER_ACCESS_KEY"] == f"tenant-{name}"
        assert values["EVIDENCE_OBJECT_STORE_SECRET_KEY"] == values["SANDBOX_TRANSFER_SECRET_KEY"]
        assert values["SANDBOX_TRANSFER_SECRET_KEY"] not in ("", "change-me-locally")
    secrets = {name: values["SANDBOX_TRANSFER_SECRET_KEY"] for name, values in generated.items()}
    assert secrets["adp"] != secrets["beta"]
    assert generated["beta"]["PGPASSWORD"] == "beta-password"
    assert {name: _values(tenants / f"{name}.env") for name in generated} == generated
    assert _values(tenants / "tenant.example.env") == {
        "SANDBOX_TRANSFER_SECRET_KEY": "change-me-locally"
    }


def test_a_tenant_keeps_the_object_store_secret_it_already_holds(tmp_path, monkeypatch):
    env = _install(tmp_path, monkeypatch)
    tenants = env.parent / "tenants"
    tenants.mkdir()
    (tenants / "adp.env").write_text("SANDBOX_TRANSFER_SECRET_KEY=adp-held-secret\n")

    local_secrets.main()

    values = _values(tenants / "adp.env")
    assert values["SANDBOX_TRANSFER_SECRET_KEY"] == "adp-held-secret"
    assert values["EVIDENCE_OBJECT_STORE_SECRET_KEY"] == "adp-held-secret"
