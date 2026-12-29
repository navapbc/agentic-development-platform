"""Scan the upstream releases and excepted images, and write the image run report.

The publish workflow and the local publish run share these steps. `scan` pulls each image and
downloads each Go release binary the `*-targets.json` files in the report directory name, scans
it with `inv image-scan`, and records one line per image or binary in `scans.jsonl`. An image
target that names paths, the artifacts an image component's release stage copies onto the
hardened base, is scanned through those paths alone. A scan that
reports findings exits non-zero, which the record keeps rather than stopping on. `write` renders
`report.md` from the run's results, the upstream releases, the scans, the steps that apply and
smoke test an update when a newer release exists, the published image findings
`scripts.published_findings` wrote, and the finding exception review.
"""

from __future__ import annotations

import argparse
import contextlib
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from services import process

from scripts.docker_api import Docker, DockerError

SCANS = "scans.jsonl"
REPORT = "report.md"
PUBLISHED_FINDINGS = "published-findings.md"
SEMGREP_RULES = "semgrep-rules.md"
SUCCESS = "success"
Runner = Callable[..., Any]
APPLY_UPDATE = "\n".join(
    (
        "## Applying an update",
        "",
        "1. Set the newer version, and its checksum where the pin carries one, in "
        "`docker/al2023/versions.env`.",
        "2. On a workstation, run `inv k8s-reload`, then `inv smoke-test`.",
        "3. Publish with `inv publish-platform-images`, or tag a release for the publish workflow.",
        "4. Deploy with `inv aws-release --var-file greenfield.tfvars`, then run "
        "`inv aws-services-check`, `inv deployment-validate --platform`, and "
        "`inv deployment-validate --all-tenants`.",
    )
)


