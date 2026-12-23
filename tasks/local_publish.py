"""Publish the platform images for one local tag from a workstation, on demand or daily."""

from __future__ import annotations

import shlex

from invoke import task

from tasks._host import HOST_PYTHON


@task(
    help={
        "ref": "A local tag to publish.",
        "ref_pattern": "Publish the newest local tag matching this pattern (default v*).",
        "arch": "Image architecture, the host's by default.",
    }
)
def local_publish(c, ref="", ref_pattern="v*", arch=""):
    """Publish and report one local tag from a temporary worktree, as the publish workflow does."""
    flags = f" --ref-pattern {shlex.quote(ref_pattern)}"
    flags += f" --ref {shlex.quote(ref)}" if ref else ""
    flags += f" --arch {shlex.quote(arch)}" if arch else ""
    c.run(f"{HOST_PYTHON} -m scripts.local_publish run{flags}", pty=True)


@task(
    help={
        "ref_pattern": "Publish the newest local tag matching this pattern (default v*).",
        "hour": "Hour of the daily run, 0 to 23, 6 by default.",
    }
)
def local_publish_install(c, ref_pattern="v*", hour=6):
    """Install a macOS launchd agent that runs inv local-publish once a day."""
    c.run(
        f"{HOST_PYTHON} -m scripts.local_publish install --ref-pattern "
        f"{shlex.quote(ref_pattern)} --hour {int(hour)}"
    )


@task(
    help={
        "max_age_hours": "Exit 1 when the newest report is older than this many hours, 0 to skip.",
    }
)
def local_publish_status(c, max_age_hours=0):
    """Print whether the daily local publish runs and how old its newest report is."""
    c.run(
        f"{HOST_PYTHON} -m scripts.local_publish status --max-age-hours {int(max_age_hours)}",
        warn=True,
    )


@task
def local_publish_uninstall(c):
    """Unload and remove the launchd agent that runs inv local-publish."""
    c.run(f"{HOST_PYTHON} -m scripts.local_publish uninstall")
