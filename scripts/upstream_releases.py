"""Report the newest upstream release of each component `docker/al2023/versions.env` pins.

A Go command built from source, or an image component in build mode, returns to the upstream
release once that release scans clean. `check` reads the newest release of each pinned component
from the GitHub releases API, from go.dev for Go, or from the Go module proxy for a module pinned
by its pseudo-version, and writes the result with the release binaries and the upstream images
the daily `publish-images` run scans with `inv image-scan`. An image component whose Dockerfile
has a release stage is scanned through the artifacts that stage copies onto the hardened base,
the way a Go command is scanned through its release binary, so the upstream image's own operating
system packages do not count. `report` renders the result and those scans as markdown. A release
the check cannot read is recorded with its error and never fails the run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from scripts import base_versions

REPO_ROOT = base_versions.REPO_ROOT
GO_FEED = "go.dev"
GITHUB_API = "https://api.github.com"
GO_DOWNLOADS = "https://go.dev/dl/?mode=json"
GO_MODULE_PROXY = "proxy.golang.org"
NPM_REGISTRY = "registry.npmjs.org"
# Amazon Linux 2023 publishes no GitHub release. Each release is an image tag in ECR Public, which
# answers a tag list with an anonymous pull token.
AL2023_FEED = "public.ecr.aws/amazonlinux/amazonlinux"
AL2023_PULL_AUTH = "https://public.ecr.aws/token/?scope=repository:amazonlinux/amazonlinux:pull"
AL2023_TAGS = "https://public.ecr.aws/v2/amazonlinux/amazonlinux/tags/list?n=1000"
_AL2023_RELEASE_TAG = re.compile(r"(2023\.\d+\.\d{8})\.\d+")
_STABLE_TAG = re.compile(r"v?\d+(?:\.\d+)+")
_NPM_STABLE = re.compile(r"\d+\.\d+\.\d+")
_RATE_LIMITED = (403, 429)
_FETCH_ATTEMPTS = 4
BUILD = "build"
RELEASE = "release"
SOURCE = "source"
CLEAN = "clean"
FINDINGS = "findings"
UNAVAILABLE = "unavailable"
ERROR = "error"
_FETCH_TIMEOUT_SECONDS = 20.0
_VERSION = re.compile(r"\d+(?:\.\d+)+")
_MODULE_RELEASE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_PSEUDO_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)-(?:[0-9A-Za-z.-]*\.)?(\d{14})-[0-9a-f]{12}")
_FINDING_LINE = re.compile(
    r"^\[image-scan\] {3}(?P<id>\S+) \((?!info\)|informational\))\w*\)", re.M
)

Fetch = Callable[[str], Any]


@dataclass(frozen=True)
class Component:
    name: str
    repository: str
    # The versions.env key that holds the version, or an image reference tagged with it.
    pin: str
    # <prefix>_MODE selects release or source, and <prefix>_IMAGE_MODE selects release or build.
    prefix: str = ""
    image_pin: str = ""

    @property
    def upstream_image_pin(self) -> str:
        return self.image_pin or (f"{self.prefix}_UPSTREAM_IMAGE" if self.prefix else "")


COMPONENTS = (
    Component("al2023", AL2023_FEED, "AL2023_RELEASE"),
    Component("go", GO_FEED, "GO_VERSION"),
    Component("uv", "astral-sh/uv", "UV_IMAGE"),
    Component("kubectl", "kubernetes/kubernetes", "KUBECTL_VERSION", "KUBECTL"),
    Component("helm", "helm/helm", "HELM_VERSION", "HELM"),
    Component("opa", "open-policy-agent/opa", "OPA_VERSION", "OPA"),
    Component(
        "otel-collector", "open-telemetry/opentelemetry-collector-releases", "OTEL_COLLECTOR_IMAGE"
    ),
    Component("notation", "notaryproject/notation", "NOTATION_VERSION", "NOTATION"),
    Component("scip", f"{GO_MODULE_PROXY}/github.com/scip-code/scip", "SCIP_VERSION", "SCIP"),
    Component("terraform-ls", "hashicorp/terraform-ls", "TERRAFORM_LS_VERSION", "TERRAFORM_LS"),
    Component("zoekt", f"{GO_MODULE_PROXY}/github.com/sourcegraph/zoekt", "ZOEKT_VERSION"),
    Component("scip-java", "sourcegraph/scip-java", "SCIP_JAVA_VERSION"),
    Component("scip-ruby", "sourcegraph/scip-ruby", "SCIP_RUBY_VERSION"),
    Component("scip-python", "sourcegraph/scip-python", "SCIP_PYTHON_VERSION"),
    Component("scip-typescript", "sourcegraph/scip-typescript", "SCIP_TYPESCRIPT_VERSION"),
    Component("typescript", f"{NPM_REGISTRY}/typescript", "TYPESCRIPT_VERSION"),
    Component("phpactor", "phpactor/phpactor", "PHPACTOR_VERSION"),
    Component("ast-grep", "ast-grep/ast-grep", "AST_GREP_VERSION"),
    Component("tini", "krallin/tini", "TINI_VERSION"),
    Component("dumb-init", "Yelp/dumb-init", "DUMB_INIT_VERSION"),
    Component("golang-migrate", "golang-migrate/migrate", "GOLANG_MIGRATE_VERSION"),
    Component("rust", "rust-lang/rust", "RUST_VERSION"),
    Component("cargo-about", "EmbarkStudios/cargo-about", "CARGO_ABOUT_VERSION"),
    Component("cargo-auditable", "rust-secure-code/cargo-auditable", "CARGO_AUDITABLE_VERSION"),
    Component("openscap", "OpenSCAP/openscap", "OPENSCAP_VERSION"),
    Component("scap-security-guide", "ComplianceAsCode/content", "SSG_VERSION"),
    Component("trivy", "aquasecurity/trivy", "TRIVY_VERSION", "TRIVY"),
    Component("osv-scanner", "google/osv-scanner", "OSV_SCANNER_VERSION", "OSV_SCANNER"),
    Component("semgrep", "semgrep/semgrep", "SEMGREP_UPSTREAM_IMAGE", "SEMGREP"),
    Component(
        "clickhouse", "ClickHouse/ClickHouse", "CLICKHOUSE_IMAGE", "CLICKHOUSE", "CLICKHOUSE_IMAGE"
    ),
    Component("litellm", "BerriAI/litellm", "LITELLM_VERSION", "LITELLM"),
    Component("langfuse-web", "langfuse/langfuse", "LANGFUSE_VERSION", "LANGFUSE_WEB"),
    Component("langfuse-worker", "langfuse/langfuse", "LANGFUSE_VERSION", "LANGFUSE_WORKER"),
    Component("prisma", f"{NPM_REGISTRY}/prisma", "LANGFUSE_PRISMA_VERSION"),
    Component("agent-sandbox", "kubernetes-sigs/agent-sandbox", "AGENT_SANDBOX_VERSION"),
    Component("temporal", "temporalio/temporal", "TEMPORAL_VERSION"),
    Component("temporal-cli", "temporalio/cli", "TEMPORAL_CLI_VERSION"),
    Component("temporal-ui", "temporalio/ui", "TEMPORAL_UI_VERSION"),
)


@dataclass(frozen=True)
class Release:
    component: str
    repository: str
    pin: str
    pinned: str
    newest: str = ""
    # The pin's value at the newest release, in the pin's own format.
    target: str = ""
    url: str = ""
    newer: bool = False
    prefix: str = ""
    mode: str = ""
    image_mode: str = ""
    upstream_image: str = ""
    image_pin: str = ""
    # The upstream image the run scans, at the newest release when one is known.
    scan_image: str = ""
    # The newest release binary of a Go command the run scans, and its path inside the archive.
    scan_binary: str = ""
    scan_member: str = ""
    # The paths an image component's release stage copies from the upstream image, which the run
    # scans in place of the whole image. Empty for a component with no release stage.
    scan_paths: tuple[str, ...] = ()
    error: str = ""

    def advice(self) -> str:
        if self.error:
            return f"The release check failed. {self.error}"
        if _key(self.newest) is None or _key(self.pinned) is None:
            return f"{self.pinned} and {self.newest or 'the release'} do not compare as versions."
        built = [
            label
            for label, mode in (
                ("binary", self.mode == SOURCE),
                ("image", self.image_mode == BUILD),
            )
            if mode
        ]
        if not self.newer:
            if built:
                return (
                    f"The pin is the newest release. The platform builds its {' and '.join(built)}."
                )
            return "The pin is the newest release."
        steps = []
        if self.mode == SOURCE:
            steps.append(
                f"Try {self.prefix}_MODE=release with {self.pin}={self.target}, which installs "
                "the upstream binary, if the scan of the release binary below is clean."
            )
        if self.image_mode == BUILD and self.scan_paths:
            steps.append(
                f"Try {self.prefix}_IMAGE_MODE=release if the scan of the upstream image's "
                "artifacts below is clean."
            )
        if self.image_mode == RELEASE:
            raise_pins = (
                self.image_pin
                if self.pin == self.image_pin
                else f"{self.pin} to {self.target or self.newest} and {self.image_pin}"
            )
            steps.append(
                f"Raise {raise_pins} to the newest upstream image if the scan of its artifacts "
                "below is clean."
            )
        if not steps:
            steps.append(
                f"Raise {self.pin} to {self.target or self.newest} and refresh the checksums "
                "or digest pinned with it."
            )
        return " ".join(["A newer release exists.", *steps])


@dataclass(frozen=True)
class Scan:
    image: str
    status: str
    findings: tuple[str, ...] = ()
    # The digest reference the pull resolved, which a release-mode pin names.
    resolved: str = ""
    log: str = ""

    @property
    def completed(self) -> bool:
        return self.status in (CLEAN, FINDINGS)

    def describe(self) -> str:
        if self.status == CLEAN:
            return f"Clean at {self.resolved or self.image}."
        if self.status == FINDINGS:
            listed = ", ".join(self.findings[:10])
            more = len(self.findings) - 10
            rest = f" and {more} more" if more > 0 else ""
            return f"{len(self.findings)} blocking finding(s), {listed}{rest}."
        if self.status == UNAVAILABLE:
            return f"Not scanned, because the pull failed. See `{self.log}`."
        return f"The scan failed. See `{self.log}`."


def version_of(text: str) -> str:
    """Return the dotted version a tag or pin carries, such as 1.37.2 from v1.37.2."""
    match = _VERSION.search(text)
    return match.group(0) if match else ""


def _key(text: str) -> tuple[int, ...] | None:
    version = version_of(text)
    return tuple(int(part) for part in version.split(".")) if version else None


def is_newer(newest: str, pinned: str) -> bool:
    newest_key, pinned_key = _key(newest), _key(pinned)
    return newest_key is not None and pinned_key is not None and newest_key > pinned_key


def module_key(version: str) -> tuple[int, ...] | None:
    """Return a sort key that orders a pseudo-version by commit time, below its base release."""
    if match := _PSEUDO_VERSION.fullmatch(version):
        major, minor, patch, stamp = (int(part) for part in match.groups())
        return (major, minor, patch, 0, stamp)
    if match := _MODULE_RELEASE.fullmatch(version):
        return (*(int(part) for part in match.groups()), 1, 0)
    return None


def is_newer_module(newest: str, pinned: str) -> bool:
    newest_key, pinned_key = module_key(newest), module_key(pinned)
    return newest_key is not None and pinned_key is not None and newest_key > pinned_key


def npm_package(component: Component) -> str:
    """Return the name of a component the npm registry serves, or an empty string."""
    feed, _, package = component.repository.partition("/")
    return package if feed == NPM_REGISTRY else ""


def go_module(component: Component) -> str:
    """Return the module path of a component the Go module proxy serves, or an empty string."""
    feed, _, module = component.repository.partition("/")
    return module if feed == GO_MODULE_PROXY else ""


def _image_parts(reference: str) -> tuple[str, str]:
    """Return the name and tag of an image reference, dropping any digest."""
    remainder = reference.partition("@")[0]
    name, _, tag = remainder.rpartition(":")
    if not name or "/" in tag:
        return remainder, ""
    return name, tag


def pinned_version(value: str) -> str:
    return _image_parts(value)[1] if "/" in value else value


def newer_image(pinned_reference: str, newest: str) -> str:
    """Return the upstream image tagged like the pin but at the newest version."""
    name, tag = _image_parts(pinned_reference)
    current, latest = version_of(tag), version_of(newest)
    if not current or not latest:
        return ""
    return f"{name}:{tag.replace(current, latest, 1)}"


def retarget(value: str, newest: str) -> str:
    """Return a pin's value at the newest version, an image pin without its digest."""
    if "/" in value:
        return newer_image(value, newest)
    current, latest = version_of(value), version_of(newest)
    return value.replace(current, latest, 1) if current and latest else ""


