"""The local publish run publishes one local tag from a worktree and reports on it."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import local_publish, publish_platform_images
from scripts.local_publish import LocalPublishError
from services.integration.slack import shared_app
from services.integration.slack.shared_app import SharedSlackApp
from services.orchestration import platform_escalation
from services.orchestration.platform_escalation import AdminDestination

PLATFORM_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform"
SETTINGS = SimpleNamespace(aws_region="us-east-1", aws_profile="ap", slack_shared_bot_token="xoxb")
NOW = datetime(2026, 12, 10, 6, tzinfo=UTC)
SIGNER = "release@nava ssh-ed25519 AAAAkey\n"
SSH = "-----BEGIN SSH SIGNATURE-----\nU1NIU0lH\n-----END SSH SIGNATURE-----\n"


class Git:
    """The commands of a run, failing the steps and checks the test names."""

    def __init__(
        self,
        tags=(),
        *,
        failing=(),
        drift=False,
        tag_kind="tag",
        signature=SSH,
        signer=True,
        findings_review=True,
    ) -> None:
        self.findings_review = findings_review
        self.tags = list(tags)
        self.failing = set(failing)
        self.drift = drift
        self.tag_kind = tag_kind
        self.signature = signature
        self.signer = signer
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, args, **kwargs) -> subprocess.CompletedProcess:
        args = list(args)
        self.calls.append((args, kwargs))
        if args[3:5] == ["worktree", "add"] and self.findings_review:
            scripts = Path(args[-2]) / "scripts"
            scripts.mkdir(parents=True, exist_ok=True)
            (scripts / "published_findings.py").touch()
            (scripts / "go_components.py").touch()
        if args[3:5] == ["cat-file", "-t"]:
            return subprocess.CompletedProcess(args, 0, f"{self.tag_kind}\n", "")
        if args[3:5] == ["cat-file", "tag"]:
            return subprocess.CompletedProcess(args, 0, f"tag v0.3.0-rc.1\n\n{self.signature}", "")
        if "verify-tag" in args:
            if self.signer:
                return subprocess.CompletedProcess(args, 0, "", 'Good "git" signature')
            return subprocess.CompletedProcess(args, 1, "", "Good signature\nNo principal matched.")
        if "show-ref" in args:
            return subprocess.CompletedProcess(
                args, 0 if args[-1].removeprefix("refs/tags/") in self.tags else 1
            )
        if args[3:5] == ["tag", "--list"]:
            return subprocess.CompletedProcess(args, 0, "\n".join(self.tags), "")
        if "scripts.github_release_guards" in args:
            return subprocess.CompletedProcess(
                args, 1 if self.drift else 0, "ruleset missing" if self.drift else "", ""
            )
        code = 1 if any(word in args for word in self.failing) else 0
        return subprocess.CompletedProcess(args, code, "", "")

    def ran(self, word: str) -> list[tuple[list[str], dict]]:
        return [(args, kwargs) for args, kwargs in self.calls if word in args]


def test_the_newest_tag_is_chosen_in_version_order():
    git = Git(["v0.9.0", "v0.10.0-rc.1", "v0.10.0", "v0.2.11", "notes"])

    assert local_publish.select_tag(pattern="v*", run=git) == "v0.10.0"
    assert local_publish.select_tag(pattern="v*", run=Git(["v0.3.0-rc.2", "v0.3.0-rc.10"])) == (
        "v0.3.0-rc.10"
    )


def test_a_pinned_tag_publishes_that_tag_and_a_branch_is_refused():
    git = Git(["v0.3.0-rc.1", "v0.3.0"])

    assert local_publish.select_tag(ref="v0.3.0-rc.1", run=git) == "v0.3.0-rc.1"
    with pytest.raises(LocalPublishError, match="main is not a local tag"):
        local_publish.select_tag(ref="main", run=git)


def test_no_matching_tag_publishes_nothing_and_the_report_says_why(tmp_path):
    assert local_publish.select_tag(pattern="v*", run=Git(["notes"])) == ""

    report = local_publish.report_no_tag("v*", tmp_path, NOW)

    assert "No local tag matches v*, so nothing was published and no update check ran." in (
        report.read_text()
    )


@pytest.fixture
def alerts(monkeypatch) -> list[dict]:
    posted: list[dict] = []
    monkeypatch.setattr(
        publish_platform_images, "signing_profile", lambda explicit: PLATFORM_PROFILE
    )
    monkeypatch.setattr(
        platform_escalation,
        "load_platform_escalation",
        lambda: AdminDestination(slack_channel="C123"),
    )
    monkeypatch.setattr(
        shared_app,
        "process_shared_app",
        lambda: SharedSlackApp(
            app_id="A1", organization_id="E1", api_base_url="https://slack.com/api/"
        ),
    )
    return posted


def _signers(tmp_path: Path, text: str = SIGNER) -> Path:
    signers = tmp_path / "release-signers"
    signers.write_text(text, encoding="utf-8")
    return signers


def _publish(git: Git, tmp_path: Path, alerts: list[dict], signers: Path | None = None):
    return local_publish.publish(
        "v0.3.0-rc.1",
        "arm64",
        settings=SETTINGS,
        run=git,
        reports=tmp_path / "reports",
        poster=lambda **message: alerts.append(message),
        now=NOW,
        signers=signers or _signers(tmp_path),
    )


def test_a_clean_run_publishes_from_the_tag_worktree_with_the_platform_profile(tmp_path, alerts):
    git = Git()

    outcome = _publish(git, tmp_path, alerts)

    [(added, _)] = git.ran("add")
    worktree = added[-2]
    assert added[-1] == "v0.3.0-rc.1"
    [(_, environment)] = git.ran("sync")
    assert environment["cwd"] == Path(worktree)
    [(publish, published)] = git.ran("publish-platform-images")
    assert published["cwd"] == Path(worktree)
    assert published["env"]["IMAGE_SIGNING_PROFILE_ARN"] == PLATFORM_PROFILE
    assert "--release" not in publish
    assert not git.ran("scripts.provenance")
    assert git.ran("remove")
    assert alerts == []
    assert outcome.report is not None
    report = outcome.report.read_text()
    assert f"Release guards of {local_publish.PLATFORM_REPOSITORY}: in place" in report
    assert outcome.report.parent == tmp_path / "reports" / "20261210T060000Z-v0.3.0-rc.1"
    assert "- Tag signature: success" in report


def test_a_failed_publish_removes_the_worktree_and_posts_to_the_escalation_channel(
    tmp_path, alerts
):
    git = Git(failing=["publish-platform-images"])

    outcome = _publish(git, tmp_path, alerts)

    assert outcome.failed
    assert git.ran("remove")
    assert not git.ran("scripts.upstream_releases")
    [alert] = alerts
    assert alert["channel"] == "C123"
    assert "the Publish step failed" in alert["text"]
    assert outcome.report is not None
    assert "- Publish: failure (exit 1)" in outcome.report.read_text()


def test_a_drifted_release_guard_check_posts_and_reports_the_drift(tmp_path, alerts):
    outcome = _publish(Git(drift=True), tmp_path, alerts)

    [alert] = alerts
    assert "the release guards drifted" in alert["text"]
    assert outcome.report is not None
    assert "drifted. ruleset missing" in outcome.report.read_text()


def test_a_step_that_times_out_or_a_failed_post_still_writes_the_report(tmp_path, alerts):
    class HangingPublish(Git):
        def __call__(self, args, **kwargs):
            if "publish-platform-images" in args:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return super().__call__(args, **kwargs)

    def refused(**message):
        raise OSError("connection reset")

    outcome = local_publish.publish(
        "v0.3.0-rc.1",
        "arm64",
        settings=SETTINGS,
        run=HangingPublish(),
        reports=tmp_path,
        poster=refused,
        now=NOW,
        signers=_signers(tmp_path),
    )

    assert outcome.report is not None
    report = outcome.report.read_text()
    assert "- Publish: failure (timed out after" in report
    assert "the post failed (connection reset)" in report


@pytest.mark.parametrize(
    ("git", "signers", "reason"),
    [
        (Git(), None, "no allowed signers file exists"),
        (Git(), "# no signers yet\n", "names no signer"),
        (Git(tag_kind="commit"), SIGNER, "is not an annotated tag"),
        (Git(signature="-----BEGIN PGP SIGNATURE-----\n"), SIGNER, "carries no SSH signature"),
        (Git(signer=False), SIGNER, "allows signed v0.3.0-rc.1 (No principal matched.)"),
    ],
)
def test_a_tag_no_allowed_key_signed_publishes_nothing_and_posts_why(
    tmp_path, alerts, git, signers, reason
):
    path = tmp_path / "absent" if signers is None else _signers(tmp_path, signers)

    outcome = _publish(git, tmp_path, alerts, path)

    assert outcome.failed
    assert not git.ran("add")
    assert not git.ran("publish-platform-images")
    assert git.ran("scripts.github_release_guards")
    [alert] = alerts
    assert "its tag signature was refused" in alert["text"]
    assert reason in alert["text"]
    assert outcome.report is not None
    assert f"- Tag signature: refused ({outcome.refusal})" in outcome.report.read_text()


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen is not installed")
def test_git_admits_only_a_tag_an_allowed_ssh_key_signed(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("release", "other"):
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", tmp_path / name],
            check=True,
        )
    public = (tmp_path / "release.pub").read_text(encoding="utf-8")
    signers = _signers(tmp_path, f"release@nava {public}")
    identity = ["-c", "user.name=Release", "-c", "user.email=release@nava"]
    git(*identity, "commit", "-q", "--allow-empty", "-m", "release")
    for tag, key in (("v1.0.0", "release"), ("v1.0.1", "other")):
        signing = ["-c", "gpg.format=ssh", "-c", f"user.signingkey={tmp_path / key}.pub"]
        git(*identity, *signing, "tag", "-s", "-m", tag, tag)
    git(*identity, "tag", "-a", "-m", "unsigned", "v1.0.2")
    git("tag", "v1.0.3")

    def refusal(tag: str) -> str:
        return local_publish.tag_refusal(tag, subprocess.run, signers, repo)

    assert refusal("v1.0.0") == ""
    assert "No principal matched" in refusal("v1.0.1")
    assert "carries no SSH signature" in refusal("v1.0.2")
    assert "is not an annotated tag" in refusal("v1.0.3")


def test_the_launch_agent_runs_the_newest_matching_tag_daily(tmp_path):
    commands: list[list[str]] = []

    def run(args, **kwargs):
        commands.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    code = local_publish.install(
        "v0.3.*",
        5,
        home=tmp_path,
        platform="darwin",
        which=lambda tool: f"/opt/bin/{tool}",
        run_command=run,
        uid=501,
    )

    assert code == 0
    agent = plistlib.loads(local_publish.plist_path(tmp_path).read_bytes())
    assert agent["ProgramArguments"] == [
        "/opt/bin/uv",
        "run",
        "inv",
        "local-publish",
        "--ref-pattern",
        "v0.3.*",
    ]
    assert agent["StartCalendarInterval"] == {"Hour": 5, "Minute": 0}
    assert agent["StandardOutPath"] == str(local_publish.log_path(tmp_path))
    assert [
        "launchctl",
        "bootstrap",
        "gui/501",
        str(local_publish.plist_path(tmp_path)),
    ] in commands


def test_the_published_image_findings_run_from_the_tag_and_an_open_finding_posts(tmp_path, alerts):
    git = Git(failing=["scripts.published_findings"])

    _publish(git, tmp_path, alerts)

    [(review, options)] = git.ran("scripts.published_findings")
    assert review[review.index("--arch") + 1] == "arm64"
    [(check, _)] = git.ran("scripts.upstream_releases")
    assert check[check.index("--arch") + 1] == "arm64"
    assert options["cwd"] == Path(git.ran("add")[0][0][-2])
    [alert] = alerts
    assert "the Published image findings step failed" in alert["text"]


def test_a_tag_that_predates_the_findings_review_skips_it_without_an_alert(tmp_path, alerts):
    git = Git(findings_review=False)
    outcome = _publish(git, tmp_path, alerts)

    [(check, _)] = git.ran("scripts.upstream_releases")
    assert "--arch" not in check

    assert not outcome.failed
    assert alerts == []
    assert outcome.report is not None
    assert "- Published image findings: skipped (the tag predates the review)" in (
        outcome.report.read_text()
    )


def test_a_run_with_no_matching_tag_posts_that_no_update_check_ran(monkeypatch, tmp_path, alerts):
    posted = []
    monkeypatch.setattr(local_publish, "select_tag", lambda ref, pattern: "")
    monkeypatch.setattr(local_publish, "REPORTS", tmp_path)
    monkeypatch.setattr(
        local_publish, "notify", lambda text, settings, poster=None: posted.append(text) or ""
    )
    monkeypatch.setattr("scripts.config.get_settings", lambda: SETTINGS)

    assert local_publish.main(["run", "--ref-pattern", "v9.*"]) == 1
    [text] = posted
    assert "no local tag matching v9.*" in text
    assert "no update check ran" in text


def _reports(tmp_path: Path, *names: str) -> Path:
    reports = tmp_path / "reports"
    for name in names:
        (reports / name).mkdir(parents=True)
    return reports


def test_staleness_is_off_at_zero_hours_and_names_an_old_newest_report(tmp_path):
    reports = _reports(tmp_path, "20261208T060000Z-v0.3.0", "20261209T060000Z-no-tag")
    later = datetime(2026, 12, 10, 8, tzinfo=UTC)

    assert local_publish.staleness(0, reports, later) == ("", "")
    assert local_publish.staleness(26, reports, later) == ("", "")
    reason, newest = local_publish.staleness(26, reports, later + timedelta(hours=2))
    assert newest == "20261209T060000Z-no-tag"
    assert "is 28 hours old" in reason


def test_the_stale_alert_posts_once_per_stale_report_and_only_with_the_schedule_installed(
    tmp_path, alerts
):
    reports = _reports(tmp_path, "20261201T060000Z-v0.3.0")
    settings = SimpleNamespace(**vars(SETTINGS), local_publish_max_age_hours=26)
    home = tmp_path / "home"
    posted: list[dict] = []

    def alert():
        return local_publish.stale_alert(
            settings, home=home, reports=reports, now=NOW, poster=lambda **m: posted.append(m)
        )

    assert alert() == ""
    local_publish.plist_path(home).parent.mkdir(parents=True)
    local_publish.plist_path(home).touch()
    assert "20261201T060000Z-v0.3.0" in alert()
    assert alert() == ""
    assert len(posted) == 1
    assert "inv local-publish-status" in posted[0]["text"]


def test_status_exits_nonzero_only_past_the_age_it_is_given(tmp_path, capsys):
    reports = _reports(tmp_path, "20261201T060000Z-v0.3.0")

    assert local_publish.status(0, home=tmp_path, reports=reports, now=NOW) == 0
    assert local_publish.status(26, home=tmp_path, reports=reports, now=NOW) == 1
    output = capsys.readouterr()
    assert "the daily schedule is not installed" in output.out
    assert "older than LOCAL_PUBLISH_MAX_AGE_HOURS of 26" in output.err
