"""The daily review reports the open Inspector findings of the newest published images."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

from scripts import publish_report, published_findings
from services.integration.image_policy import FindingException

REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
OLD = "sha256:" + "1" * 64
NEW = "sha256:" + "2" * 64
TODAY = date(2026, 12, 10)


class _Ecr:
    meta = type("Meta", (), {"region_name": "us-east-1"})()

    def get_paginator(self, operation):
        assert operation == "describe_images"
        return self

    def paginate(self, repositoryName, filter):
        if repositoryName != "agentic-platform/clickhouse":
            return [{"imageDetails": []}]
        pushed = datetime(2026, 12, 1, tzinfo=UTC)
        return [
            {
                "imageDetails": [
                    {"imageTags": ["0.3.0-a-arm64"], "imageDigest": OLD, "imagePushedAt": pushed},
                    {
                        "imageTags": ["0.3.0-b-arm64"],
                        "imageDigest": NEW,
                        "imagePushedAt": pushed + timedelta(days=1),
                    },
                    {
                        "imageTags": ["0.3.0-c-amd64"],
                        "imageDigest": "sha256:" + "3" * 64,
                        "imagePushedAt": pushed + timedelta(days=2),
                    },
                ]
            }
        ]


class _Inspector:
    def __init__(self, scan: dict | None = None) -> None:
        self.resources: list[str] = []
        self.scan = scan or {"statusCode": "ACTIVE", "reason": "SUCCESSFUL"}

    def list_coverage(self, filterCriteria):
        return {"coveredResources": [{"scanStatus": self.scan}]}

    def get_paginator(self, operation):
        assert operation == "list_findings"
        return self

    def paginate(self, filterCriteria):
        assert [c["value"] for c in filterCriteria["severity"]] == ["CRITICAL", "HIGH", "UNTRIAGED"]
        assert filterCriteria["findingStatus"] == [{"comparison": "EQUALS", "value": "ACTIVE"}]
        self.resources.append(filterCriteria["resourceId"][0]["value"])
        findings = [
            {"packageVulnerabilityDetails": {"vulnerabilityId": "CVE-2026-1"}},
            {"packageVulnerabilityDetails": {"vulnerabilityId": "CVE-2026-2"}},
        ]
        return [{"findings": findings}]


def _review(exceptions=(), inspector=None):
    inspector = inspector or _Inspector()
    images = published_findings.review(
        _Ecr(),
        inspector,
        registry=REGISTRY,
        partition="aws",
        names=["clickhouse", "semgrep"],
        name_prefix="agentic-platform",
        arch="arm64",
        exceptions=exceptions,
        today=TODAY,
    )
    return images, inspector


def test_the_newest_image_of_the_architecture_reports_each_finding_no_exception_accepts(tmp_path):
    accepted = FindingException(
        image=f"{REGISTRY}/agentic-platform/clickhouse@{NEW}",
        findings=("CVE-2026-2",),
        reason="no fix released",
        expires=TODAY,
    )

    images, inspector = _review([accepted])

    assert inspector.resources == [
        f"arn:aws:ecr:us-east-1:123456789012:repository/agentic-platform/clickhouse/{NEW}"
    ]
    [image] = images
    assert (image.tag, image.open, image.accepted) == (
        "0.3.0-b-arm64",
        ["CVE-2026-1"],
        ["CVE-2026-2"],
    )
    assert published_findings.write(tmp_path, images, "arm64") == published_findings.OPEN_EXIT
    assert (
        "| clickhouse | `0.3.0-b-arm64` | CVE-2026-1 | CVE-2026-2 |"
        in (tmp_path / publish_report.PUBLISHED_FINDINGS).read_text()
    )
    assert json.loads((tmp_path / published_findings.RECORD).read_text())[0]["open"] == [
        "CVE-2026-1"
    ]


def test_an_expired_exception_accepts_nothing():
    expired = FindingException(
        image=f"{REGISTRY}/agentic-platform/clickhouse@{NEW}",
        findings=("CVE-2026-2",),
        reason="no fix released",
        expires=TODAY - timedelta(days=1),
    )

    [image], _ = _review([expired])

    assert image.open == ["CVE-2026-1", "CVE-2026-2"]


def test_an_unreadable_registry_exits_with_the_unreadable_code_and_says_so(tmp_path):
    from botocore.exceptions import EndpointConnectionError

    class _Sts:
        def get_caller_identity(self):
            raise EndpointConnectionError(endpoint_url="https://sts.amazonaws.com")

    code = published_findings.main(
        ["--report-dir", str(tmp_path), "--arch", "arm64"], clients={"sts": _Sts()}
    )

    assert code == published_findings.UNREADABLE_EXIT
    assert "could not be read" in (tmp_path / publish_report.PUBLISHED_FINDINGS).read_text()


def test_the_run_report_holds_the_findings_and_the_update_steps_when_a_release_is_newer(tmp_path):
    (tmp_path / publish_report.PUBLISHED_FINDINGS).write_text("## Published image findings\n")
    release = {
        "component": "clickhouse",
        "repository": "ClickHouse/ClickHouse",
        "pin": "CLICKHOUSE_IMAGE",
        "pinned": "26.9",
        "newest": "26.10",
        "newer": True,
    }
    (tmp_path / "releases.json").write_text(json.dumps([release]))

    report = publish_report.write(tmp_path, arch="arm64", source="refs/tags/v0.3.0", results=[])

    text = report.read_text()
    assert "## Applying an update" in text
    assert "`inv aws-services-check`" in text
    assert "## Published image findings" in text


def test_an_image_inspector_has_not_finished_scanning_is_pending_and_never_clean(tmp_path):
    pending = _Inspector({"statusCode": "ACTIVE", "reason": "PENDING_INITIAL_SCAN"})

    [image], _ = _review(inspector=pending)

    assert (image.pending, image.open) == ("PENDING_INITIAL_SCAN", [])
    assert published_findings.write(tmp_path, [image], "arm64") == (
        published_findings.UNREADABLE_EXIT
    )
    text = (tmp_path / publish_report.PUBLISHED_FINDINGS).read_text()
    assert "has not finished scanning clickhouse `0.3.0-b-arm64` (PENDING_INITIAL_SCAN)" in text
    assert "No active" not in text