def newest_release(component: Component, fetch: Fetch, pinned: str = "") -> tuple[str, str]:
    """Return the newest stable release tag of a component and the page that describes it.

    An npm package stays on the major line of its pin, which a dependent project selects.
    """
    if component.repository == GO_FEED:
        for release in fetch(GO_DOWNLOADS):
            if release.get("stable"):
                version = str(release["version"])
                return version, f"https://go.dev/doc/devel/release#{version}"
        raise ValueError("go.dev lists no stable release")
    if module := go_module(component):
        version = str(fetch(f"https://{GO_MODULE_PROXY}/{module}/@latest")["Version"])
        return version, f"https://pkg.go.dev/{module}@{version}"
    if package := npm_package(component):
        major = version_of(pinned).partition(".")[0]
        versions = [
            version
            for version in fetch(f"https://{NPM_REGISTRY}/{package}").get("versions") or {}
            if _NPM_STABLE.fullmatch(version) and (not major or version.partition(".")[0] == major)
        ]
        if not versions:
            raise ValueError(f"npm lists no stable {package} release on the {major} line")
        newest = max(versions, key=lambda version: _key(version) or ())
        return newest, f"https://www.npmjs.com/package/{package}/v/{newest}"
    if component.repository == AL2023_FEED:
        token = fetch(AL2023_PULL_AUTH)["token"]
        tags = fetch(f"{AL2023_TAGS}#{token}")["tags"]
        releases = {match.group(1) for tag in tags if (match := _AL2023_RELEASE_TAG.fullmatch(tag))}
        if not releases:
            raise ValueError("ECR Public lists no Amazon Linux 2023 release tag")
        newest = max(releases, key=lambda release: _key(release) or ())
        return (
            newest,
            f"https://docs.aws.amazon.com/linux/al2023/release-notes/relnotes-{newest}.html",
        )
    try:
        document = fetch(f"{GITHUB_API}/repos/{component.repository}/releases/latest")
    except LookupError:
        return newest_tag(component.repository, fetch)
    return str(document["tag_name"]), str(document.get("html_url", ""))


