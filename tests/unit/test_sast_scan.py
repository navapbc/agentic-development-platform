"""Tests for the SAST gate's report parsing and register matching."""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from scripts import sast_scan
from scripts.docker_api import Completed, Mount
from scripts.sast_scan import Accepted, Finding
from services.integration.credentials import ConfigError


def _finding(**overrides: object) -> Finding:
    values: dict = {
        "tool": "bandit",
        "rule": "B105",
        "path": "pkg/mod.py",
        "line": 3,
        "match": 'PASS = "pass"',
        "severity": "LOW/MEDIUM",
        "message": "Possible hardcoded password",
    }
    values.update(overrides)
    return Finding(**values)


def _accepted(**overrides: object) -> Accepted:
    values: dict = {
        "tool": "bandit",
        "rule": "B105",
        "path": "pkg/mod.py",
        "match": 'PASS = "pass"',
        "justification": "An outcome name, not a credential.",
    }
    values.update(overrides)
    return Accepted(**values)


def test_a_registered_finding_passes_even_after_its_line_moves():
    result = sast_scan.evaluate([_finding(line=40)], [_accepted()])

    assert result.ok


def test_an_unregistered_finding_fails_the_gate():
    result = sast_scan.evaluate([_finding(rule="B603")], [])

    assert not result.ok
    assert [finding.rule for finding in result.unaccepted] == ["B603"]


def test_a_changed_line_is_no_longer_accepted():
    result = sast_scan.evaluate([_finding(match='PASS = "passed"')], [_accepted()])

    assert result.unaccepted
    assert result.stale


def test_a_register_entry_without_a_finding_is_stale():
    result = sast_scan.evaluate([], [_accepted()])

    assert not result.ok
    assert result.stale == [_accepted()]


def test_load_register_rejects_an_entry_without_a_justification(tmp_path: Path):
    register = tmp_path / "register.yaml"
    register.write_text(
        "- tool: bandit\n  rule: B105\n  path: a.py\n  match: x\n  justification: ' '\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="empty justification"):
        sast_scan.load_register(register)


def test_load_register_rejects_an_entry_missing_a_field(tmp_path: Path):
    register = tmp_path / "register.yaml"
    register.write_text("- tool: bandit\n  rule: B105\n", encoding="utf-8")

    with pytest.raises(ValueError, match="missing"):
        sast_scan.load_register(register)


def test_the_committed_register_loads_and_justifies_every_entry():
    entries = sast_scan.load_register()

    assert entries
    assert all(entry.justification for entry in entries)
    sast_scan.load_dependency_exceptions()


def _exception(**overrides: object) -> sast_scan.DependencyException:
    values: dict = {
        "advisory": "CVE-2026-1",
        "package": "pillow",
        "version": "13.0.0",
        "reason": "No release holds the fix.",
        "created": date(2026, 12, 22),
        "expires": date(2026, 12, 29),
        "requester": "copilot",
        "approver": "joerobinson-nava",
    }
    values.update(overrides)
    return sast_scan.DependencyException(**values)


def _advisory(**overrides: object) -> Finding:
    values: dict = {
        "tool": "pip-audit",
        "rule": "CVE-2026-1",
        "path": "pillow",
        "line": 0,
        "match": "pillow==13.0.0",
        "severity": "",
        "message": "fixed in no release",
    }
    values.update(overrides)
    return Finding(**values)


def test_a_dependency_exception_accepts_its_advisory_through_its_expiry_day():
    result = sast_scan.evaluate([_advisory()], [], [_exception()], today=date(2026, 12, 29))

    assert result.ok
    assert result.excepted == [(_advisory(), _exception())]


@pytest.mark.parametrize(
    ("today", "reason"),
    [
        (date(2026, 12, 30), "expired on 2026-12-29"),
        (date(2026, 12, 21), "is created on 2026-12-22, after 2026-12-21"),
    ],
)
def test_a_dependency_exception_outside_its_dates_fails_the_gate_and_accepts_nothing(
    today: date, reason: str
):
    result = sast_scan.evaluate([_advisory()], [], [_exception()], today=today)

    assert not result.ok
    assert result.unaccepted == [_advisory()]
    assert result.refused_exceptions == [(_exception(), reason)]


def test_an_expired_dependency_exception_fails_the_gate_without_a_finding():
    result = sast_scan.evaluate([], [], [_exception()], today=date(2026, 12, 30))

    assert not result.ok
    assert result.refused_exceptions == [(_exception(), "expired on 2026-12-29")]


def test_a_dependency_exception_that_matches_no_finding_fails_the_gate():
    result = sast_scan.evaluate([], [], [_exception()], today=date(2026, 12, 23))

    assert not result.ok
    assert result.stale_exceptions == [_exception()]


def test_a_dependency_exception_does_not_accept_another_locked_version():
    result = sast_scan.evaluate(
        [_advisory(match="pillow==13.0.1")], [], [_exception()], today=date(2026, 12, 23)
    )

    assert not result.ok
    assert result.unaccepted
    assert result.stale_exceptions == [_exception()]


def test_a_dependency_exception_does_not_accept_an_advisory_with_a_fixed_release():
    fixed = _advisory(message="fixed in 13.0.1")

    result = sast_scan.evaluate([fixed], [], [_exception()], today=date(2026, 12, 23))

    assert not result.ok
    assert result.unaccepted == [fixed]
    assert result.refused_exceptions == [(_exception(), "names an advisory fixed in 13.0.1")]


def test_parse_pip_audit_marks_an_advisory_without_a_fixed_release():
    payload = {
        "dependencies": [
            {
                "name": "pillow",
                "version": "13.0.0",
                "vulns": [{"id": "CVE-2026-1", "fix_versions": []}],
            }
        ]
    }

    assert sast_scan.parse_pip_audit(payload)[0].message == sast_scan.NO_FIXED_RELEASE


_EXCEPTION_ENTRY = (
    "- advisory: {advisory}\n  package: pillow\n  version: 13.0.0\n  reason: r\n"
    "  created: {created}\n  expires: {expires}\n  requester: a\n  approver: b\n"
)


def _exceptions_file(tmp_path: Path, *entries: dict[str, str]) -> Path:
    path = tmp_path / "dependency-exceptions.yaml"
    defaults = {"advisory": "CVE-2026-1", "created": "2026-12-22", "expires": "2026-12-29"}
    path.write_text(
        "".join(_EXCEPTION_ENTRY.format(**{**defaults, **entry}) for entry in entries),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"created": "2026-12-01", "expires": "2027-01-31"}, "days after it was created"),
        ({"created": "2026-12-22", "expires": "2026-12-21"}, "before it was created"),
        ({"created": "22 December 2026"}, "created must be a YYYY-MM-DD date"),
    ],
)
def test_load_dependency_exceptions_refuses_dates_outside_the_window(
    tmp_path: Path, entry: dict[str, str], message: str
):
    with pytest.raises(ConfigError, match=message):
        sast_scan.load_dependency_exceptions(_exceptions_file(tmp_path, entry))


