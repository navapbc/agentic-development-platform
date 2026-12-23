"""Run the repository SAST, secret, misconfiguration, and dependency scans as one gate.

Every file scanner reads the same staged copy of the tree, which holds the tracked files and the
untracked files that git does not ignore. A local run and a CI run therefore scan the same file
set, and ignored files such as a developer's settings files never reach a report. The gitleaks
history scan reads the commits reachable from HEAD, and pip-audit reads the dependency set that
`uv.lock` pins.

The gate fails on any finding that `security/sast-accepted.yaml` does not accept, and on any
register entry that no longer matches a finding, so the register cannot outlive the code it
describes. `security/dependency-exceptions.yaml` accepts a pip-audit advisory in one locked
release until an expiry no more than EXCEPTION_WINDOW_DAYS after the entry was created, and the
gate fails on an expired entry and on an entry that matches no finding.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml
from services import process
from services.integration.image_policy import exception_dates

from scripts.config import Settings
from scripts.docker_api import Docker, Mount

ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "security" / "sast-accepted.yaml"
DEPENDENCY_EXCEPTIONS = ROOT / "security" / "dependency-exceptions.yaml"
DEFAULT_OUTPUT = ROOT / ".sast"
LOCK = ROOT / "uv.lock"
FRESH_RELEASE_WINDOW = timedelta(days=7)

SEMGREP_IMAGE: str = Settings.model_fields["semgrep_image"].default
TRIVY_IMAGE: str = Settings.model_fields["trivy_image"].default
GITLEAKS_IMAGE = (
    "ghcr.io/gitleaks/gitleaks:v8.30.1"
    "@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
)
SEMGREP_CONFIGS = (
    "p/default",
    "p/python",
    "p/terraform",
    "p/dockerfile",
    "p/secrets",
    "p/owasp-top-ten",
)
BANDIT_EXCLUDED_DIRS = ("tests",)
TRIVY_CACHE_VOLUME = "agentic-dev-platform-trivy-cache"


@dataclass(frozen=True)
class Finding:
    tool: str
    rule: str
    path: str
    line: int
    match: str
    severity: str
    message: str


@dataclass(frozen=True)
class Accepted:
    tool: str
    rule: str
    path: str
    match: str
    justification: str


@dataclass(frozen=True)
class DependencyException:
    advisory: str
    package: str
    version: str
    reason: str
    created: date
    expires: date
    requester: str
    approver: str

    @property
    def match(self) -> str:
        return f"{self.package}=={self.version}"

    def describe(self) -> str:
        return f"{self.advisory} in {self.match}"

    def accepts(self, finding: Finding) -> bool:
        return (
            finding.tool == "pip-audit"
            and finding.rule == self.advisory
            and normalize(finding.match) == self.match
        )


@dataclass(frozen=True)
class GateResult:
    unaccepted: list[Finding]
    stale: list[Accepted]
    excepted: list[tuple[Finding, DependencyException]] = field(default_factory=list)
    refused_exceptions: list[tuple[DependencyException, str]] = field(default_factory=list)
    stale_exceptions: list[DependencyException] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (
            self.unaccepted or self.stale or self.refused_exceptions or self.stale_exceptions
        )


def normalize(text: str) -> str:
    return " ".join(text.split())


def line_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(normalize(text).encode()).hexdigest()


def source_line(root: Path, path: str, line: int) -> str:
    if line < 1:
        return ""
    try:
        lines = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return normalize(lines[line - 1]) if line <= len(lines) else ""


def relative(path: str, root: Path) -> str:
    candidate = Path(path)
    for base in (root, Path("/src")):
        try:
            return candidate.relative_to(base).as_posix()
        except ValueError:
            continue
    return candidate.as_posix().removeprefix("./")


def stage_tree(destination: Path) -> int:
    listed = process.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    copied = 0
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        source = ROOT / raw.decode()
        if not source.is_file() or source.is_symlink():
            continue
        target = destination / raw.decode()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied += 1
    return copied


def parse_semgrep(payload: dict[str, Any], root: Path) -> list[Finding]:
    findings = []
    for result in payload.get("results", []):
        path = relative(result["path"], root)
        line = int(result["start"]["line"])
        findings.append(
            Finding(
                tool="semgrep",
                rule=result["check_id"],
                path=path,
                line=line,
                match=source_line(root, path, line),
                severity=str(result["extra"].get("severity", "")),
                message=normalize(str(result["extra"].get("message", "")))[:300],
            )
        )
    return findings


def parse_bandit(payload: dict[str, Any], root: Path) -> list[Finding]:
    findings = []
    for result in payload.get("results", []):
        path = relative(result["filename"], root)
        line = int(result["line_number"])
        findings.append(
            Finding(
                tool="bandit",
                rule=result["test_id"],
                path=path,
                line=line,
                match=source_line(root, path, line),
                severity=f"{result['issue_severity']}/{result['issue_confidence']}",
                message=normalize(result["issue_text"]),
            )
        )
    return findings


def parse_trivy(payload: dict[str, Any], root: Path) -> list[Finding]:
    findings = []
    for result in payload.get("Results") or []:
        path = relative(result["Target"], root)
        for misconfig in result.get("Misconfigurations") or []:
            if misconfig.get("Status") != "FAIL":
                continue
            cause = misconfig.get("CauseMetadata") or {}
            line = int(cause.get("StartLine") or 0)
            findings.append(
                Finding(
                    tool="trivy",
                    rule=misconfig["ID"],
                    path=path,
                    line=line,
                    match=source_line(root, path, line),
                    severity=misconfig.get("Severity", ""),
                    message=normalize(misconfig.get("Title", "")),
                )
            )
        for secret in result.get("Secrets") or []:
            line = int(secret.get("StartLine") or 0)
            findings.append(
                Finding(
                    tool="trivy",
                    rule=secret["RuleID"],
                    path=path,
                    line=line,
                    match=line_digest(source_line(root, path, line)),
                    severity=secret.get("Severity", ""),
                    message=normalize(secret.get("Title", "")),
                )
            )
    return findings


def parse_gitleaks(
    payload: list[dict[str, Any]] | None, root: Path, *, history: bool
) -> list[Finding]:
    findings = []
    for leak in payload or []:
        path = relative(leak["File"], root)
        line = int(leak.get("StartLine") or 0)
        match = (
            f"{leak['Commit']}:{path}:{leak['RuleID']}:{line}"
            if history
            else line_digest(source_line(root, path, line))
        )
        findings.append(
            Finding(
                tool="gitleaks-history" if history else "gitleaks",
                rule=leak["RuleID"],
                path=path,
                line=line,
                match=match,
                severity="",
                message=normalize(leak.get("Description", "")),
            )
        )
    return findings


NO_FIXED_RELEASE = "fixed in no release"


def parse_pip_audit(payload: dict[str, Any]) -> list[Finding]:
    findings = []
    for dependency in payload.get("dependencies", []):
        for vuln in dependency.get("vulns", []):
            fixes = vuln.get("fix_versions") or []
            findings.append(
                Finding(
                    tool="pip-audit",
                    rule=vuln["id"],
                    path=dependency["name"],
                    line=0,
                    match=f"{dependency['name']}=={dependency['version']}",
                    severity="",
                    message=f"fixed in {', '.join(fixes)}" if fixes else NO_FIXED_RELEASE,
                )
            )
    return findings


def load_register(path: Path = REGISTER) -> list[Accepted]:
    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    accepted = []
    for index, entry in enumerate(entries):
        missing = {"tool", "rule", "path", "match", "justification"} - set(entry)
        if missing:
            raise ValueError(f"register entry {index} is missing {sorted(missing)}")
        if not normalize(str(entry["justification"])):
            raise ValueError(f"register entry {index} has an empty justification")
        if str(entry["tool"]) == "pip-audit":
            raise ValueError(
                f"register entry {index} accepts a pip-audit advisory, which only "
                "security/dependency-exceptions.yaml accepts, with an expiry and an approver"
            )
        accepted.append(
            Accepted(
                tool=str(entry["tool"]),
                rule=str(entry["rule"]),
                path=str(entry["path"]),
                match=normalize(str(entry["match"])),
                justification=normalize(str(entry["justification"])),
            )
        )
    return accepted


DEPENDENCY_EXCEPTION_FIELDS = (
    "advisory",
    "package",
    "version",
    "reason",
    "created",
    "expires",
    "requester",
    "approver",
)


MALICIOUS_ADVISORY_PREFIX = "MAL-"


def load_dependency_exceptions(path: Path = DEPENDENCY_EXCEPTIONS) -> list[DependencyException]:
    """Load the dependency exceptions, each bounded to EXCEPTION_WINDOW_DAYS after its creation."""
    if not path.exists():
        return []
    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    exceptions: list[DependencyException] = []
    for index, entry in enumerate(entries):
        context = f"dependency exception {index}"
        missing = [
            key for key in DEPENDENCY_EXCEPTION_FIELDS if not str(entry.get(key) or "").strip()
        ]
        if missing:
            raise ValueError(f"{context} is missing {missing}")
        if str(entry["advisory"]).strip().startswith(MALICIOUS_ADVISORY_PREFIX):
            raise ValueError(
                f"{context} accepts {entry['advisory']}, a malicious package record, which no "
                "exception accepts"
            )
        created, expires = exception_dates(entry, context)
        exception = DependencyException(
            advisory=str(entry["advisory"]).strip(),
            package=str(entry["package"]).strip(),
            version=str(entry["version"]).strip(),
            reason=normalize(str(entry["reason"])),
            created=created,
            expires=expires,
            requester=str(entry["requester"]).strip(),
            approver=str(entry["approver"]).strip(),
        )
        if any((e.advisory, e.match) == (exception.advisory, exception.match) for e in exceptions):
            raise ValueError(f"{context} accepts {exception.describe()} a second time")
        exceptions.append(exception)
    return exceptions


def _accepts(entry: Accepted, finding: Finding) -> bool:
    return (
        entry.tool == finding.tool
        and entry.rule == finding.rule
        and entry.path == finding.path
        and entry.match == normalize(finding.match)
    )


def evaluate(
    findings: Iterable[Finding],
    register: Sequence[Accepted],
    exceptions: Sequence[DependencyException] = (),
    today: date | None = None,
) -> GateResult:
    """Match each finding to the register, then to a dependency exception in force on `today`.

    An exception is refused, and fails the gate, once it has expired, while its created date is
    still ahead, and when the advisory it names has a fixed release.
    """
    today = today or datetime.now(UTC).date()
    refused: list[tuple[DependencyException, str]] = []
    current: list[DependencyException] = []
    for exception in exceptions:
        if exception.expires < today:
            refused.append((exception, f"expired on {exception.expires}"))
        elif exception.created > today:
            refused.append((exception, f"is created on {exception.created}, after {today}"))
        else:
            current.append(exception)
    used: set[int] = set()
    matched: set[int] = set()
    unaccepted = []
    excepted: list[tuple[Finding, DependencyException]] = []
    for finding in findings:
        matches = [index for index, entry in enumerate(register) if _accepts(entry, finding)]
        if matches:
            used.update(matches)
            continue
        exception = next((entry for entry in current if entry.accepts(finding)), None)
        if exception is None:
            unaccepted.append(finding)
            continue
        matched.add(id(exception))
        if finding.message == NO_FIXED_RELEASE:
            excepted.append((finding, exception))
        else:
            unaccepted.append(finding)
            refused.append((exception, f"names an advisory {finding.message}"))
    stale = [entry for index, entry in enumerate(register) if index not in used]
    stale_exceptions = [entry for entry in current if id(entry) not in matched]
    return GateResult(
        unaccepted=unaccepted,
        stale=stale,
        excepted=excepted,
        refused_exceptions=refused,
        stale_exceptions=stale_exceptions,
    )


def _docker(
    image: str,
    args: Sequence[str],
    mounts: Sequence[Mount],
    env: Mapping[str, str] | None = None,
) -> process.CompletedProcess:
    with Docker(timeout=process.LONG_COMMAND_TIMEOUT_SECONDS) as docker:
        ran = docker.run(image, args, env=env, mounts=mounts)
    return process.CompletedProcess([image, *args], ran.exit_code, ran.stdout, ran.stderr)


class ScannerFailed(RuntimeError):
    """A scanner exited with a refused code or printed no report."""


def _json(result: process.CompletedProcess, tool: str, accepted_codes: Iterable[int]) -> Any:
    """Return the scanner's JSON report, refusing a run that printed none.

    Every scanner prints a JSON document even when it finds nothing, so empty output means the
    scan did not run, as when pip-audit cannot reach its vulnerability service and exits 1.
    """
    stderr = (result.stderr or "").strip()[-2000:]
    if result.returncode not in set(accepted_codes):
        raise ScannerFailed(f"{tool} exited {result.returncode}: {stderr}")
    if not (result.stdout or "").strip():
        raise ScannerFailed(f"{tool} exited {result.returncode} and printed no report: {stderr}")
    return json.loads(result.stdout)


def _pip_audit(requirements: Path, attempts: int = 2) -> Any:
    """Run pip-audit, once more when a run prints no report, since it queries OSV online."""
    for attempt in range(1, attempts + 1):
        try:
            return _json(
                process.run(
                    [sys.executable, "-m", "pip_audit", "--requirement", str(requirements)]
                    + ["--require-hashes", "--disable-pip", "--vulnerability-service", "osv"]
                    + ["--format", "json"]
                    + ["--progress-spinner", "off"],
                    timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
                    capture_output=True,
                    text=True,
                ),
                "pip-audit",
                (0, 1),
            )
        except ScannerFailed:
            if attempt == attempts:
                raise
    raise AssertionError("unreachable")


def _git(root: Path, *args: str) -> str:
    return process.run(
        ["git", *args],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def head_commit(root: Path = ROOT) -> str:
    """Return the checked-out commit, whose ancestry is the history a merge would publish.

    Scanning every ref would also read local-only refs, such as agent checkpoints and stashes,
    that a CI checkout does not have, so local and CI runs would report different findings.
    """
    return _git(root, "rev-parse", "HEAD")


def history_mounts(root: Path = ROOT) -> list[Mount]:
    """Mount the tree and git's object store at their host paths.

    A linked worktree's `.git` is a file naming the main repository's git directory by its host
    path, so that directory must resolve inside the container too.
    """
    mounts = [Mount(str(root), str(root), read_only=True)]
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if not common.is_relative_to(root):
        mounts.append(Mount(str(common), str(common), read_only=True))
    return mounts


@dataclass(frozen=True)
class FreshRelease:
    name: str
    version: str
    uploaded: str
    age_days: float
    attestation: str


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fresh_releases(lock: dict[str, Any], now: datetime) -> list[tuple[str, str, str, str]]:
    """Return the locked registry releases first uploaded within the window.

    Each entry is the name, version, earliest upload time, and the file to query for an
    attestation. The upload times come from `uv.lock`, so the ages are computed from the lock
    under review.
    """
    fresh = []
    for package in lock.get("package", []):
        if not package.get("source", {}).get("registry"):
            continue
        artifacts = [*package.get("wheels", [])]
        if "sdist" in package:
            artifacts.append(package["sdist"])
        stamped = [a for a in artifacts if a.get("upload-time") and a.get("url")]
        if not stamped:
            continue
        first = min(stamped, key=lambda artifact: _parse_time(artifact["upload-time"]))
        if now - _parse_time(first["upload-time"]) < FRESH_RELEASE_WINDOW:
            filename = first["url"].rsplit("/", 1)[-1]
            fresh.append((package["name"], package["version"], first["upload-time"], filename))
    return sorted(fresh)


def pypi_attestation(client: httpx.Client, name: str, version: str, filename: str) -> str:
    """Return the publisher of the release file's PyPI provenance, or why there is none."""
    url = f"https://pypi.org/integrity/{quote(name)}/{quote(version)}/{quote(filename)}/provenance"
    try:
        response = client.get(url, headers={"Accept": "application/vnd.pypi.integrity.v1+json"})
    except httpx.HTTPError as exc:
        return f"unknown ({type(exc).__name__})"
    if response.status_code == 404:
        return "unattested"
    if response.status_code != 200:
        return f"unknown (HTTP {response.status_code})"
    bundles = response.json().get("attestation_bundles") or []
    publisher = bundles[0].get("publisher", {}) if bundles else {}
    repository = publisher.get("repository")
    workflow = publisher.get("workflow")
    if not repository:
        return "attested"
    return f"attested by {repository} {workflow}".rstrip()