def newest_tag(repository: str, fetch: Fetch) -> tuple[str, str]:
    """Return the highest stable version tag of a repository that publishes no GitHub release."""
    tags = [str(tag["name"]) for tag in fetch(f"{GITHUB_API}/repos/{repository}/tags?per_page=100")]
    stable = [tag for tag in tags if _STABLE_TAG.fullmatch(tag)]
    if not stable:
        raise ValueError(f"{repository} has no release and no version tag")
    newest = max(stable, key=lambda tag: _key(tag) or ())
    return newest, f"https://github.com/{repository}/tree/{newest}"


def check(
    pins: Mapping[str, str],
    fetch: Fetch,
    components: Iterable[Component] = COMPONENTS,
    arch: str = "arm64",
    root: Path = REPO_ROOT,
) -> list[Release]:
    """Compare each pinned component with its newest upstream release.

    A Go command `docker/go-components.Dockerfile` installs also names its newest release binary
    for the architecture, and an image component its newest upstream image and the paths its
    release stage copies, which the run scans.
    """
    from scripts.go_components import load

    go_commands = load()
    releases = []
    for component in components:
        if component.pin not in pins:
            continue
        pinned = pinned_version(pins[component.pin])
        prefix = component.prefix
        image_mode = pins.get(f"{prefix}_IMAGE_MODE", "") if prefix else ""
        upstream = pins.get(component.upstream_image_pin, "") if image_mode else ""
        common: dict[str, Any] = {
            "component": component.name,
            "repository": component.repository,
            "pin": component.pin,
            "pinned": pinned,
            "prefix": prefix,
            "mode": pins.get(f"{prefix}_MODE", "") if prefix else "",
            "image_mode": image_mode,
            "upstream_image": upstream,
            "image_pin": component.upstream_image_pin if image_mode else "",
            "scan_paths": release_artifacts(component.name, root) if image_mode else (),
        }
        try:
            newest, url = newest_release(component, fetch, pinned)
        except Exception as exc:
            releases.append(Release(**common, scan_image=upstream, error=_one_line(exc)))
            continue
        if go_module(component) or _PSEUDO_VERSION.fullmatch(pinned):
            newer, target = is_newer_module(newest, pinned), newest
        else:
            newer, target = is_newer(newest, pinned), retarget(pins[component.pin], newest)
        scan_image = ""
        if upstream:
            scan_image = (newer and newer_image(upstream, newest)) or upstream
        command = go_commands.get(prefix) if common["mode"] else None
        releases.append(
            Release(
                **common,
                newest=newest,
                target=target,
                url=url,
                newer=newer,
                scan_image=scan_image,
                scan_binary=command.url(newest, arch) if command else "",
                scan_member=command.member_path(newest, arch) if command else "",
            )
        )
    return releases


