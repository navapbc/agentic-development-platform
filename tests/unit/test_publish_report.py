"""The image run report scans every target image and renders the run's results."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts import publish_report
from tests.unit._docker_client_fake import FakeDocker


def test_each_target_image_is_scanned_and_a_failed_pull_is_recorded(tmp_path, monkeypatch):
    (tmp_path / "release-targets.json").write_text(json.dumps([{"image": "example/a:1"}]))
    (tmp_path / "exception-targets.json").write_text(
        json.dumps([{"image": "example/b@sha256:" + "b" * 64}, {"image": "example/a:1"}])
    )

    FakeDocker(
        pull_fails=["example/a:1"],
        inspect=lambda image: {"RepoDigests": ["example/b@sha256:" + "c" * 64]},
    ).install(monkeypatch, publish_report)

    def run(args, **kwargs):
        if "image-scan" in args:
            return subprocess.CompletedProcess(args, 3)
        return subprocess.CompletedProcess(args, 0)

    scans = publish_report.scan(tmp_path, "arm64", run)

    records = [json.loads(line) for line in scans.read_text().splitlines()]
    assert [(r["image"], r["pulled"], r["exit_code"]) for r in records] == [
        ("example/a:1", False, -1),
        ("example/b@sha256:" + "b" * 64, True, 3),
    ]
    assert records[1]["resolved"] == "example/b@sha256:" + "c" * 64
    assert "could not pull example/a:1" in (tmp_path / "scans" / "0.log").read_text()


def test_each_release_binary_is_downloaded_and_scanned_as_a_directory(tmp_path):
    binary = "https://example.com/tool_1.0_linux_arm64.tar.gz"
    missing = "https://example.com/gone_linux_arm64"
    (tmp_path / "release-targets.json").write_text(
        json.dumps(
            [
                {"name": "tool", "binary": binary, "member": "tool"},
                {"name": "gone", "binary": missing, "member": ""},
            ]
        )
    )
    fetched = []

    def fetch(url, member, directory):
        if url == missing:
            raise OSError("404")
        fetched.append((url, member))
        (directory / member).write_bytes(b"binary")

    scanned = []

    def run(args, **kwargs):
        directory = args[args.index("--directory") + 1]
        scanned.append(sorted(p.name for p in __import__("pathlib").Path(directory).iterdir()))
        return subprocess.CompletedProcess(args, 1)

    scans = publish_report.scan(tmp_path, "arm64", run, fetch=fetch)

    records = [json.loads(line) for line in scans.read_text().splitlines()]
    assert [(r["image"], r["pulled"], r["exit_code"]) for r in records] == [
        (missing, False, -1),
        (binary, True, 1),
    ]
    assert fetched == [(binary, "tool")]
    assert scanned == [["tool"]]


def test_the_report_lists_each_step_result_and_warns_of_a_review_that_did_not_run(tmp_path):
    report = publish_report.write(
        tmp_path,
        arch="arm64",
        source="refs/tags/v0.3.0",
        results=[("Publish", "success"), ("Exception review targets", "failure (exit 2)")],
        extra=["- Release guards of example/repo: in place"],
    )

    text = report.read_text()
    assert text.startswith("# Image run report for linux/arm64\n")
    assert "- Source: refs/tags/v0.3.0\n- Publish: success\n" in text
    assert "- Exception review targets: failure (exit 2)" in text
    assert "- Release guards of example/repo: in place" in text
    assert "> The finding exception review did not run." in text


def test_an_image_target_that_names_paths_scans_only_those_artifacts(tmp_path, monkeypatch):
    (tmp_path / "release-targets.json").write_text(
        json.dumps([{"name": "c", "image": "example/c:2", "paths": ["/usr/bin/c", "/etc/c"]}])
    )
    (tmp_path / "exception-targets.json").write_text(json.dumps([{"image": "example/c:2"}]))
    FakeDocker(inspect=lambda image: {"RepoDigests": []}).install(monkeypatch, publish_report)
    calls = []

    def run(args, **kwargs):
        if "buildx" in args:
            calls.append((args, Path(args[args.index("--file") + 1]).read_text()))
            return subprocess.CompletedProcess(args, 0)
        calls.append((args, ""))
        return subprocess.CompletedProcess(args, 1)

    scans = publish_report.scan(tmp_path, "arm64", run)

    (build, dockerfile), (scan, _) = calls
    assert dockerfile == (
        "FROM example/c:2 AS upstream\nFROM scratch\n"
        "COPY --from=upstream /usr/bin/c /usr/bin/c\nCOPY --from=upstream /etc/c /etc/c\n"
    )
    assert build[build.index("--output") + 1].startswith("type=local,dest=")
    artifacts = build[build.index("--output") + 1].removeprefix("type=local,dest=")
    assert scan[scan.index("--directory") + 1] == artifacts
    [record] = [json.loads(line) for line in scans.read_text().splitlines()]
    assert (record["image"], record["pulled"], record["exit_code"]) == ("example/c:2", True, 1)
