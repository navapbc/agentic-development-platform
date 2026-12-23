"""Resolve the account that runs an operator command."""

from __future__ import annotations

OPERATOR_ENV = "ADP_OPERATOR"


def local_operator() -> str:
    """Return the operator a command's audit events name, the OS account that runs it.

    Inside the platform image the OS account is always the image user, so a command the host
    runs there through kubectl exec names the host account in ADP_OPERATOR. The name is
    asserted by the caller, and the Kubernetes audit log records the authenticated principal of
    the exec. On the host the variable is ignored, so the environment cannot rename the actor.
    """
    import os

    from scripts.config import _in_platform_image

    named = os.environ.get(OPERATOR_ENV, "").strip()
    if named and _in_platform_image():
        return named
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001
        import getpass

        return getpass.getuser()