def release_artifacts(name: str, root: Path = REPO_ROOT) -> tuple[str, ...]:
    """Return the paths an image component's release stage copies from its upstream image."""
    from scripts.publish_platform_images import IMAGE_COMPONENTS, release_stage, upstream_artifacts

    if name not in IMAGE_COMPONENTS:
        return ()
    dockerfile = (root / IMAGE_COMPONENTS[name][0].dockerfile).read_text(encoding="utf-8")
    return upstream_artifacts(dockerfile, name) if release_stage(dockerfile, name) else ()


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    return text if text.endswith(".") else f"{text}."


def fetch_json(url: str, sleep: Callable[[float], None] = time.sleep) -> Any:
    """GET a JSON document, retrying a rate-limited answer and raising LookupError on a 404.

    A GitHub request that the token keeps getting refused for is tried once without the token.

    A URL fragment carries a bearer token for a registry API, which never reaches the server.
    """
    import httpx

    address, _, bearer = url.partition("#")
    headers = {"Accept": "application/vnd.github+json"}
    token = bearer or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if bearer or (token and address.startswith(GITHUB_API)):
        headers["Authorization"] = "Bearer " + token
    attempt = 0
    while True:
        response = httpx.get(
            address, headers=headers, timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=True
        )
        if response.status_code not in _RATE_LIMITED or attempt >= _FETCH_ATTEMPTS - 1:
            break
        sleep(retry_delay(response.headers, attempt))
        attempt += 1
    if response.status_code == 403 and not bearer and "Authorization" in headers:
        # An organization with an IP allow list refuses a token from an address outside it, even
        # for a public repository, and serves the same document to an anonymous request.
        anonymous = {key: value for key, value in headers.items() if key != "Authorization"}
        response = httpx.get(
            address, headers=anonymous, timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=True
        )
    if response.status_code == 404:
        raise LookupError(f"{address} answered 404")
    response.raise_for_status()
    return response.json()