def fresh_release_report(
    lock_path: Path = LOCK,
    *,
    now: datetime | None = None,
    attestation: Callable[[str, str, str], str] | None = None,
) -> list[FreshRelease]:
    """List locked releases younger than the window with their provenance, for the reviewer.

    The report never fails the scan. A release leaves it once it is older than the window.
    """
    moment = now or datetime.now(UTC)
    fresh = fresh_releases(tomllib.loads(lock_path.read_text(encoding="utf-8")), moment)
    if not fresh:
        return []
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        lookup = attestation or (
            lambda name, version, filename: pypi_attestation(client, name, version, filename)
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(lambda entry: lookup(entry[0], entry[1], entry[3]), fresh))
    return [
        FreshRelease(
            name=name,
            version=version,
            uploaded=uploaded,
            age_days=round((moment - _parse_time(uploaded)).total_seconds() / 86400, 1),
            attestation=status,
        )
        for (name, version, uploaded, _), status in zip(fresh, statuses, strict=True)
    ]


def export_lock(output: Path) -> Path:
    """Write every locked dependency with its hashes, the set the images and CI install."""
    destination = output / "lock-requirements.txt"
    process.run(
        ["uv", "export", "--locked", "--all-extras", "--no-emit-project"]
        + ["--format", "requirements-txt", "--output-file", str(destination)],
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    return destination


def run_scanners(stage: Path, output: Path) -> dict[str, list[Finding]]:
    semgrep_args = ["semgrep", "scan", "--metrics=off", "--json", "--quiet"]
    for config in SEMGREP_CONFIGS:
        semgrep_args += ["--config", config]
    source = Mount(str(stage), "/src", read_only=True)
    raw: dict[str, Any] = {
        "semgrep": _json(
            _docker(SEMGREP_IMAGE, [*semgrep_args, "/src"], [source]),
            "semgrep",
            (0,),
        ),
        "trivy": _json(
            _docker(
                TRIVY_IMAGE,
                ["fs", "--scanners", "misconfig,secret", "--format", "json", "--quiet", "/src"],
                [source, Mount(TRIVY_CACHE_VOLUME, "/root/.cache")],
            ),
            "trivy",
            (0,),
        ),
        "gitleaks": _json(
            _docker(
                GITLEAKS_IMAGE,
                ["dir", "/src", "--config", "/src/.gitleaks.toml", "--redact"]
                + ["--no-banner", "--exit-code", "0", "--report-format", "json"]
                + ["--report-path", "-"],
                [source],
            ),
            "gitleaks",
            (0,),
        ),
        "gitleaks-history": _json(
            _docker(
                GITLEAKS_IMAGE,
                ["git", str(ROOT), "--config", str(ROOT / ".gitleaks.toml"), "--redact"]
                + ["--no-banner", "--exit-code", "0", "--report-format", "json"]
                + ["--report-path", "-", f"--log-opts=--full-history {head_commit()}"],
                history_mounts(),
                # The mounted repository belongs to the host user, so git inside the container
                # refuses it as a dubious-ownership repository unless it is marked safe.
                {
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "safe.directory",
                    "GIT_CONFIG_VALUE_0": str(ROOT),
                },
            ),
            "gitleaks-history",
            (0,),
        ),
        "bandit": _json(
            process.run(
                [sys.executable, "-m", "bandit", "-r", str(stage), "-f", "json", "-q"]
                + ["-x", ",".join(str(stage / name) for name in BANDIT_EXCLUDED_DIRS)],
                timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
                capture_output=True,
                text=True,
            ),
            "bandit",
            (0, 1),
        ),
        "pip-audit": _pip_audit(export_lock(output)),
    }
    for name, payload in raw.items():
        (output / f"{name}.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    return {
        "semgrep": parse_semgrep(raw["semgrep"], stage),
        "bandit": parse_bandit(raw["bandit"], stage),
        "trivy": parse_trivy(raw["trivy"], stage),
        "gitleaks": parse_gitleaks(raw["gitleaks"], stage, history=False)
        + parse_gitleaks(raw["gitleaks-history"], ROOT, history=True),
        "pip-audit": parse_pip_audit(raw["pip-audit"]),
    }


def _print_findings(title: str, findings: Sequence[Finding]) -> None:
    print(f"\n{title} ({len(findings)})")
    for finding in findings:
        location = f"{finding.path}:{finding.line}" if finding.line else finding.path
        print(f"  {finding.tool} {finding.rule} {location} {finding.severity}".rstrip())
        print(f"    {finding.message}")
        print(f"    match: {finding.match}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    output: Path = args.output
    output.mkdir(parents=True, exist_ok=True)
    register = load_register()
    exceptions = load_dependency_exceptions()

    with tempfile.TemporaryDirectory(prefix="sast-stage-") as staging:
        stage = Path(staging)
        print(f"[sast] staged {stage_tree(stage)} files")
        try:
            by_tool = run_scanners(stage, output)
        except ScannerFailed as exc:
            print(f"[sast] FAIL: {exc}")
            return 1

    findings = [finding for name in by_tool for finding in by_tool[name]]
    result = evaluate(findings, register, exceptions)
    (output / "findings.json").write_text(
        json.dumps([asdict(finding) for finding in findings], indent=1), encoding="utf-8"
    )
    for name, tool_findings in by_tool.items():
        print(f"[sast] {name}: {len(tool_findings)} findings")
    accepted = len(findings) - len(result.unaccepted) - len(result.excepted)
    print(f"[sast] accepted by the register: {accepted}")
    print(f"[sast] accepted by a dependency exception: {len(result.excepted)}")
    for finding, entry in result.excepted:
        print(
            f"  {finding.rule} {finding.match} until {entry.expires}, "
            f"requested by {entry.requester}, approved by {entry.approver}"
        )
    if result.unaccepted:
        _print_findings("Findings the register does not accept", result.unaccepted)
    if result.stale:
        print(f"\nRegister entries that match no finding ({len(result.stale)})")
        for entry in result.stale:
            print(f"  {entry.tool} {entry.rule} {entry.path} match: {entry.match}")
    if result.refused_exceptions:
        print(f"\nDependency exceptions the gate refuses ({len(result.refused_exceptions)})")
        for exception, reason in result.refused_exceptions:
            print(f"  {exception.describe()} {reason}")
    if result.stale_exceptions:
        print(f"\nDependency exceptions that match no finding ({len(result.stale_exceptions)})")
        for exception in result.stale_exceptions:
            print(f"  {exception.describe()}")
    fresh = fresh_release_report()
    (output / "fresh-releases.json").write_text(
        json.dumps([asdict(release) for release in fresh], indent=1), encoding="utf-8"
    )
    window = FRESH_RELEASE_WINDOW.days
    print(f"\nLocked releases younger than {window} days, for review ({len(fresh)})")
    for release in fresh:
        print(f"  {release.name} {release.version} {release.age_days}d {release.attestation}")
    print(f"\n[sast] reports written to {output}")
    print("[sast] PASS" if result.ok else "[sast] FAIL")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
