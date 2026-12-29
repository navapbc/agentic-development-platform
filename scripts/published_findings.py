"""Report the active critical, high, and unscored Inspector findings of each published image.

For every repository the publish run pushes to, it takes the newest image of the architecture,
the newest tag ending in `-<arch>`, and reads the active CRITICAL, HIGH, and UNTRIAGED findings
Amazon Inspector holds for that digest. UNTRIAGED is a vulnerability no source has scored yet. A
finding an unexpired platform exception accepts for the image is listed as accepted. An image
Inspector has not finished scanning is pending, never clean, and the review waits up to
`--wait-seconds` for its scans. The command writes `published-findings.md`
and `published-findings.json` into the report directory, and exits 1 when a finding no exception
accepts remains, or 2 when ECR or Inspector cannot be read or a scan is still pending, so the run
report flags it and a local publish run alerts.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from scripts.publish_report import PUBLISHED_FINDINGS as MARKDOWN

RECORD = "published-findings.json"
SEVERITIES = ("CRITICAL", "HIGH", "UNTRIAGED")
OPEN_EXIT = 1
UNREADABLE_EXIT = 2
POLL_SECONDS = 30


@dataclass(frozen=True)
class PublishedImage:
    """The newest published image of one repository for the architecture, with its findings."""

    name: str
    reference: str
    tag: str
    open: list[str] = field(default_factory=list)
    accepted: list[str] = field(default_factory=list)
    pending: str = ""


def newest_images(ecr: Any, repository: str, arch: str) -> tuple[str, str] | None:
    """Return the newest (tag, digest) whose tag ends in `-<arch>`, or None when none exists."""
    newest: tuple[datetime, str, str] | None = None
    paginator = ecr.get_paginator("describe_images")
    for page in paginator.paginate(repositoryName=repository, filter={"tagStatus": "TAGGED"}):
        for detail in page["imageDetails"]:
            tags = [tag for tag in detail.get("imageTags") or [] if tag.endswith(f"-{arch}")]
            if not tags:
                continue
            pushed = detail["imagePushedAt"]
            if newest is None or pushed > newest[0]:
                newest = (pushed, sorted(tags)[0], detail["imageDigest"])
    return (newest[1], newest[2]) if newest else None


def scan_pending(inspector: Any, resource: str) -> str:
    """Return why Inspector has no completed scan of the resource, or an empty string."""
    criteria = {"resourceId": [{"comparison": "EQUALS", "value": resource}]}
    covered = inspector.list_coverage(filterCriteria=criteria).get("coveredResources") or []
    status = (covered[0].get("scanStatus") or {}) if covered else {}
    if status.get("statusCode") == "ACTIVE" and status.get("reason") == "SUCCESSFUL":
        return ""
    return status.get("reason") or "no scan recorded"


def active_findings(inspector: Any, resource: str) -> set[str]:
    """Return the IDs of the active findings of the review's severities for the resource."""
    criteria = {
        "resourceId": [{"comparison": "EQUALS", "value": resource}],
        "findingStatus": [{"comparison": "EQUALS", "value": "ACTIVE"}],
        "severity": [{"comparison": "EQUALS", "value": level} for level in SEVERITIES],
    }
    found: set[str] = set()
    paginator = inspector.get_paginator("list_findings")
    for page in paginator.paginate(filterCriteria=criteria):
        for finding in page.get("findings") or []:
            details = finding.get("packageVulnerabilityDetails") or {}
            found.add(str(details.get("vulnerabilityId") or finding.get("title") or "unknown"))
    return found


def review(
    ecr: Any,
    inspector: Any,
    *,
    registry: str,
    partition: str,
    names: Iterable[str],
    name_prefix: str,
    arch: str,
    exceptions: Sequence[Any],
    today: date,
) -> list[PublishedImage]:
    """Return the newest published image of each name with its open and accepted findings."""
    from services.integration.image_policy import accepted, parse_reference

    account, _, rest = registry.partition(".dkr.ecr.")
    region = rest.split(".", 1)[0]
    reviewed = []
    for name in sorted(names):
        repository = f"{name_prefix}/{name}" if name_prefix else name
        newest = newest_images(ecr, repository, arch)
        if newest is None:
            continue
        tag, digest = newest
        reference = f"{registry}/{repository}@{digest}"
        resource = f"arn:{partition}:ecr:{region}:{account}:repository/{repository}/{digest}"
        pending = scan_pending(inspector, resource)
        if pending:
            reviewed.append(
                PublishedImage(name=name, reference=reference, tag=tag, pending=pending)
            )
            continue
        image = parse_reference(reference)
        findings = sorted(active_findings(inspector, resource))
        kept = [finding for finding in findings if accepted(exceptions, image, finding, today)]
        reviewed.append(
            PublishedImage(
                name=name,
                reference=reference,
                tag=tag,
                open=[finding for finding in findings if finding not in kept],
                accepted=kept,
            )
        )
    return reviewed