def retry_delay(headers: Mapping[str, str], attempt: int) -> float:
    """Return how long to wait before retrying a rate-limited request, at most a minute."""
    if headers.get("retry-after", "").isdigit():
        return min(float(headers["retry-after"]), 60.0)
    return float(min(2 ** (attempt + 2), 60))


def scan_targets(releases: Iterable[Release]) -> list[dict[str, Any]]:
    """Return the upstream images, with the artifact paths to scan, and the Go release binaries."""
    images = [
        {
            "name": r.component,
            "image": r.scan_image,
            **({"paths": list(r.scan_paths)} if r.scan_paths else {}),
        }
        for r in releases
        if r.scan_image
    ]
    binaries = [
        {"name": r.component, "binary": r.scan_binary, "member": r.scan_member}
        for r in releases
        if r.scan_binary
    ]
    return images + binaries


def write_releases(path: Path, releases: Iterable[Release]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(r) for r in releases], indent=2) + "\n", encoding="utf-8")


def read_releases(path: Path) -> list[Release]:
    if not path.is_file():
        return []
    return [
        Release(**{**entry, "scan_paths": tuple(entry.get("scan_paths") or ())})
        for entry in json.loads(path.read_text(encoding="utf-8"))
    ]


def parse_findings(text: str) -> tuple[str, ...]:
    """Return the finding IDs `inv image-scan` printed, in the order it printed them."""
    return tuple(dict.fromkeys(m.group("id") for m in _FINDING_LINE.finditer(text)))


