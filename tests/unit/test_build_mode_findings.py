"""A refused build-mode build lists the findings of the pinned release that the build would fix."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import base_versions, build_mode_findings
from scripts.build_mode_findings import Comparison, compare, render
from scripts.image_scan import Finding

UPSTREAM = base_versions.load()["LANGFUSE_WEB_UPSTREAM_IMAGE"]
COMMAND = "inv image-mode-findings --component langfuse-web --arch arm64"
PATHS = ("/usr/local/lib/node_modules/prisma", "/usr/bin/migrate", "/app")


def test_the_build_fixes_the_release_findings_its_inputs_do_not_carry_highest_first():
    release = [
        Finding("CVE-3", "medium", ("/app/node_modules/a 1.0 fixed in 1.1",)),
        Finding("CVE-1", "critical", ("/app/node_modules/b 2.0 fixed in 2.1",)),
        Finding("CVE-1", "critical", ("/usr/bin/migrate 4.19.0 fixed in 4.19.1",)),
        Finding("CVE-2", "high", ("/app/node_modules/c 3.0 fixed in 3.1",)),
        Finding("CVE-4", "low"),
        Finding("DOCKERFILE-1", "info"),
    ]
    build = [Finding("CVE-2", "high"), Finding("CVE-9", "critical")]

    comparison = compare(release, build)

    assert [(f.id, f.severity) for f in comparison.fixed] == [
        ("CVE-1", "critical"),
        ("CVE-3", "medium"),
        ("CVE-4", "low"),
    ]
    assert comparison.fixed[0].affects == (
        "/app/node_modules/b 2.0 fixed in 2.1",
        "/usr/bin/migrate 4.19.0 fixed in 4.19.1",
    )
    assert comparison.shared == 1
    assert render("langfuse-web", "arm64", comparison) == [
        "Release findings the build fixes (langfuse-web, linux/arm64):",
        "  CVE-1 (critical)",
        "      /app/node_modules/b 2.0 fixed in 2.1",
        "      /usr/bin/migrate 4.19.0 fixed in 4.19.1",
        "  CVE-3 (medium)",
        "      /app/node_modules/a 1.0 fixed in 1.1",
        "  CVE-4 (low)",
        "  The release and the build inputs both carry 1 finding(s).",
    ]


def test_a_release_whose_findings_the_build_inputs_all_carry_says_the_build_removes_none():
    comparison = compare([Finding("CVE-2", "high")], [Finding("CVE-2", "high")])

    assert render("langfuse-web", "arm64", comparison)[1:] == [
        "  The release carries no finding the build removes.",
        "  The release and the build inputs both carry 1 finding(s).",
    ]


class _NoCredentials:
    def get_credentials(self):
        return None


def test_without_aws_credentials_the_findings_are_unknown_and_the_command_is_named(capsys):
    def run(command, **_):
        pytest.fail(f"ran {command}")

    lines = build_mode_findings.section("langfuse-web", "arm64", session=_NoCredentials(), run=run)

    assert lines == [
        "Release findings the build fixes (langfuse-web, linux/arm64): unknown",
        "  Reason: no AWS credentials are available for the Inspector Scan API.",
        f"  Command: {COMMAND}",
    ]
    assert "takes several minutes" in capsys.readouterr().out


class _Scanner:
    """The SBOM generator and Scan API, answering each exported directory with its findings."""

    def __init__(self, findings: dict[str, list[Finding]]) -> None:
        self.by_directory = findings
        self.scanned: list[str] = []

    def directory_sbom(self, path: Path) -> dict:
        self.scanned.append(path.name)
        return {"directory": path.name}

    def findings(self, sbom: dict) -> list[Finding]:
        return self.by_directory[sbom["directory"]]


class _Base:
    def __init__(self, arch, run) -> None:
        pass

    def build_args(self, context, dockerfile):
        return {"AL2023_IMAGE": "agentic-dev-platform-al2023-base:test"}


def _exports(builds: list[list[str]], fail: str = ""):
    """Record each docker build, failing the one whose output path ends in `fail`."""

    def run(command, **options):
        if command[0] == "git":
            return subprocess.run(command, capture_output=True, check=True)
        builds.append(command)
        destination = command[command.index("--output") + 1]
        if fail and destination.endswith(fail):
            options["stdout"].write("ERROR: failed to solve: not found\n")
            raise subprocess.CalledProcessError(1, command)
        if destination.endswith("/release/artifacts"):
            dockerfile = Path(command[command.index("--file") + 1]).read_text(encoding="utf-8")
            builds.append(dockerfile.splitlines())
        return subprocess.CompletedProcess(command, 0, b"", b"")

    return run


def test_the_release_artifacts_and_the_build_inputs_are_exported_and_compared(monkeypatch):
    from scripts import al2023_base

    monkeypatch.setattr(al2023_base, "Base", _Base)
    builds: list[list[str]] = []
    scanner = _Scanner(
        {
            "artifacts": [Finding("CVE-1", "high", ("/scan/app/node_modules/next 16.4.6",))],
            "build": [],
        }
    )

    comparison = build_mode_findings.compare_modes(
        "langfuse-web", "arm64", run=_exports(builds), scanner=scanner
    )

    assert comparison == Comparison((Finding("CVE-1", "high"),), 0)
    assert comparison.fixed[0].affects == ("/app/node_modules/next 16.4.6",)
    assert scanner.scanned == ["artifacts", "build"]
    release, export, build = builds
    assert release[release.index("--platform") + 1] == "linux/arm64"
    assert export == [
        f"FROM {UPSTREAM} AS upstream",
        "FROM scratch",
        *(f"COPY --from=upstream {path} {path}" for path in PATHS),
    ]
    assert build[build.index("--target") + 1] == "langfuse-web-build-inputs"
    assert "AL2023_IMAGE=agentic-dev-platform-al2023-base:test" in build
    assert build[build.index("--output") + 1].startswith("type=local,dest=")


def test_a_failed_export_leaves_the_findings_unknown_with_the_build_error(monkeypatch):
    from scripts import al2023_base

    monkeypatch.setattr(al2023_base, "Base", _Base)
    scanner = _Scanner({"artifacts": [], "build": []})

    lines = build_mode_findings.section(
        "langfuse-web", "arm64", run=_exports([], fail="/build"), scanner=scanner
    )

    assert lines == [
        "Release findings the build fixes (langfuse-web, linux/arm64): unknown",
        "  Reason: the build of the langfuse-web-build-inputs stage failed "
        "(ERROR: failed to solve: not found).",
        f"  Command: {COMMAND}",
    ]