def test_load_dependency_exceptions_refuses_an_entry_without_an_approver(tmp_path: Path):
    path = tmp_path / "dependency-exceptions.yaml"
    path.write_text(
        "- advisory: CVE-2026-1\n  package: pillow\n  version: 13.0.0\n  reason: r\n"
        "  created: 2026-12-22\n  expires: 2026-12-29\n  requester: a\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="approver"):
        sast_scan.load_dependency_exceptions(path)


def test_load_dependency_exceptions_refuses_a_second_entry_for_one_advisory(tmp_path: Path):
    with pytest.raises(ValueError, match="a second time"):
        sast_scan.load_dependency_exceptions(_exceptions_file(tmp_path, {}, {}))


def test_load_dependency_exceptions_refuses_a_malicious_package_record(tmp_path: Path):
    with pytest.raises(ValueError, match="malicious package record"):
        sast_scan.load_dependency_exceptions(_exceptions_file(tmp_path, {"advisory": "MAL-2026-1"}))


def test_load_register_refuses_a_pip_audit_entry(tmp_path: Path):
    register = tmp_path / "register.yaml"
    register.write_text(
        "- tool: pip-audit\n  rule: CVE-2026-1\n  path: pillow\n  match: pillow==13.0.0\n"
        "  justification: No release holds the fix.\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="only security/dependency-exceptions.yaml accepts"):
        sast_scan.load_register(register)


def test_parse_bandit_reads_the_source_line_from_the_staged_tree(tmp_path: Path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text('import os\n\nPASS =   "pass"\n', encoding="utf-8")
    payload = {
        "results": [
            {
                "filename": str(tmp_path / "pkg" / "mod.py"),
                "line_number": 3,
                "test_id": "B105",
                "issue_severity": "LOW",
                "issue_confidence": "MEDIUM",
                "issue_text": "Possible hardcoded password: 'pass'",
            }
        ]
    }

    [finding] = sast_scan.parse_bandit(payload, tmp_path)

    assert finding.path == "pkg/mod.py"
    assert finding.match == 'PASS = "pass"'
    assert finding.severity == "LOW/MEDIUM"


def test_parse_semgrep_maps_container_paths_back_to_the_tree(tmp_path: Path):
    (tmp_path / "ci.yml").write_text("steps:\n  - uses: actions/checkout@v7\n", encoding="utf-8")
    payload = {
        "results": [
            {
                "check_id": "yaml.github-actions.mutable-action-tag",
                "path": "/src/ci.yml",
                "start": {"line": 2},
                "extra": {"severity": "WARNING", "message": "Pin the action to a commit SHA."},
            }
        ]
    }

    [finding] = sast_scan.parse_semgrep(payload, tmp_path)

    assert finding.path == "ci.yml"
    assert finding.match == "- uses: actions/checkout@v7"


def test_parse_trivy_keeps_only_failed_misconfigurations(tmp_path: Path):
    payload = {
        "Results": [
            {
                "Target": "docker/Dockerfile",
                "Misconfigurations": [
                    {
                        "ID": "DS-0026",
                        "Status": "FAIL",
                        "Severity": "LOW",
                        "Title": "No HEALTHCHECK",
                    },
                    {"ID": "DS-0002", "Status": "PASS", "Severity": "HIGH", "Title": "Root user"},
                ],
            }
        ]
    }

    findings = sast_scan.parse_trivy(payload, tmp_path)

    assert [(finding.rule, finding.line, finding.match) for finding in findings] == [
        ("DS-0026", 0, "")
    ]


def test_parse_gitleaks_never_records_the_matched_secret(tmp_path: Path):
    (tmp_path / "t.py").write_text("token = 'value-that-looks-secret'\n", encoding="utf-8")
    leak = {"File": "/src/t.py", "StartLine": 1, "RuleID": "generic-api-key", "Commit": "abc"}

    [tree] = sast_scan.parse_gitleaks([leak], tmp_path, history=False)
    [history] = sast_scan.parse_gitleaks([{**leak, "File": "t.py"}], tmp_path, history=True)

    assert tree.match.startswith("sha256:")
    assert "value-that-looks-secret" not in tree.match
    assert history.tool == "gitleaks-history"
    assert history.match == "abc:t.py:generic-api-key:1"


def test_parse_pip_audit_reports_each_vulnerability():
    payload = {
        "dependencies": [
            {
                "name": "urllib3",
                "version": "2.7.0",
                "vulns": [{"id": "GHSA-1", "fix_versions": ["2.8.0"]}],
            },
            {"name": "httpx", "version": "0.28.1", "vulns": []},
        ]
    }

    [finding] = sast_scan.parse_pip_audit(payload)

    assert (finding.path, finding.rule, finding.match) == ("urllib3", "GHSA-1", "urllib3==2.7.0")
    assert finding.message == "fixed in 2.8.0"


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return sast_scan.process.CompletedProcess(["tool"], returncode, stdout, stderr)


def test_a_scanner_that_prints_no_report_fails_with_its_stderr():
    with pytest.raises(
        sast_scan.ScannerFailed, match="pip-audit exited 1 and printed no report: OSV"
    ):
        sast_scan._json(_completed(1, "", "OSV unreachable"), "pip-audit", (0, 1))


def test_pip_audit_runs_again_when_the_first_run_prints_no_report(monkeypatch, tmp_path):
    runs = iter([_completed(1, "", "OSV unreachable"), _completed(0, '{"dependencies": []}')])
    monkeypatch.setattr(sast_scan.process, "run", lambda *args, **kwargs: next(runs))

    assert sast_scan._pip_audit(tmp_path / "requirements.txt") == {"dependencies": []}


def test_pip_audit_fails_after_its_second_empty_run(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sast_scan.process, "run", lambda *args, **kwargs: _completed(1, "", "OSV unreachable")
    )

    with pytest.raises(sast_scan.ScannerFailed, match="printed no report"):
        sast_scan._pip_audit(tmp_path / "requirements.txt")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(cwd: Path, message: str) -> None:
    _git(
        cwd,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        message,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(
        root,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "a",
    )
    return root


def test_head_commit_ignores_refs_outside_the_checked_out_history(repo: Path):
    head = _git(repo, "rev-parse", "HEAD")
    _git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "b",
    )
    _git(repo, "update-ref", "refs/agents/checkpoint", "HEAD")
    _git(repo, "reset", "-q", "--hard", head)

    assert sast_scan.head_commit(repo) == head


def test_history_mounts_add_the_shared_git_directory_for_a_linked_worktree(repo: Path):
    assert sast_scan.history_mounts(repo) == [Mount(str(repo), str(repo), read_only=True)]

    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked))
    common = repo / ".git"

    assert sast_scan.history_mounts(linked) == [
        Mount(str(linked), str(linked), read_only=True),
        Mount(str(common), str(common), read_only=True),
    ]


def test_a_scanner_container_exit_reaches_the_gate_as_its_return_code(monkeypatch):
    runs = []

    class FakeDocker:
        def __init__(self, timeout: float) -> None:
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def run(self, image, command, *, env=None, mounts=()):
            runs.append((self.timeout, image, list(command), env, list(mounts)))
            return Completed(2, "", "scanner broke")

    monkeypatch.setattr(sast_scan, "Docker", FakeDocker)
    source = Mount("/stage", "/src", read_only=True)

    result = sast_scan._docker("scanner:1", ["scan", "/src"], [source], {"A": "1"})

    assert runs == [
        (
            sast_scan.process.LONG_COMMAND_TIMEOUT_SECONDS,
            "scanner:1",
            ["scan", "/src"],
            {"A": "1"},
            [source],
        )
    ]
    with pytest.raises(RuntimeError, match="scanner exited 2: scanner broke"):
        sast_scan._json(result, "scanner", (0,))


_NOW = datetime(2026, 10, 22, tzinfo=UTC)


def _locked(name: str, uploaded: str, *, registry: bool = True) -> dict:
    source = {"registry": "https://pypi.org/simple"} if registry else {"editable": "."}
    return {
        "name": name,
        "version": "1.0",
        "source": source,
        "sdist": {"url": f"https://files.example/{name}-1.0.tar.gz", "upload-time": uploaded},
        "wheels": [
            {
                "url": f"https://files.example/{name}-1.0-py3-none-any.whl",
                "upload-time": "2026-10-21T00:00:00Z",
            }
        ],
    }


def test_fresh_releases_lists_only_registry_releases_inside_the_window():
    lock = {
        "package": [
            _locked("young", "2026-10-20T00:00:00Z"),
            _locked("old", "2026-10-01T00:00:00Z"),
            _locked("local", "2026-10-21T00:00:00Z", registry=False),
        ]
    }

    fresh = sast_scan.fresh_releases(lock, _NOW)

    assert fresh == [("young", "1.0", "2026-10-20T00:00:00Z", "young-1.0.tar.gz")]


def test_fresh_releases_dates_a_release_by_its_first_uploaded_file():
    lock = {"package": [_locked("backfilled", "2026-09-01T00:00:00Z")]}

    assert sast_scan.fresh_releases(lock, _NOW) == []


def test_fresh_release_report_never_fails_and_records_attestation(tmp_path: Path):
    lock = tmp_path / "uv.lock"
    lock.write_text(
        'version = 1\n\n[[package]]\nname = "young"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'sdist = { url = "https://files.example/young-1.0.tar.gz", '
        'upload-time = "2026-10-20T00:00:00Z" }\n',
        encoding="utf-8",
    )
    calls: list[tuple[str, str, str]] = []

    def attestation(name: str, version: str, filename: str) -> str:
        calls.append((name, version, filename))
        return "unattested"

    [release] = sast_scan.fresh_release_report(lock, now=_NOW, attestation=attestation)

    assert calls == [("young", "1.0", "young-1.0.tar.gz")]
    assert (release.name, release.age_days, release.attestation) == ("young", 2.0, "unattested")


def test_pypi_attestation_reads_the_publisher():
    def handler(request: httpx.Request) -> httpx.Response:
        if "unsigned" in request.url.path:
            return httpx.Response(404)
        bundle = {"publisher": {"repository": "org/project", "workflow": "release.yml"}}
        return httpx.Response(200, json={"attestation_bundles": [bundle]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        signed = sast_scan.pypi_attestation(client, "signed", "1.0", "signed-1.0.tar.gz")
        unsigned = sast_scan.pypi_attestation(client, "unsigned", "1.0", "unsigned-1.0.tar.gz")

    assert signed == "attested by org/project release.yml"
    assert unsigned == "unattested"
