"""Compare the vulnerability findings of an image component's release with those of its build.

`scripts.build_capacity` refuses a component in build mode when the Docker host lacks the memory
its build needs, and the refusal lists the findings the pinned release carries that a build from
source would remove. The release side is the set of artifacts the Dockerfile's `<name>-release`
stage copies from the pinned upstream image, exported to a directory as the daily upstream check
exports them. The build side is the Dockerfile's `<name>-build-inputs` stage, built on the hardened
base and exported to a directory. It holds the binaries the build compiles and the pruned lockfile
and package manifests of the application, without running the application's compile. The Amazon
Inspector SBOM generator inventories each directory, reading the npm packages of a pnpm lockfile,
and the Inspector Scan API evaluates each inventory, as `scripts.image_scan` describes.

A release finding whose ID the build inputs do not carry is one the build fixes. The lockfile also
lists development packages, so a finding that only a development package carries counts as carried
by both, and the fixed set is a lower bound. When the comparison cannot run, the section says the
findings are unknown, gives the reason, and names the command that runs it on demand.

`inv image-mode-findings --component NAME` prints the same section.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TextIO

from services import process

from scripts import base_versions
from scripts.image_scan import DIRECTORY_MOUNT, INFORMATIONAL, Finding, ImageScanner, _merged
from scripts.publish_platform_images import (
    IMAGE_COMPONENTS,
    REPO_ROOT,
    build_context,
    build_inputs_stage,
)
from scripts.publish_temporal_images import BUILD_TIMEOUT_SECONDS, PLATFORMS

LOG = "[build-mode-findings]"
SEVERITY_ORDER = ("critical", "high", "medium", "low")
Runner = Callable[..., Any]


class Scanner(Protocol):
    """The part of `ImageScanner` that inventories a directory and evaluates the inventory."""

    def directory_sbom(self, path: Path) -> dict[str, Any]: ...

    def findings(self, sbom: dict[str, Any]) -> list[Finding]: ...


class ComparisonError(RuntimeError):
    """The findings of a component's release and build cannot be compared."""


@dataclass(frozen=True)
class Comparison:
    """The release findings the build inputs do not carry, and how many findings both carry."""

    fixed: tuple[Finding, ...]
    shared: int


def compare(release: Iterable[Finding], build: Iterable[Finding]) -> Comparison:
    """Return the release findings, by ID, that the build inputs do not carry, highest first."""
    carried = {finding.id for finding in build if finding.severity not in INFORMATIONAL}
    scored = [finding for finding in _merged(release) if finding.severity not in INFORMATIONAL]
    fixed = sorted((finding for finding in scored if finding.id not in carried), key=_rank)
    shared = {finding.id for finding in scored if finding.id in carried}
    return Comparison(tuple(fixed), len(shared))


def _rank(finding: Finding) -> tuple[int, str]:
    severity = finding.severity
    order = SEVERITY_ORDER.index(severity) if severity in SEVERITY_ORDER else len(SEVERITY_ORDER)
    return order, finding.id


def command(name: str, arch: str) -> str:
    return f"inv image-mode-findings --component {name} --arch {arch}"


def render(name: str, arch: str, comparison: Comparison | None, reason: str = "") -> list[str]:
    """Return the lines of the section, or the lines that say why the findings are unknown."""
    title = f"Release findings the build fixes ({name}, {PLATFORMS.get(arch, arch)})"
    if comparison is None:
        return [f"{title}: unknown", f"  Reason: {reason}", f"  Command: {command(name, arch)}"]
    lines = [f"{title}:"]
    if not comparison.fixed:
        lines.append("  The release carries no finding the build removes.")
    for finding in comparison.fixed:
        lines.append(f"  {finding.id} ({finding.severity or 'unscored'})")
        lines.extend(f"      {affected}" for affected in finding.affects)
    lines.append(f"  The release and the build inputs both carry {comparison.shared} finding(s).")
    return lines


def _reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if text.endswith(".") else f"{text}."


def _log_tail(output: TextIO) -> str:
    output.flush()
    lines = Path(output.name).read_text(encoding="utf-8", errors="replace").splitlines()
    return " ".join(lines[-1].split()) if lines else "no output"


def _session(region: str = "") -> Any:
    import boto3

    from scripts.config import get_settings

    return boto3.Session(region_name=region or get_settings().aws_region)


def _scanned(scanner: Scanner, directory: Path) -> list[Finding]:
    """Scan a directory, naming each affected file by its path in the image."""
    return [
        Finding(f.id, f.severity, tuple(a.removeprefix(DIRECTORY_MOUNT) for a in f.affects))
        for f in _merged(scanner.findings(scanner.directory_sbom(directory)))
    ]


