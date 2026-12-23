"""Scan a container image for vulnerabilities before it leaves the workstation or the CI runner.

The Amazon Inspector SBOM generator, run from `docker/image-scan.Dockerfile` because it runs only
on Linux, inventories an image archive into a CycloneDX SBOM. The Inspector Scan API evaluates
the SBOM against the vulnerability data the ECR scan uses, so an image that fails here would fail
the scan gate a tenant pod's pull passes through. Nothing is pushed.

`inv image-scan --image REF` scans any image the local Docker holds or can pull, and
`inv publish-platform-images` scans every image before it pushes it. `--directory PATH` scans the
files under a directory instead, such as the release binaries the daily upstream check fetches.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from services import process

from scripts.docker_api import Docker, DockerError, Mount

LOG = "[image-scan]"
REPO_ROOT = Path(__file__).resolve().parent.parent
SCANNER_NAME = "agentic-dev-platform-image-scan"
SEVERITIES = ("low", "medium", "high", "critical")
# The Inspector Scan API rates a Dockerfile best-practice check `info`. An unscored vulnerability
# arrives as `none`, `unknown`, or `untriaged`, and blocks.
INFORMATIONAL = frozenset({"info", "informational"})
_SCAN_TIMEOUT_SECONDS = 1800
DIRECTORY_MOUNT = "/scan"

Runner = Callable[..., process.CompletedProcess[Any]]


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str
    # Each affected component as "path installed fixed", which locates the finding in the image.
    affects: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class ScanResult:
    image: str
    blocking: tuple[Finding, ...]
    accepted: tuple[Finding, ...]

    @property
    def passed(self) -> bool:
        return not self.blocking

    def describe(self) -> str:
        if self.passed:
            accepted = f", {len(self.accepted)} accepted by exception" if self.accepted else ""
            return f"{self.image} has no blocking finding{accepted}"
        listed = ", ".join(f"{f.id} ({f.severity})" for f in self.blocking[:10])
        more = len(self.blocking) - 10
        rest = f" and {more} more" if more > 0 else ""
        return f"{self.image} carries {len(self.blocking)} blocking finding(s): {listed}{rest}"

    def detail(self) -> list[str]:
        """Return one line per blocking finding and affected component."""
        return [
            f"{finding.id} ({finding.severity}) {affected}".rstrip()
            for finding in self.blocking
            for affected in finding.affects or ("",)
        ]


def scanner_image(arch: str, run: Runner = process.run) -> str:
    """Build the SBOM generator image into the local image store and return its reference."""
    from scripts.publish_platform_images import build_locally
    from scripts.publish_temporal_images import ImageSpec, content_hash

    spec = ImageSpec(SCANNER_NAME, "docker/image-scan.Dockerfile", ())
    image = f"{SCANNER_NAME}:{content_hash(spec, REPO_ROOT)}-{arch}"
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        present = docker.image(image) is not None
    if not present:
        build_locally([(spec, image, {})], arch, REPO_ROOT, run)
    return image


class ImageScanner:
    """Inventory a local image and evaluate it with the Inspector Scan API."""

    def __init__(
        self,
        session: Any,
        arch: str,
        *,
        block: str = "high",
        exceptions: Sequence[Any] = (),
        run: Runner = process.run,
        docker: Docker | None = None,
    ) -> None:
        self.session = session
        self.arch = arch
        self.passing = frozenset(SEVERITIES[: SEVERITIES.index(block.lower())]) | INFORMATIONAL
        self.exceptions = tuple(exceptions)
        self.run = run
        self.docker = docker
        self._scanner = ""

    def _generate(self, work: Path, volumes: Sequence[str], *arguments: str) -> dict[str, Any]:
        """Run the SBOM generator over the mounted volumes and return the SBOM it writes."""
        if not self._scanner:
            self._scanner = scanner_image(self.arch, self.run)
        mounts = [Mount(str(work), "/work")]
        for volume in volumes:
            source, target, *mode = volume.split(":")
            mounts.append(Mount(source, target, read_only=mode == ["ro"]))
        result = self._docker().run(
            self._scanner,
            [*arguments, "--outfile", "/work/sbom.json", "--disable-progress-bar", "--quiet"],
            mounts=mounts,
            user=f"{os.getuid()}:{os.getgid()}",
            pull=False,
        )
        if result.exit_code != 0:
            raise DockerError(
                f"the SBOM generator exited {result.exit_code}: {result.stderr.strip()}"
            )
        return json.loads((work / "sbom.json").read_text(encoding="utf-8"))

    def _docker(self) -> Docker:
        if self.docker is None:
            self.docker = Docker(timeout=_SCAN_TIMEOUT_SECONDS)
        return self.docker

    def sbom(self, image: str) -> dict[str, Any]:
        """Return the CycloneDX SBOM of an image the local Docker holds."""
        with tempfile.TemporaryDirectory(prefix="image-scan-") as directory:
            work = Path(directory)
            self._docker().save(image, work / "image.tar", f"linux/{self.arch}")
            return self._generate(work, (), "container", "--image", "/work/image.tar")

    def directory_sbom(self, path: Path) -> dict[str, Any]:
        """Return the CycloneDX SBOM of the files under a host directory, such as binaries."""
        with tempfile.TemporaryDirectory(prefix="image-scan-") as directory:
            return self._generate(
                Path(directory),
                (f"{path.resolve()}:{DIRECTORY_MOUNT}:ro",),
                "directory",
                "--path",
                DIRECTORY_MOUNT,
            )

    def findings(self, sbom: dict[str, Any]) -> list[Finding]:
        client = self.session.client("inspector-scan")
        document = client.scan_sbom(sbom=sbom, outputFormat="INSPECTOR")["sbom"]
        return [
            Finding(
                str(entry["id"]),
                str(entry.get("severity", "")).lower(),
                tuple(_affected(item) for item in entry.get("affects") or ()),
            )
            for entry in document.get("vulnerabilities") or []
        ]

    def scan(self, image: str, keys: Iterable[str] = ()) -> ScanResult:
        """Scan a local image, where `keys` name the digest references an exception may cite."""
        return self._result(image, self.sbom(image), keys)

    def scan_directory(self, path: Path) -> ScanResult:
        """Scan the files under a directory, which no image exception can cite."""
        return self._result(str(path), self.directory_sbom(path), ())

    def _result(self, subject: str, sbom: dict[str, Any], keys: Iterable[str]) -> ScanResult:
        from services.integration.image_policy import accepted, parse_reference

        references = [parse_reference(key) for key in keys]
        today = datetime.now(UTC).date()
        blocking, excepted = [], []
        for finding in _merged(self.findings(sbom)):
            if finding.severity in self.passing:
                continue
            if any(accepted(self.exceptions, ref, finding.id, today) for ref in references):
                excepted.append(finding)
            else:
                blocking.append(finding)
        return ScanResult(subject, tuple(blocking), tuple(excepted))


def _merged(findings: Iterable[Finding]) -> list[Finding]:
    """Return one finding per ID and severity, with every component it affects."""
    merged: dict[tuple[str, str], list[str]] = {}
    for finding in findings:
        affects = merged.setdefault((finding.id, finding.severity), [])
        affects.extend(item for item in finding.affects if item not in affects)
    return [Finding(i, s, tuple(a)) for (i, s), a in sorted(merged.items())]


def _affected(item: dict[str, Any]) -> str:
    if "file" in item:
        # A Dockerfile finding names the build instruction, not a package.
        return f"{item['file']} lines {item.get('lines', '')}".strip()
    installed = str(item.get("installed_version", ""))
    fixed = str(item.get("fixed_version", "") or "no fix")
    return " ".join(
        part for part in (str(item.get("path", "")), installed, f"fixed in {fixed}") if part
    )


def load_exceptions(path: str, scope: str = "platform") -> tuple[Any, ...]:
    """Parse an image_exceptions.yaml with the parser the pull gate and the review share."""
    if not path:
        return ()
    from services.integration.image_exceptions import load_file

    return load_file(path, scope)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", action="append", default=[], help="Image to scan.")
    parser.add_argument(
        "--directory", action="append", default=[], help="Directory of files, such as binaries."
    )
    parser.add_argument("--arch", default="arm64", help="Platform of the image to scan.")
    parser.add_argument(
        "--block-severity", default="high", choices=SEVERITIES, help="Lowest blocking severity."
    )
    parser.add_argument("--exceptions", default="", help="An image_exceptions.yaml to honour.")
    parser.add_argument("--region", default="", help="Inspector region. Defaults to AWS_REGION.")
    args = parser.parse_args(argv)
    if not args.image and not args.directory:
        parser.error("name an --image or a --directory to scan")

    import boto3

    from scripts.config import get_settings

    session = boto3.Session(region_name=args.region or get_settings().aws_region)
    scanner = ImageScanner(
        session,
        args.arch,
        block=args.block_severity,
        exceptions=load_exceptions(args.exceptions),
    )
    failed = 0
    results = [scanner.scan(image, [image]) for image in args.image]
    results += [scanner.scan_directory(Path(path)) for path in args.directory]
    for result in results:
        print(f"{LOG} {result.describe()}")
        for line in result.detail():
            print(f"{LOG}   {line}")
        failed += 0 if result.passed else 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
