"""Helpers the host tasks share, which the task modules import from here."""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Mapping

from invoke import Exit

HOST_PYTHON = shlex.quote(sys.executable)
_BUNDLE_SETTINGS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "AWS_CA_BUNDLE")


def trust_local_ca() -> None:
    """Have this process and every command it runs verify the local services against the local CA.

    The host bundle holds the roots the shell trusted beside the CA, so it replaces the shell's
    bundle settings, and the shell's SSL_CERT_FILE is kept for the next `scripts.local_tls issue`.
    The shell's database and Temporal settings are left as they are.
    """
    from scripts.local_tls import SYSTEM_ROOTS_SETTING, host_environment

    environment = host_environment()
    if not environment:
        return
    if os.environ.get("SSL_CERT_FILE") != environment["SSL_CERT_FILE"]:
        os.environ.setdefault(SYSTEM_ROOTS_SETTING, os.environ.get("SSL_CERT_FILE", ""))
    for key, value in environment.items():
        if key in _BUNDLE_SETTINGS:
            os.environ[key] = value
        else:
            os.environ.setdefault(key, value)


def _tenant(requested: str = "") -> str:
    """Return the tenant a host task acts on, the one --tenant names or else the one local tenant.

    With two or more local tenants, a task without --tenant is refused.
    """
    from scripts.local_tenants import TenantLayoutError, select_tenant

    try:
        return select_tenant(requested)
    except TenantLayoutError as exc:
        raise Exit(str(exc)) from exc


_AWS_CREDENTIAL_VARIABLES = ("AWS_ACCESS_KEY_ID", "AWS_WEB_IDENTITY_TOKEN_FILE")


def _aws_env(settings) -> dict[str, str]:
    """Sign with the configured profile, unless the environment already holds credentials.

    A CI job receives role credentials in the environment, and naming a profile the runner
    does not define would make the SDK refuse to start.
    """
    env = {"AWS_REGION": settings.aws_region}
    if not any(os.environ.get(name) for name in _AWS_CREDENTIAL_VARIABLES):
        env["AWS_PROFILE"] = settings.aws_profile
    return env


def _optional_flags(pairs: Mapping[str, str]) -> str:
    return "".join(f" --{name} {shlex.quote(value)}" for name, value in pairs.items() if value)


def _on_host(command: str) -> str:
    """Point a ``python ...`` command at the interpreter running invoke."""
    if command == "python" or command.startswith("python "):
        return HOST_PYTHON + command[len("python") :]
    return command


def _tenant_env(requested: str = "") -> dict[str, str]:
    """Return the TENANT that makes a host command load the tenant's settings file.

    The command reads config/local/platform.env and then config/local/tenants/<tenant>.env.
    """
    return {"TENANT": _tenant(requested)}


_TENANT_HELP = "Tenant to act for. It may be omitted only when one local tenant exists."
_CONTEXT_HELP = "kubectl context of the worker's cluster (empty uses K8S_CONTEXT)."


def _run_scripted(c, command: str, *, local: bool, tenant: str = "", context: str = "") -> None:
    """Run a python -m command in the tenant's activity worker, or on the host with local=True.

    The host command runs with TENANT set to the tenant, so it reads the tenant's settings file.
    A context selects the kubectl context of the worker's cluster in place of K8S_CONTEXT.
    """
    env = _tenant_env(tenant)
    if local:
        c.run(_on_host(command), pty=True, env=env)
        return
    from scripts.config import get_settings
    from scripts.k8s_cluster import exec_argv
    from scripts.operator_identity import OPERATOR_ENV, local_operator

    update = {"tenant": env["TENANT"]}
    if context:
        update["k8s_context"] = context
    settings = get_settings().model_copy(update=update)
    # The entrypoint exports TEMPORAL_TLS_CA and the other mounted secrets, which a kubectl exec
    # process does not inherit from the worker.
    argv = [
        "env",
        f"{OPERATOR_ENV}={local_operator()}",
        "platform-entrypoint",
        *shlex.split(command),
    ]
    c.run(shlex.join(exec_argv(settings, argv, tty=False)), pty=True)