def _targets(report_dir: Path) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Return the images and the release binaries to scan.

    Each image maps to the artifact paths its scan is limited to, empty for the whole image, and
    each release binary URL to its archive member.
    """
    images: dict[str, tuple[str, ...]] = {}
    binaries: dict[str, str] = {}
    for path in sorted(report_dir.glob("*-targets.json")):
        for entry in json.loads(path.read_text(encoding="utf-8")):
            if "binary" in entry:
                binaries[str(entry["binary"])] = str(entry.get("member") or "")
            else:
                image = str(entry["image"])
                paths = tuple(str(item) for item in entry.get("paths") or ())
                images[image] = images.get(image) or paths
    return dict(sorted(images.items())), dict(sorted(binaries.items()))


def extract_artifacts(
    image: str, paths: Sequence[str], directory: Path, arch: str, run: Runner, output: Any
) -> Path:
    """Copy the paths out of a local image into `directory/artifacts` and return that directory."""
    dockerfile = directory / "Dockerfile"
    copies = "".join(f"COPY --from=upstream {path} {path}\n" for path in paths)
    dockerfile.write_text(f"FROM {image} AS upstream\nFROM scratch\n{copies}", encoding="utf-8")
    artifacts = directory / "artifacts"
    run(
        [
            "docker",
            "buildx",
            "build",
            "--platform",
            f"linux/{arch}",
            "--provenance=false",
            "--file",
            str(dockerfile),
            "--output",
            f"type=local,dest={artifacts}",
            str(directory),
        ],
        timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
        stdout=output,
        stderr=output,
        stdin=process.DEVNULL,
        check=True,
    )
    return artifacts


def fetch_binary(url: str, member: str, directory: Path) -> None:
    """Download a release, and unpack the member of an archive, into the directory."""
    import io
    import tarfile
    import zipfile

    import httpx

    response = httpx.get(url, follow_redirects=True, timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS)
    response.raise_for_status()
    name = Path(member or url.rsplit("/", 1)[-1]).name
    if url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            content = archive.read(member)
    elif url.endswith((".tar.gz", ".tgz")):
        with tarfile.open(fileobj=io.BytesIO(response.content)) as archive:
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError(f"{url} holds no file {member}")
            content = extracted.read()
    else:
        content = response.content
    (directory / name).write_bytes(content)


def _scan_command(arch: str, *subject: str) -> list[str]:
    return ["uv", "run", "--no-sync", "inv", "image-scan", *subject, "--arch", arch]


def scan(
    report_dir: Path,
    arch: str,
    run: Runner | None = None,
    cwd: Path | None = None,
    fetch: Callable[[str, str, Path], None] = fetch_binary,
) -> Path:
    """Pull and scan every target image and release binary, recording each in scans.jsonl."""
    run = run or process.run
    logs = report_dir / "scans"
    logs.mkdir(parents=True, exist_ok=True)
    records = []
    images, binaries = _targets(report_dir)
    for index, (image, paths) in enumerate(images.items()):
        log = logs / f"{index}.log"
        pulled, code, resolved = False, -1, ""
        with (
            log.open("w", encoding="utf-8") as output,
            Docker(timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS) as docker,
        ):
            try:
                docker.pull(image, f"linux/{arch}")
                pulled = True
            except DockerError as exc:
                output.write(f"could not pull {image}: {exc}\n")
            if pulled:
                digests = _repo_digests(docker, image)
                if digests:
                    resolved = f"{image.rpartition('@')[0] or image}@{digests[0].partition('@')[2]}"
                code = _scan_image(image, paths, arch, run, cwd, output)
                with contextlib.suppress(DockerError):
                    docker.remove_image(image)
        records.append(
            {
                "image": image,
                "pulled": pulled,
                "exit_code": code,
                "resolved": resolved,
                "log": str(log),
            }
        )
    for index, (url, member) in enumerate(binaries.items(), start=len(images)):
        records.append(_scan_binary(url, member, logs / f"{index}.log", arch, run, cwd, fetch))
    path = report_dir / SCANS
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def _scan_image(
    image: str, paths: Sequence[str], arch: str, run: Runner, cwd: Path | None, output: Any
) -> int:
    """Scan a pulled image, or only the artifact paths it holds when paths are named."""
    import tempfile

    options = {
        "timeout": process.LONG_COMMAND_TIMEOUT_SECONDS,
        "stdout": output,
        "stderr": output,
        "stdin": process.DEVNULL,
        "cwd": cwd,
        "check": False,
    }
    if not paths:
        return run(_scan_command(arch, "--image", image), **options).returncode
    with tempfile.TemporaryDirectory(prefix="release-artifacts-") as directory:
        output.write(f"scanning {', '.join(paths)} of {image}\n")
        output.flush()
        try:
            artifacts = extract_artifacts(image, paths, Path(directory), arch, run, output)
        except process.CalledProcessError as exc:
            output.write(f"could not copy the artifacts out of {image}: {exc}\n")
            return -1
        return run(_scan_command(arch, "--directory", str(artifacts)), **options).returncode


def _repo_digests(docker: Docker, image: str) -> list[str]:
    try:
        inspected = docker.image(image) or {}
    except DockerError:
        return []
    return list(inspected.get("RepoDigests") or [])


def _scan_binary(
    url: str,
    member: str,
    log: Path,
    arch: str,
    run: Runner,
    cwd: Path | None,
    fetch: Callable[[str, str, Path], None],
) -> dict[str, Any]:
    """Download one release binary and scan it, returning its scans.jsonl record."""
    import tempfile

    pulled, code = False, -1
    with log.open("w", encoding="utf-8") as output, tempfile.TemporaryDirectory() as directory:
        try:
            fetch(url, member, Path(directory))
            pulled = True
        except Exception as exc:  # noqa: BLE001  the record says the download failed
            output.write(f"could not download {url}: {exc}\n")
        if pulled:
            code = run(
                _scan_command(arch, "--directory", directory),
                timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
                stdout=output,
                stderr=output,
                stdin=process.DEVNULL,
                cwd=cwd,
                check=False,
            ).returncode
    return {"image": url, "pulled": pulled, "exit_code": code, "resolved": url, "log": str(log)}


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def write(
    report_dir: Path,
    *,
    arch: str,
    source: str,
    results: Sequence[tuple[str, str]],
    run_url: str = "",
    extra: Sequence[str] = (),
) -> Path:
    """Write report.md for the run, listing each (step, result) pair before the release review."""
    from scripts.upstream_releases import markdown, read_releases, read_scans

    lines = [f"# Image run report for linux/{arch}", ""]
    warnings = _read(report_dir / "warnings.md") or ""
    if warnings.strip():
        lines += [warnings.rstrip(), ""]
    lines.append(f"- Source: {source}")
    lines += [f"- {step}: {result}" for step, result in results]
    if run_url:
        lines.append(f"- Run: {run_url}")
    lines += [*extra, ""]
    try:
        lines.append(
            markdown(
                read_releases(report_dir / "releases.json"), read_scans(report_dir / SCANS)
            ).rstrip()
        )
        if any(release.newer for release in read_releases(report_dir / "releases.json")):
            lines += ["", APPLY_UPDATE]
    except (OSError, ValueError, KeyError) as exc:
        lines += ["> [!WARNING]", f"> The upstream release review could not be read. {exc}"]
    lines.append("")
    rules = _read(report_dir / SEMGREP_RULES)
    if rules is not None:
        lines += [rules.rstrip(), ""]
    findings = _read(report_dir / PUBLISHED_FINDINGS)
    if findings is not None:
        lines += [findings.rstrip(), ""]
    exceptions = _read(report_dir / "exceptions.md")
    if exceptions is not None:
        lines.append(exceptions.rstrip())
    else:
        lines += ["> [!WARNING]", "> The finding exception review did not run."]
    path = report_dir / REPORT
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    scanning = commands.add_parser("scan", help="Pull and scan every target image.")
    scanning.add_argument("--report-dir", type=Path, default=Path("image-report"))
    scanning.add_argument("--arch", required=True)
    writing = commands.add_parser("write", help="Write report.md for the run.")
    writing.add_argument("--report-dir", type=Path, default=Path("image-report"))
    writing.add_argument("--arch", required=True)
    writing.add_argument("--source", required=True)
    writing.add_argument(
        "--result", action="append", default=[], help="A step and its result, as step=result."
    )
    writing.add_argument("--run-url", default="")
    args = parser.parse_args(argv)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    if args.command == "scan":
        scan(args.report_dir, args.arch)
        return 0
    results = [tuple(entry.split("=", 1)) for entry in args.result]
    write(
        args.report_dir, arch=args.arch, source=args.source, results=results, run_url=args.run_url
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
