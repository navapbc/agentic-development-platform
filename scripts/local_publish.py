"""Publish the platform images for one local tag from a workstation, and report on the run.

The run takes a pinned tag, or the newest local tag matching a pattern in version order, and
never a branch. The tag must carry an SSH signature from a key the RELEASE_SIGNERS file allows,
or nothing is published. It checks the tag out in a temporary worktree with its own environment,
so the images carry that tag's version, then mirrors the publish workflow: it publishes and signs
with the non-production profile, checks the upstream releases, scans the upstream releases and
the excepted images, reviews the finding exceptions and the Inspector findings of the published
images, and writes the report under REPORTS. It writes no build provenance, since a workstation is
never a provenance source. The report also holds the release guard check of the platform
repository, and a refused tag, a failed run, an open finding, a drifted check, or a run that finds
no tag posts to the platform escalation Slack channel.

`status` prints the schedule's state and the age of the newest report. With
LOCAL_PUBLISH_MAX_AGE_HOURS set, the host agent posts once when the newest report is older.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from services import process
from services.integration.image_policy import PLATFORM_REPOSITORY

from scripts import publish_report

LOG = "[local-publish]"
REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS = Path.home() / ".adp" / "publish-reports"
RELEASE_SIGNERS = REPO_ROOT / "config" / "platform" / "release-signers"
SKIPPED = "skipped"
STALE_MARKER = ".stale-alerted"
_STAMP = "%Y%m%dT%H%M%SZ"
SSH_SIGNATURE = "-----BEGIN SSH SIGNATURE-----"
DEFAULT_PATTERN = "v*"
Runner = Callable[..., Any]


class LocalPublishError(RuntimeError):
    """The run cannot start, such as for a ref that is not a local tag."""


_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.?(\d+))?$")
_PRERELEASE_ORDER = {"alpha": 0, "beta": 1, "rc": 2}


def _version(tag: str) -> tuple[int, ...] | None:
    """Return a sort key that orders a release above each of its pre-releases."""
    match = _VERSION.match(tag)
    if match is None:
        return None
    major, minor, patch, stage, number = match.groups()
    pre = (_PRERELEASE_ORDER[stage], int(number)) if stage else (len(_PRERELEASE_ORDER), 0)
    return (int(major), int(minor), int(patch), *pre)


def select_tag(*, ref: str = "", pattern: str = DEFAULT_PATTERN, run: Runner | None = None) -> str:
    """Return the tag the run publishes, or an empty string when no local tag matches."""
    run = run or process.run
    if ref:
        known = run(
            ["git", "-C", str(REPO_ROOT), "show-ref", "--verify", "--quiet", f"refs/tags/{ref}"],
            timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        if known.returncode != 0:
            raise LocalPublishError(
                f"{ref} is not a local tag. The local publish run publishes a tag, never a branch."
            )
        return ref
    listed = run(
        ["git", "-C", str(REPO_ROOT), "tag", "--list", pattern],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    versioned = [(version, tag) for tag in listed if (version := _version(tag)) is not None]
    return max(versioned)[1] if versioned else ""


def tag_refusal(
    tag: str, run: Runner, signers: Path = RELEASE_SIGNERS, repo: Path = REPO_ROOT
) -> str:
    """Return why the tag may not be published, or an empty string when an allowed key signed it.

    Only an SSH signature counts, so a key in the workstation's GPG keyring never admits a tag.
    """
    if not signers.is_file():
        return f"no allowed signers file exists at {signers}"
    if not any(
        line.strip() and not line.lstrip().startswith("#")
        for line in signers.read_text(encoding="utf-8").splitlines()
    ):
        return f"the allowed signers file {signers} names no signer"
    git = ["git", "-C", str(repo)]
    kind = run(
        [*git, "cat-file", "-t", f"refs/tags/{tag}"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=False,
    )
    if kind.stdout.strip() != "tag":
        return f"{tag} is not an annotated tag, so it carries no signature"
    body = run(
        [*git, "cat-file", "tag", f"refs/tags/{tag}"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=False,
    )
    if SSH_SIGNATURE not in body.stdout:
        return f"{tag} carries no SSH signature"
    verified = run(
        [*git, "-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", tag],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=False,
    )
    if verified.returncode != 0:
        detail = (verified.stderr or verified.stdout).strip().splitlines()
        return (
            f"no key that {signers} allows signed {tag} ({detail[-1] if detail else 'no output'})"
        )
    return ""


@dataclass
class Outcome:
    """What the run did, step by step, and the report it wrote."""

    tag: str
    report: Path | None = None
    results: list[tuple[str, str]] = field(default_factory=list)
    refusal: str = ""
    guard_drift: str = ""
    alert: str = ""

    @property
    def failed_steps(self) -> list[str]:
        return [
            step
            for step, result in self.results
            if result != publish_report.SUCCESS and not result.startswith(SKIPPED)
        ]

    @property
    def failed(self) -> bool:
        return bool(self.refusal or self.failed_steps)


def _signing_env(settings: Any) -> dict[str, str]:
    """Return the environment of each step, signed with the workstation's AWS session.

    The worktree holds no config/local, so the steps read the checkout's.
    """
    from scripts.publish_platform_images import signing_profile

    env = {**os.environ, "AWS_REGION": settings.aws_region}
    if not any(
        os.environ.get(name) for name in ("AWS_ACCESS_KEY_ID", "AWS_WEB_IDENTITY_TOKEN_FILE")
    ):
        env["AWS_PROFILE"] = settings.aws_profile
    env["PLATFORM_ENV_CONFIG_DIR"] = str(REPO_ROOT / "config" / "local")
    profile = signing_profile("")
    if profile:
        env["IMAGE_SIGNING_PROFILE_ARN"] = profile
    return env


def _step(
    outcome: Outcome,
    name: str,
    args: Sequence[str],
    run: Runner,
    *,
    cwd: Path,
    env: Mapping[str, str],
    log: Path,
) -> bool:
    with log.open("a", encoding="utf-8") as output:
        output.write(f"$ {' '.join(args)}\n")
        output.flush()
        try:
            result = run(
                list(args),
                timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
                cwd=cwd,
                env=dict(env),
                stdout=output,
                stderr=output,
                check=False,
            )
        except process.TimeoutExpired:
            limit = f"{process.LONG_COMMAND_TIMEOUT_SECONDS:.0f} seconds"
            outcome.results.append((name, f"failure (timed out after {limit})"))
            return False
    passed = result.returncode == 0
    outcome.results.append(
        (name, publish_report.SUCCESS if passed else f"failure (exit {result.returncode})")
    )
    return passed


def guard_drift(run: Runner) -> str:
    """Return the release guard drift of the platform repository, or an empty string."""
    checked = run(
        [
            sys.executable,
            "-m",
            "scripts.github_release_guards",
            "--repo",
            PLATFORM_REPOSITORY,
            "--check",
        ],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if checked.returncode == 0:
        return ""
    return (checked.stdout + checked.stderr).strip() or f"the check exited {checked.returncode}"


def notify(text: str, settings: Any, poster: Callable[..., Any] | None = None) -> str:
    """Post text to the platform escalation Slack channel, returning why it was not posted."""
    from services.integration.credentials import ConfigError
    from services.integration.slack.shared_app import process_shared_app
    from services.orchestration.platform_escalation import load_platform_escalation
    from slack_sdk.errors import SlackClientError

    try:
        destination = load_platform_escalation()
        app = process_shared_app()
    except ConfigError as exc:
        return f"no Slack alert was posted, because {exc}"
    if not destination.slack or app is None:
        return "no Slack alert was posted, because platform-escalation.yaml names no Slack channel"
    if not settings.slack_shared_bot_token:
        return "no Slack alert was posted, because SLACK_SHARED_BOT_TOKEN is not set"
    if poster is None:
        from services.integration.slack.client import tenant_web_client

        client = tenant_web_client(settings.slack_shared_bot_token, app.api_base_url, timeout=30)
        poster = client.chat_postMessage
    try:
        poster(channel=destination.slack_channel, text=text)
    except (SlackClientError, OSError) as exc:
        return f"no Slack alert was posted, because the post failed ({exc})"
    return ""


def publish(
    tag: str,
    arch: str,
    *,
    settings: Any,
    run: Runner | None = None,
    reports: Path = REPORTS,
    poster: Callable[..., Any] | None = None,
    now: datetime | None = None,
    signers: Path = RELEASE_SIGNERS,
) -> Outcome:
    """Publish and report one tag from a temporary worktree, then remove the worktree.

    A tag that no allowed key signed publishes nothing, and the report and alert say why.
    """
    run = run or process.run
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    report_dir = reports / f"{stamp}-{tag}"
    report_dir.mkdir(parents=True, exist_ok=True)
    outcome = Outcome(tag=tag, refusal=tag_refusal(tag, run, signers))
    outcome.results.append(
        (
            "Tag signature",
            f"refused ({outcome.refusal})" if outcome.refusal else publish_report.SUCCESS,
        )
    )
    if not outcome.refusal:
        _publish_tag(outcome, arch, settings, run, report_dir)
    outcome.guard_drift = guard_drift(run)
    guards = (
        f"- Release guards of {PLATFORM_REPOSITORY}: drifted. {outcome.guard_drift}"
        if outcome.guard_drift
        else f"- Release guards of {PLATFORM_REPOSITORY}: in place"
    )
    if outcome.failed or outcome.guard_drift:
        failed = [step for step in outcome.failed_steps if step != "Tag signature"]
        reasons = [
            *([f"its tag signature was refused, as {outcome.refusal}"] if outcome.refusal else []),
            *([f"the {', '.join(failed)} step failed"] if failed else []),
            *(["the release guards drifted"] if outcome.guard_drift else []),
        ]
        outcome.alert = notify(
            f"The local publish run of {tag} needs attention, because {' and '.join(reasons)}. "
            f"The report is in {report_dir}.",
            settings,
            poster,
        )
    extra = [guards, *([f"- {outcome.alert}"] if outcome.alert else [])]
    outcome.report = publish_report.write(
        report_dir, arch=arch, source=f"refs/tags/{tag}", results=outcome.results, extra=extra
    )
    return outcome


def _publish_tag(outcome: Outcome, arch: str, settings: Any, run: Runner, report_dir: Path) -> None:
    """Run the publish steps for the outcome's tag in a temporary worktree, then remove it."""
    tag = outcome.tag
    log = report_dir / "run.log"
    worktree = Path(tempfile.mkdtemp(prefix="adp-publish-"))
    env = _signing_env(settings)
    uv = ["uv", "run", "--no-sync"]
    try:
        added = _step(
            outcome,
            "Worktree",
            ["git", "-C", str(REPO_ROOT), "worktree", "add", "--detach", str(worktree), tag],
            run,
            cwd=REPO_ROOT,
            env=env,
            log=log,
        )
        steps = [
            ("Environment", True, ["uv", "sync", "--locked", "--all-extras"]),
            (
                "Publish",
                True,
                [
                    *uv,
                    "inv",
                    "publish-platform-images",
                    "--arch",
                    arch,
                    "--manifest",
                    str(report_dir / "images-manifest.json"),
                ],
            ),
            (
                "Upstream release check",
                False,
                [
                    *uv,
                    "python",
                    "-m",
                    "scripts.upstream_releases",
                    "check",
                    *(
                        ["--arch", arch]
                        if (worktree / "scripts" / "go_components.py").is_file()
                        else []
                    ),
                    "--output",
                    str(report_dir / "releases.json"),
                    "--targets",
                    str(report_dir / "release-targets.json"),
                ],
            ),
            (
                "Exception review targets",
                False,
                [
                    *uv,
                    "python",
                    "-m",
                    "scripts.exception_review",
                    "targets",
                    "--manifest",
                    str(report_dir / "images-manifest.json"),
                    "--releases",
                    str(report_dir / "releases.json"),
                    "--output",
                    str(report_dir / "exception-targets.json"),
                ],
            ),
        ]
        if added:
            for name, stops_run, args in steps:
                passed = _step(outcome, name, args, run, cwd=worktree, env=env, log=log)
                if stops_run and not passed:
                    break
            else:
                publish_report.scan(report_dir, arch, run, cwd=worktree)
                _step(
                    outcome,
                    "Finding exception review",
                    [
                        *uv,
                        "python",
                        "-m",
                        "scripts.exception_review",
                        "report",
                        "--prune",
                        "--manifest",
                        str(report_dir / "images-manifest.json"),
                        "--releases",
                        str(report_dir / "releases.json"),
                        "--scans",
                        str(report_dir / publish_report.SCANS),
                        "--output",
                        str(report_dir / "exceptions.md"),
                        "--warnings",
                        str(report_dir / "warnings.md"),
                    ],
                    run,
                    cwd=worktree,
                    env=env,
                    log=log,
                )
                if (worktree / "scripts" / "published_findings.py").is_file():
                    _step(
                        outcome,
                        "Published image findings",
                        [
                            *uv,
                            "python",
                            "-m",
                            "scripts.published_findings",
                            "--report-dir",
                            str(report_dir),
                            "--arch",
                            arch,
                        ],
                        run,
                        cwd=worktree,
                        env=env,
                        log=log,
                    )
                else:
                    outcome.results.append(
                        ("Published image findings", f"{SKIPPED} (the tag predates the review)")
                    )
    finally:
        run(
            ["git", "-C", str(REPO_ROOT), "worktree", "remove", "--force", str(worktree)],
            timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
            capture_output=True,
            check=False,
        )
        shutil.rmtree(worktree, ignore_errors=True)


