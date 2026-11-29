"""Helpers the host tasks share, which the task modules import from here."""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Mapping

from invoke import Exit

HOST_PYTHON = shlex.quote(sys.executable)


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