def release_findings(
    name: str, arch: str, scanner: Scanner, root: Path, run: Runner, work: Path
) -> list[Finding]:
    """Scan the artifacts the release stage copies from the pinned upstream image."""
    from scripts.publish_report import extract_artifacts
    from scripts.upstream_releases import release_artifacts

    spec, upstream_key = IMAGE_COMPONENTS[name]
    paths = release_artifacts(name, root)
    if not paths:
        raise ComparisonError(f"{spec.dockerfile} has no {name}-release stage to export.")
    upstream = base_versions.load(root / "docker" / "al2023" / "versions.env")[upstream_key]
    log = work / "release.log"
    directory = work / "release"
    directory.mkdir()
    with log.open("w", encoding="utf-8") as output:
        try:
            artifacts = extract_artifacts(upstream, paths, directory, arch, run, output)
        except (process.CalledProcessError, process.TimeoutExpired) as exc:
            raise ComparisonError(
                f"the export of {', '.join(paths)} from {upstream} failed ({_log_tail(output)})"
            ) from exc
    return _scanned(scanner, artifacts)


def build_input_findings(
    name: str, arch: str, scanner: Scanner, root: Path, run: Runner, work: Path
) -> list[Finding]:
    """Build the `<name>-build-inputs` stage on the hardened base and scan what it holds."""
    from scripts.al2023_base import Base

    spec = IMAGE_COMPONENTS[name][0]
    target = f"{name}-build-inputs"
    destination = work / "build"
    log = work / "build.log"
    with build_context(root) as context:
        dockerfile = (context / spec.dockerfile).read_text(encoding="utf-8")
        if not build_inputs_stage(dockerfile, name):
            raise ComparisonError(f"{spec.dockerfile} has no {target} stage to build.")
        arguments = Base(arch, run).build_args(context, dockerfile)
        build = [
            "docker",
            "buildx",
            "build",
            "--platform",
            PLATFORMS[arch],
            "--provenance=false",
            *(
                part
                for key, value in arguments.items()
                for part in ("--build-arg", f"{key}={value}")
            ),
            "--file",
            str(context / spec.dockerfile),
            "--target",
            target,
            "--output",
            f"type=local,dest={destination}",
            str(context),
        ]
        with log.open("w", encoding="utf-8") as output:
            try:
                run(
                    build,
                    timeout=BUILD_TIMEOUT_SECONDS,
                    stdout=output,
                    stderr=output,
                    stdin=process.DEVNULL,
                    check=True,
                )
            except (process.CalledProcessError, process.TimeoutExpired) as exc:
                raise ComparisonError(
                    f"the build of the {target} stage failed ({_log_tail(output)})"
                ) from exc
    return _scanned(scanner, destination)


def compare_modes(
    name: str,
    arch: str,
    root: Path = REPO_ROOT,
    session: Any = None,
    run: Runner | None = None,
    scanner: Scanner | None = None,
    region: str = "",
) -> Comparison:
    """Scan the release artifacts and the build inputs of `name` and compare their findings."""
    if name not in IMAGE_COMPONENTS:
        raise ComparisonError(f"{name} is no image component.")
    run = run or process.run
    if scanner is None:
        session = session or _session(region)
        if session.get_credentials() is None:
            raise ComparisonError("no AWS credentials are available for the Inspector Scan API.")
        scanner = ImageScanner(session, arch, run=run)
    with tempfile.TemporaryDirectory(prefix="build-mode-findings-") as directory:
        work = Path(directory)
        release = release_findings(name, arch, scanner, root, run, work)
        build = build_input_findings(name, arch, scanner, root, run, work)
    return compare(release, build)


def outcome(name: str, arch: str, **options: Any) -> tuple[Comparison | None, str]:
    """Return the comparison of `name`, or None and the reason it could not run."""
    print(
        f"{LOG} comparing the findings of the {name} release and build inputs for "
        f"{PLATFORMS.get(arch, arch)}, which takes several minutes",
        flush=True,
    )
    try:
        return compare_modes(name, arch, **options), ""
    except Exception as exc:
        return None, _reason(exc)


def section(name: str, arch: str = "", **options: Any) -> list[str]:
    """Return the section that lists the release findings the build of `name` would fix.

    `options` are those of `compare_modes`. Any failure leaves the section in place, stating
    that the findings are unknown and why.
    """
    from scripts.k8s_cluster import local_arch

    arch = arch or local_arch()
    return render(name, arch, *outcome(name, arch, **options))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--component", required=True, choices=sorted(IMAGE_COMPONENTS), help="Image component."
    )
    parser.add_argument(
        "--arch", default="", help="Platform of the images, the Docker host's by default."
    )
    parser.add_argument("--region", default="", help="Inspector region. Defaults to AWS_REGION.")
    args = parser.parse_args(argv)
    from scripts.k8s_cluster import local_arch

    arch = args.arch or local_arch()
    comparison, reason = outcome(args.component, arch, region=args.region)
    print("\n".join(render(args.component, arch, comparison, reason)))
    return 0 if comparison is not None else 1


if __name__ == "__main__":
    sys.exit(main())