LABEL = "com.navapbc.agentic-dev-platform.local-publish"
SCHEDULE_TOOLS = ("uv", "git", "docker", "aws", "gh", "terraform")


def launch_agent(*, tools: Mapping[str, str], pattern: str, hour: int, log: Path) -> dict[str, Any]:
    from scripts.local_renew import agent_path

    return {
        "Label": LABEL,
        "ProgramArguments": [tools["uv"], "run", "inv", "local-publish", "--ref-pattern", pattern],
        "WorkingDirectory": str(REPO_ROOT),
        "StartCalendarInterval": {"Hour": hour, "Minute": 0},
        "EnvironmentVariables": {"PATH": agent_path(tools)},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path(home: Path) -> Path:
    return home / "Library" / "Logs" / "agentic-dev-platform-local-publish.log"


def install(
    pattern: str,
    hour: int,
    *,
    home: Path | None = None,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    run_command: Callable[..., Any] = process.run,
    uid: int | None = None,
) -> int:
    """Install the launchd agent that runs the local publish run once a day at hour."""
    import plistlib

    if platform != "darwin":
        print(f"{LOG} the launchd job runs on macOS only", file=sys.stderr)
        return 2
    if not 0 <= hour <= 23:
        print(f"{LOG} the hour must be 0 to 23", file=sys.stderr)
        return 2
    resolved = {tool: which(tool) for tool in SCHEDULE_TOOLS}
    if not resolved["uv"]:
        print(f"{LOG} uv is not on PATH, so the job cannot run", file=sys.stderr)
        return 1
    tools = {tool: path for tool, path in resolved.items() if path}
    home = home or Path.home()
    target, log = plist_path(home), log_path(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as handle:
        plistlib.dump(launch_agent(tools=tools, pattern=pattern, hour=hour, log=log), handle)
    domain = f"gui/{os.getuid() if uid is None else uid}"
    run_command(
        ["launchctl", "bootout", f"{domain}/{LABEL}"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        check=False,
    )
    loaded = run_command(
        ["launchctl", "bootstrap", domain, str(target)],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=False,
    )
    if loaded.returncode != 0:
        detail = (loaded.stderr or "").strip() or f"exit {loaded.returncode}"
        print(f"{LOG} launchctl bootstrap {domain} failed with {detail}", file=sys.stderr)
        return 1
    print(f"{LOG} loaded {LABEL}, publishing the newest {pattern} tag daily at {hour}:00 to {log}")
    return 0


def uninstall(
    *,
    home: Path | None = None,
    run_command: Callable[..., Any] = process.run,
    uid: int | None = None,
) -> int:
    """Unload and remove the launchd agent of the local publish run."""
    domain = f"gui/{os.getuid() if uid is None else uid}"
    run_command(
        ["launchctl", "bootout", f"{domain}/{LABEL}"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        check=False,
    )
    plist_path(home or Path.home()).unlink(missing_ok=True)
    print(f"{LOG} removed {LABEL}")
    return 0


def report_no_tag(pattern: str, reports: Path = REPORTS, now: datetime | None = None) -> Path:
    """Write the report of a run that found no tag to publish."""
    stamp = (now or datetime.now(UTC)).strftime(_STAMP)
    report_dir = reports / f"{stamp}-no-tag"
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / publish_report.REPORT
    path.write_text(
        f"# Local publish run\n\nNo local tag matches {pattern}, so nothing was published and "
        "no update check ran.\n",
        encoding="utf-8",
    )
    return path


def newest_report(reports: Path = REPORTS) -> tuple[Path, datetime] | None:
    """Return the newest report directory and the time its run started, or None without one."""
    dated = []
    for directory in reports.glob("*-*") if reports.is_dir() else ():
        try:
            started = datetime.strptime(directory.name.split("-", 1)[0], _STAMP)
        except ValueError:
            continue
        dated.append((started.replace(tzinfo=UTC), directory))
    if not dated:
        return None
    started, directory = max(dated)
    return directory, started


def staleness(
    max_age_hours: int, reports: Path = REPORTS, now: datetime | None = None
) -> tuple[str, str]:
    """Return why the newest report is older than max_age_hours, and the report it names.

    Both are empty while a report is newer, and a report is never stale when max_age_hours is 0.
    """
    if max_age_hours <= 0:
        return "", ""
    newest = newest_report(reports)
    moment = now or datetime.now(UTC)
    if newest is None:
        return f"no local publish report exists under {reports}", "none"
    directory, started = newest
    age = (moment - started).total_seconds() / 3600
    if age <= max_age_hours:
        return "", ""
    return (
        f"the newest local publish report, {directory.name}, is {age:.0f} hours old, older than "
        f"LOCAL_PUBLISH_MAX_AGE_HOURS of {max_age_hours}",
        directory.name,
    )


def stale_alert(
    settings: Any,
    *,
    home: Path | None = None,
    reports: Path = REPORTS,
    now: datetime | None = None,
    poster: Callable[..., Any] | None = None,
) -> str:
    """Post once per stale report when the schedule is installed and its reports stopped.

    Returns the reason posted, or an empty string when nothing was posted.
    """
    if not plist_path(home or Path.home()).is_file():
        return ""
    reason, newest = staleness(settings.local_publish_max_age_hours, reports, now)
    marker = reports / STALE_MARKER
    if not reason or (marker.is_file() and marker.read_text(encoding="utf-8") == newest):
        return ""
    problem = notify(
        f"The daily local publish run has stopped, because {reason}. Check it with "
        "inv local-publish-status.",
        settings,
        poster,
    )
    if problem:
        return problem
    reports.mkdir(parents=True, exist_ok=True)
    marker.write_text(newest, encoding="utf-8")
    return reason


def status(
    max_age_hours: int,
    *,
    home: Path | None = None,
    reports: Path = REPORTS,
    now: datetime | None = None,
) -> int:
    """Print the schedule's state and the newest report, returning 1 when the report is stale."""
    installed = plist_path(home or Path.home()).is_file()
    print(f"{LOG} the daily schedule is {'installed' if installed else 'not installed'}")
    newest = newest_report(reports)
    if newest is None:
        print(f"{LOG} no report exists under {reports}")
    else:
        directory, started = newest
        hours = ((now or datetime.now(UTC)) - started).total_seconds() / 3600
        print(f"{LOG} the newest report is {directory}, from {hours:.0f} hours ago")
    reason, _ = staleness(max_age_hours, reports, now)
    if reason:
        print(f"{LOG} {reason}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument(
        "command", nargs="?", default="run", choices=("run", "install", "uninstall", "status")
    )
    parser.add_argument(
        "--max-age-hours",
        type=int,
        default=0,
        help="With status, exit 1 when the newest report is older than this many hours.",
    )
    parser.add_argument("--hour", type=int, default=6, help="Hour of the daily run, 0 to 23.")
    parser.add_argument("--ref", default="", help="A local tag to publish.")
    parser.add_argument(
        "--ref-pattern",
        default=DEFAULT_PATTERN,
        help="Publish the newest local tag matching this pattern, by version (default v*).",
    )
    parser.add_argument("--arch", default="", help="Image architecture, the host's by default.")
    args = parser.parse_args(argv)
    if args.command == "install":
        return install(args.ref_pattern, args.hour)
    if args.command == "uninstall":
        return uninstall()
    if args.command == "status":
        return status(args.max_age_hours)
    from scripts.config import get_settings
    from scripts.k8s_cluster import local_arch

    try:
        tag = select_tag(ref=args.ref, pattern=args.ref_pattern)
    except LocalPublishError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 2
    if not tag:
        report = report_no_tag(args.ref_pattern)
        print(f"{LOG} no local tag matches {args.ref_pattern}, so nothing is published. {report}")
        problem = notify(
            f"The local publish run found no local tag matching {args.ref_pattern}, so nothing "
            "was published and no update check ran. Create and sign a release tag, as "
            "docs/images/reuse-and-publishing.md describes.",
            get_settings(),
        )
        if problem:
            print(f"{LOG} {problem}", file=sys.stderr)
        return 1
    outcome = publish(tag, args.arch or local_arch(), settings=get_settings())
    print(f"{LOG} wrote {outcome.report}")
    if outcome.alert:
        print(f"{LOG} {outcome.alert}", file=sys.stderr)
    return 1 if outcome.failed or outcome.guard_drift else 0


if __name__ == "__main__":
    raise SystemExit(main())
