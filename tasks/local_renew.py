"""Keep a static-key AWS session and the Bedrock tunnel alive on a workstation."""

from __future__ import annotations

from invoke import task

from tasks._host import HOST_PYTHON


@task(
    help={
        "watch": "Check every interval until stopped, as the launchd agent does.",
        "interval": "Seconds between checks under --watch, 60 by default.",
    }
)
def local_renew(c, watch=False, interval=60):
    """Renew a static-key AWS session near expiry and start the Bedrock tunnel when it stopped."""
    if watch:
        c.run(f"{HOST_PYTHON} -m scripts.local_renew watch --interval {int(interval)}")
    else:
        c.run(f"{HOST_PYTHON} -m scripts.local_renew run")


@task(help={"interval": "Seconds between checks of the agent, 60 by default."})
def local_renew_install(c, interval=60):
    """Install a macOS launchd agent that keeps inv local-renew --watch running."""
    c.run(f"{HOST_PYTHON} -m scripts.local_renew install --interval {int(interval)}")


@task
def local_renew_uninstall(c):
    """Unload and remove the launchd agent that runs inv local-renew --watch."""
    c.run(f"{HOST_PYTHON} -m scripts.local_renew uninstall")