def read_scans(path: Path) -> dict[str, Scan]:
    """Read the JSON lines the workflow writes for each `inv image-scan` it ran, by image.

    Each line names the image, whether the pull succeeded, the scan's exit code, the digest
    reference the pull resolved, and the log the pull and the scan wrote.
    """
    if not path.is_file():
        return {}
    scans = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        log = str(entry.get("log", ""))
        log_path = Path(log)
        text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        findings = parse_findings(text)
        if not entry.get("pulled"):
            status = UNAVAILABLE
        elif entry.get("exit_code") == 0:
            status = CLEAN
        elif findings:
            status = FINDINGS
        else:
            status = ERROR
        image = str(entry["image"])
        scans[image] = Scan(image, status, findings, str(entry.get("resolved", "")), log)
    return scans


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def markdown(releases: list[Release], scans: Mapping[str, Scan]) -> str:
    lines = ["## Upstream releases", ""]
    if not releases:
        lines += ["The release check wrote no result, so no component was compared.", ""]
        return "\n".join(lines)
    failed = [r for r in releases if r.error]
    newer = [r for r in releases if r.newer]
    lines += [
        f"{len(releases)} component(s) checked, {len(newer)} with a newer release, "
        f"{len(failed)} whose release could not be read.",
        "",
        "| Component | Repository | Pinned | Newest | Mode | Action |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for release in releases:
        modes = ", ".join(
            f"{label} {value}"
            for label, value in (("binary", release.mode), ("image", release.image_mode))
            if value
        )
        newest = f"[{release.newest}]({release.url})" if release.url else release.newest
        lines.append(
            "| "
            + " | ".join(
                cell(value)
                for value in (
                    release.component,
                    release.repository,
                    release.pinned,
                    newest or "unknown",
                    modes or "pinned",
                    release.advice(),
                )
            )
            + " |"
        )
    scanned = [r for r in releases if r.scan_image]
    if scanned:
        lines += [
            "",
            "### Upstream image scans",
            "",
            "Each image component is compared with its newest upstream image. A component with a "
            "release stage is scanned through the artifacts that stage copies onto the hardened "
            "base, and a clean scan allows release mode. A component without one is scanned "
            "whole.",
            "",
            "| Component | Mode | Image | Result |",
            "| --- | --- | --- | --- |",
        ]
        for release in scanned:
            result = _image_advice(release, scans.get(release.scan_image))
            lines.append(
                f"| {cell(release.component)} | {release.image_mode} | `{release.scan_image}` | "
                f"{cell(result)} |"
            )
    binaries = [r for r in releases if r.scan_binary]
    if binaries:
        lines += [
            "",
            "### Release binary scans",
            "",
            "Each Go command is built from source only while its newest release binary carries a "
            "finding that the source build fixes.",
            "",
            "| Component | Mode | Release binary | Result |",
            "| --- | --- | --- | --- |",
        ]
        for release in binaries:
            result = _binary_advice(release, scans.get(release.scan_binary))
            lines.append(
                f"| {cell(release.component)} | {release.mode} | `{release.scan_binary}` | "
                f"{cell(result)} |"
            )
    if failed:
        lines += ["", "### Release checks that failed", ""]
        lines += [f"- {r.component} ({r.repository}). {cell(r.error)}" for r in failed]
    lines.append("")
    return "\n".join(lines)


def _image_advice(release: Release, scan: Scan | None) -> str:
    """Return what an image component's upstream scan means for its image mode."""
    if scan is None:
        return "Not scanned, because the scan step did not run."
    if not scan.completed:
        return scan.describe()
    if not release.scan_paths:
        return (
            f"{scan.describe()} The Dockerfile has no release stage, so the component keeps "
            "build mode."
        )
    resolved = scan.resolved or release.scan_image
    if scan.status == CLEAN and release.image_mode == BUILD:
        return (
            f"{scan.describe()} Set {release.prefix}_IMAGE_MODE=release and "
            f"{release.image_pin}={resolved}."
        )
    if scan.status == CLEAN and release.newer:
        return f"{scan.describe()} Raise {release.image_pin} to {resolved}."
    if scan.status == CLEAN:
        return scan.describe()
    if release.image_mode == BUILD:
        return f"{scan.describe()} Keep build mode."
    return (
        f"{scan.describe()} Keep {release.image_pin} at its pinned digest, or set "
        f"{release.prefix}_IMAGE_MODE=build when the build fixes the findings."
    )


def _binary_advice(release: Release, scan: Scan | None) -> str:
    """Return what a Go command's release binary scan means for its mode."""
    if scan is None:
        return "Not scanned, because the scan step did not run."
    if not scan.completed:
        return scan.describe()
    version = release.newest
    if scan.status == CLEAN and release.mode == SOURCE:
        return (
            f"Clean. Set {release.prefix}_MODE=release with {release.pin}={version} and the "
            "release checksums."
        )
    if scan.status == CLEAN:
        return "Clean." if not release.newer else f"Clean. Raise {release.pin} to {version}."
    if release.mode == SOURCE:
        return f"{scan.describe()} Keep source mode."
    return (
        f"{scan.describe()} Keep {release.pin} at {release.pinned}, or set "
        f"{release.prefix}_MODE=source when upstream source fixes the findings."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("check", help="Read the newest release of each component.")
    checking.add_argument("--output", type=Path, required=True, help="Where to write the result.")
    checking.add_argument(
        "--targets", type=Path, default=None, help="Where to write the upstream images to scan."
    )
    checking.add_argument("--versions", type=Path, default=base_versions.VERSIONS_FILE)
    checking.add_argument("--arch", default="arm64", help="Architecture of the binaries to scan.")
    reporting = commands.add_parser("report", help="Render the result and the scans as markdown.")
    reporting.add_argument("--releases", type=Path, required=True)
    reporting.add_argument("--scans", type=Path, default=Path("image-report/scans.jsonl"))
    reporting.add_argument("--output", type=Path, default=None, help="Defaults to stdout.")
    args = parser.parse_args(argv)

    if args.command == "check":
        releases = check(base_versions.load(args.versions), fetch_json, arch=args.arch)
        write_releases(args.output, releases)
        if args.targets is not None:
            args.targets.parent.mkdir(parents=True, exist_ok=True)
            args.targets.write_text(json.dumps(scan_targets(releases), indent=2) + "\n")
        for release in releases:
            print(f"[upstream-releases] {release.component} {release.pinned}. {release.advice()}")
        return 0

    text = markdown(read_releases(args.releases), read_scans(args.scans))
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