def markdown(images: Sequence[PublishedImage], arch: str) -> str:
    """Render the review, listing each pending scan and each image with a finding."""
    lines = [f"## Published image findings for linux/{arch}", ""]
    pending = [image for image in images if image.pending]
    if pending:
        waiting = ", ".join(f"{image.name} `{image.tag}` ({image.pending})" for image in pending)
        lines += [
            "> [!WARNING]",
            f"> Amazon Inspector has not finished scanning {waiting}, so their findings are not "
            "reviewed.",
            "",
        ]
    flagged = [image for image in images if image.open or image.accepted]
    if not flagged and not pending:
        lines.append(
            f"No active {', '.join(SEVERITIES)} finding in the newest image of any of the "
            f"{len(images)} published repositories."
        )
    if flagged:
        lines += [
            "| Image | Tag | Open findings | Accepted findings |",
            "| --- | --- | --- | --- |",
        ]
        for image in flagged:
            lines.append(
                f"| {image.name} | `{image.tag}` | {', '.join(image.open) or 'none'} | "
                f"{', '.join(image.accepted) or 'none'} |"
            )
    if any(image.open for image in images):
        lines += [
            "",
            "Rebuild each image with an open finding on a patched base and publish it, or accept "
            "the finding in the platform exceptions file with a reason and an expiry.",
        ]
    return "\n".join(lines) + "\n"


def unreadable(report_dir: Path, arch: str, error: Exception) -> int:
    (report_dir / MARKDOWN).write_text(
        f"## Published image findings for linux/{arch}\n\n> [!WARNING]\n"
        f"> ECR or Amazon Inspector could not be read, so no finding was reviewed. {error}\n",
        encoding="utf-8",
    )
    return UNREADABLE_EXIT


def write(report_dir: Path, images: Sequence[PublishedImage], arch: str) -> int:
    """Write the review into the report directory, returning the command's exit code."""
    (report_dir / MARKDOWN).write_text(markdown(images, arch), encoding="utf-8")
    (report_dir / RECORD).write_text(
        json.dumps([asdict(image) for image in images], indent=2) + "\n", encoding="utf-8"
    )
    if any(image.open for image in images):
        return OPEN_EXIT
    return UNREADABLE_EXIT if any(image.pending for image in images) else 0


def _published_names() -> list[str]:
    from scripts.publish_platform_images import PUBLISH_GROUPS

    return sorted({name for names in PUBLISH_GROUPS.values() for name in names})


def main(argv: Sequence[str] | None = None, clients: Mapping[str, Any] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--report-dir", type=Path, default=Path("image-report"))
    parser.add_argument("--arch", required=True)
    parser.add_argument("--name-prefix", default="agentic-platform")
    parser.add_argument("--exceptions", default="", help="A local platform exceptions file.")
    parser.add_argument(
        "--wait-seconds",
        type=int,
        default=900,
        help="How long to wait for Inspector to finish scanning newly pushed images.",
    )
    args = parser.parse_args(argv)
    args.report_dir.mkdir(parents=True, exist_ok=True)

    from botocore.exceptions import BotoCoreError, ClientError
    from services.integration.credentials import ConfigError
    from services.integration.image_exceptions import platform_exceptions

    from scripts.config import get_settings

    try:
        if clients is None:
            import boto3

            session = boto3.Session()
            clients = {name: session.client(name) for name in ("sts", "ecr", "inspector2")}
        identity = clients["sts"].get_caller_identity()
        partition = identity["Arn"].split(":")[1]
        region = clients["ecr"].meta.region_name
        registry = f"{identity['Account']}.dkr.ecr.{region}.amazonaws.com"
        exceptions = platform_exceptions(get_settings(), args.exceptions)
        deadline = time.monotonic() + args.wait_seconds
        while True:
            images = review(
                clients["ecr"],
                clients["inspector2"],
                registry=registry,
                partition=partition,
                names=_published_names(),
                name_prefix=args.name_prefix,
                arch=args.arch,
                exceptions=exceptions,
                today=datetime.now(UTC).date(),
            )
            if not any(image.pending for image in images) or time.monotonic() >= deadline:
                break
            time.sleep(POLL_SECONDS)
    except (BotoCoreError, ClientError, ConfigError) as exc:
        return unreadable(args.report_dir, args.arch, exc)
    code = write(args.report_dir, images, args.arch)
    print((args.report_dir / MARKDOWN).read_text(encoding="utf-8"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
