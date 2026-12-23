"""The scheduled publish run publishes the newest release tag and always checks for updates."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "publish-images.yml"


def _choose(tmp_path: Path, event: str, tags: list[str]) -> dict[str, str]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    [step] = [step for step in jobs["source"]["steps"] if step.get("id") == "ref"]
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(f"'{tag}'" for tag in tags) + "\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    output = tmp_path / "output"
    output.touch()
    environment = {
        **os.environ,
        "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}",
        "EVENT": event,
        "DEFAULT_BRANCH": "main",
        "GITHUB_REF": "refs/tags/v0.3.1",
        "GITHUB_REPOSITORY": "example-org/agentic-development-platform",
        "GITHUB_OUTPUT": str(output),
        "GH_TOKEN": "token",
    }
    subprocess.run(["bash", "-c", step["run"]], env=environment, check=True, capture_output=True)
    pairs = [line.split("=", 1) for line in output.read_text().splitlines()]
    return dict(pairs)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_a_scheduled_run_without_a_release_tag_publishes_nothing_and_checks_the_default_branch(
    tmp_path,
):
    chosen = _choose(tmp_path, "schedule", ["refs/tags/v0.3.0-rc.1"])

    assert chosen == {"ref": "", "check_ref": "refs/heads/main"}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_a_scheduled_run_publishes_and_checks_the_newest_release_tag(tmp_path):
    tags = ["refs/tags/v0.2.11", "refs/tags/v0.10.0", "refs/tags/v0.10.0-rc.1"]

    assert _choose(tmp_path, "schedule", tags) == {
        "ref": "refs/tags/v0.10.0",
        "check_ref": "refs/tags/v0.10.0",
    }


def test_the_report_job_checks_for_updates_whenever_a_check_ref_exists():
    report = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["report"]

    assert "needs.source.outputs.check_ref != ''" in report["if"]
    assert report["steps"][0]["with"]["ref"] == "${{ needs.source.outputs.check_ref }}"
    names = [step.get("name") for step in report["steps"]]
    assert names.index("Review the findings of the published images") < names.index(
        "Write the run report"
    )
