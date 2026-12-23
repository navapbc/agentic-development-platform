"""The upstream release check compares each pin with its newest release without the network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from scripts import upstream_releases
from scripts.upstream_releases import Component, Release, Scan

DIGEST = "sha256:" + "a" * 64
PINS = {
    "GO_VERSION": "1.27.4",
    "KUBECTL_MODE": "source",
    "KUBECTL_VERSION": "v1.37.2",
    "TRIVY_MODE": "source",
    "TRIVY_VERSION": "v0.76.2",
    "TRIVY_IMAGE_MODE": "build",
    "TRIVY_UPSTREAM_IMAGE": f"docker.io/aquasec/trivy:0.76.2@{DIGEST}",
    "LITELLM_VERSION": "v1.109.1",
    "LITELLM_IMAGE_MODE": "release",
    "LITELLM_UPSTREAM_IMAGE": f"ghcr.io/berriai/litellm:v1.109.1@{DIGEST}",
    "UV_IMAGE": f"ghcr.io/astral-sh/uv:0.13.8@{DIGEST}",
}
COMPONENTS = (
    Component("go", upstream_releases.GO_FEED, "GO_VERSION"),
    Component("kubectl", "kubernetes/kubernetes", "KUBECTL_VERSION", "KUBECTL"),
    Component("trivy", "aquasecurity/trivy", "TRIVY_VERSION", "TRIVY"),
    Component("litellm", "BerriAI/litellm", "LITELLM_VERSION", "LITELLM"),
    Component("uv", "astral-sh/uv", "UV_IMAGE"),
    Component("helm", "helm/helm", "HELM_VERSION", "HELM"),
)


def fetcher(documents: dict[str, Any]):
    def fetch(url: str) -> Any:
        document = documents[url]
        if isinstance(document, Exception):
            raise document
        return document

    return fetch


def github(repository: str, tag: str) -> tuple[str, dict[str, str]]:
    return (
        f"{upstream_releases.GITHUB_API}/repos/{repository}/releases/latest",
        {"tag_name": tag, "html_url": f"https://github.com/{repository}/releases/tag/{tag}"},
    )


DOCUMENTS: dict[str, Any] = dict(
    [
        github("kubernetes/kubernetes", "v1.37.3"),
        github("aquasecurity/trivy", "v0.77.0"),
        github("BerriAI/litellm", "v1.109.1"),
        github("astral-sh/uv", "0.14.0"),
    ]
)
DOCUMENTS[upstream_releases.GO_DOWNLOADS] = [
    {"version": "go1.28rc1", "stable": False},
    {"version": "go1.27.5", "stable": True},
]


def by_name(releases: list[Release]) -> dict[str, Release]:
    return {release.component: release for release in releases}


def test_each_pin_is_compared_with_its_newest_release() -> None:
    releases = by_name(upstream_releases.check(PINS, fetcher(DOCUMENTS), COMPONENTS))

    assert "helm" not in releases
    assert (releases["go"].newest, releases["go"].target, releases["go"].newer) == (
        "go1.27.5",
        "1.27.5",
        True,
    )
    assert releases["go"].advice() == (
        "A newer release exists. Raise GO_VERSION to 1.27.5 and refresh the checksums or digest "
        "pinned with it."
    )
    assert releases["uv"].target == "ghcr.io/astral-sh/uv:0.14.0"
    assert not releases["litellm"].newer
    assert releases["litellm"].advice() == "The pin is the newest release."
    assert releases["litellm"].scan_image == PINS["LITELLM_UPSTREAM_IMAGE"]


def test_a_source_build_with_a_newer_release_is_told_to_try_release_mode() -> None:
    kubectl = by_name(upstream_releases.check(PINS, fetcher(DOCUMENTS), COMPONENTS))["kubectl"]

    assert kubectl.mode == "source"
    assert kubectl.advice() == (
        "A newer release exists. Try KUBECTL_MODE=release with KUBECTL_VERSION=v1.37.3, which "
        "installs the upstream binary, if the scan of the release binary below is clean."
    )


def test_each_go_command_scans_its_newest_release_binary_and_the_report_says_what_it_allows(
    tmp_path: Path,
) -> None:
    pins = {**PINS, "TRIVY_MODE": "release"}
    releases = by_name(upstream_releases.check(pins, fetcher(DOCUMENTS), COMPONENTS, arch="arm64"))
    kubectl, trivy = releases["kubectl"], releases["trivy"]

    assert kubectl.scan_binary == "https://dl.k8s.io/release/v1.37.3/bin/linux/arm64/kubectl"
    assert (trivy.scan_binary, trivy.scan_member) == (
        "https://github.com/aquasecurity/trivy/releases/download/v0.77.0/"
        "trivy_0.77.0_Linux-ARM64.tar.gz",
        "trivy",
    )
    assert releases["litellm"].scan_binary == ""
    assert {"name": "kubectl", "binary": kubectl.scan_binary, "member": ""} in (
        upstream_releases.scan_targets(releases.values())
    )
    scans = {
        kubectl.scan_binary: Scan(kubectl.scan_binary, upstream_releases.CLEAN),
        trivy.scan_binary: Scan(trivy.scan_binary, upstream_releases.FINDINGS, ("CVE-2026-1",)),
    }

    text = upstream_releases.markdown(list(releases.values()), scans)

    assert "### Release binary scans" in text
    assert (
        "Clean. Set KUBECTL_MODE=release with KUBECTL_VERSION=v1.37.3 and the release checksums."
    ) in text
    assert (
        "1 blocking finding(s), CVE-2026-1. Keep TRIVY_VERSION at v0.76.2, or set "
        "TRIVY_MODE=source when upstream source fixes the findings."
    ) in text


def test_a_built_image_scans_the_newest_upstream_image_in_the_pin_tag_format() -> None:
    trivy = by_name(upstream_releases.check(PINS, fetcher(DOCUMENTS), COMPONENTS))["trivy"]

    assert trivy.scan_image == "docker.io/aquasec/trivy:0.77.0"
    assert trivy.image_pin == "TRIVY_UPSTREAM_IMAGE"
    assert "Try TRIVY_IMAGE_MODE=release if the scan of the upstream image" in trivy.advice()
    assert upstream_releases.scan_targets([trivy]) == [
        {
            "name": "trivy",
            "image": "docker.io/aquasec/trivy:0.77.0",
            "paths": ["/usr/local/bin/trivy"],
        },
        {
            "name": "trivy",
            "binary": "https://github.com/aquasecurity/trivy/releases/download/v0.77.0/"
            "trivy_0.77.0_Linux-ARM64.tar.gz",
            "member": "trivy",
        },
    ]


CLICKHOUSE = Component(
    "clickhouse", "ClickHouse/ClickHouse", "CLICKHOUSE_IMAGE", "CLICKHOUSE", "CLICKHOUSE_IMAGE"
)
CLICKHOUSE_PINS = {
    "CLICKHOUSE_IMAGE_MODE": "release",
    "CLICKHOUSE_IMAGE": f"docker.io/clickhouse/clickhouse-server:26.9.25.15@{DIGEST}",
}


@pytest.mark.parametrize(
    ("status", "result"),
    [
        (
            upstream_releases.CLEAN,
            f"Clean at docker.io/clickhouse/clickhouse-server:26.10.1.5@{DIGEST}. Raise "
            f"CLICKHOUSE_IMAGE to docker.io/clickhouse/clickhouse-server:26.10.1.5@{DIGEST}.",
        ),
        (
            upstream_releases.FINDINGS,
            "1 blocking finding(s), CVE-2026-1. Keep CLICKHOUSE_IMAGE at its pinned digest, or "
            "set CLICKHOUSE_IMAGE_MODE=build when the build fixes the findings.",
        ),
    ],
)
def test_a_release_mode_image_scans_the_artifacts_its_release_stage_copies(status, result) -> None:
    documents = {**DOCUMENTS, **dict([github("ClickHouse/ClickHouse", "v26.10.1.5-stable")])}

    [clickhouse] = upstream_releases.check(CLICKHOUSE_PINS, fetcher(documents), (CLICKHOUSE,))
    newest = "docker.io/clickhouse/clickhouse-server:26.10.1.5"
    findings = ("CVE-2026-1",) if status == upstream_releases.FINDINGS else ()
    scan = Scan(newest, status, findings, f"{newest}@{DIGEST}")

    assert clickhouse.scan_image == newest
    assert clickhouse.scan_paths == (
        "/usr/bin/clickhouse",
        "/etc/clickhouse-server",
        "/entrypoint.sh",
    )
    assert upstream_releases.scan_targets([clickhouse])[0]["paths"] == list(clickhouse.scan_paths)
    assert clickhouse.advice() == (
        "A newer release exists. Raise CLICKHOUSE_IMAGE to the newest upstream image if the scan "
        "of its artifacts below is clean."
    )
    assert f"| clickhouse | release | `{newest}` | {result} |" in upstream_releases.markdown(
        [clickhouse], {newest: scan}
    )


def test_an_image_without_a_release_stage_is_scanned_whole_and_keeps_build_mode() -> None:
    pins = {**PINS, "LITELLM_IMAGE_MODE": "build", "LITELLM_VERSION": "v1.108.0"}
    litellm = by_name(upstream_releases.check(pins, fetcher(DOCUMENTS), COMPONENTS))["litellm"]
    scan = Scan(litellm.scan_image, upstream_releases.CLEAN, (), f"{litellm.scan_image}@{DIGEST}")

    assert litellm.scan_paths == ()
    assert "paths" not in upstream_releases.scan_targets([litellm])[0]
    assert "IMAGE_MODE=release" not in litellm.advice()
    assert (
        "The Dockerfile has no release stage, so the component keeps build mode."
        in upstream_releases.markdown([litellm], {litellm.scan_image: scan})
    )


def test_a_release_record_keeps_its_artifact_paths_through_the_file(tmp_path: Path) -> None:
    [clickhouse] = upstream_releases.check(
        CLICKHOUSE_PINS,
        fetcher({**DOCUMENTS, **dict([github("ClickHouse/ClickHouse", "v26.9.25.15-stable")])}),
        (CLICKHOUSE,),
    )

    upstream_releases.write_releases(tmp_path / "releases.json", [clickhouse])

    assert upstream_releases.read_releases(tmp_path / "releases.json") == [clickhouse]


def test_an_unreachable_api_is_recorded_and_the_pinned_upstream_image_is_still_scanned() -> None:
    documents = dict(DOCUMENTS)
    documents[github("aquasecurity/trivy", "")[0]] = OSError("Connection refused")

    trivy = by_name(upstream_releases.check(PINS, fetcher(documents), COMPONENTS))["trivy"]

    assert trivy.error == "Connection refused."
    assert trivy.advice() == "The release check failed. Connection refused."
    assert trivy.scan_image == PINS["TRIVY_UPSTREAM_IMAGE"]


def test_the_pinned_upstream_image_is_scanned_when_no_newer_release_exists() -> None:
    documents = dict(DOCUMENTS)
    documents.update([github("aquasecurity/trivy", "v0.76.2")])

    trivy = by_name(upstream_releases.check(PINS, fetcher(documents), COMPONENTS))["trivy"]

    assert trivy.scan_image == PINS["TRIVY_UPSTREAM_IMAGE"]
    assert (
        trivy.advice() == "The pin is the newest release. The platform builds its binary and image."
    )


@pytest.mark.parametrize(
    ("pinned", "newest", "expected"),
    [
        (
            f"ghcr.io/berriai/litellm:v1.109.1@{DIGEST}",
            "v1.110.0",
            "ghcr.io/berriai/litellm:v1.110.0",
        ),
        (f"docker.io/a/b:4.79.0@{DIGEST}", "v4.80.1", "docker.io/a/b:4.80.1"),
        ("docker.io/a/b:1.56.0-python", "v1.57.0", "docker.io/a/b:1.57.0-python"),
        ("docker.io/a/b:latest", "v1.0.0", ""),
    ],
)
def test_a_newer_image_keeps_the_pin_tag_format(pinned: str, newest: str, expected: str) -> None:
    assert upstream_releases.newer_image(pinned, newest) == expected


def test_versions_compare_numerically() -> None:
    assert upstream_releases.is_newer("v26.10.1.5-stable", "26.9.25.15")
    assert not upstream_releases.is_newer("v1.9.0", "v1.10.0")
    assert not upstream_releases.is_newer("nightly", "v1.0.0")


SCAN_OUTPUT = (
    "[image-scan] docker.io/aquasec/trivy:0.77.0 carries 2 blocking finding(s): ...\r\n"
    "[image-scan]   CVE-2026-1 (high) usr/bin/trivy 1.0 fixed in 1.1\r\n"
    "[image-scan]   CVE-2026-1 (high) usr/bin/other 1.0 fixed in 1.1\r\n"
    "[image-scan]   GHSA-xxxx-yyyy (critical) app/package.json 2.0 fixed in no fix\r\n"
)


def write_scans(tmp_path: Path, entries: list[tuple[dict[str, Any], str]]) -> Path:
    lines = []
    for index, (entry, log) in enumerate(entries):
        path = tmp_path / f"{index}.log"
        path.write_text(log, encoding="utf-8")
        lines.append(json.dumps({**entry, "log": str(path)}))
    scans = tmp_path / "scans.jsonl"
    scans.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return scans


def test_scan_records_are_classified_from_the_exit_code_and_the_log(tmp_path: Path) -> None:
    resolved = f"docker.io/aquasec/trivy:0.77.0@{DIGEST}"
    scans = upstream_releases.read_scans(
        write_scans(
            tmp_path,
            [
                ({"image": "clean", "pulled": True, "exit_code": 0, "resolved": resolved}, ""),
                ({"image": "dirty", "pulled": True, "exit_code": 1}, SCAN_OUTPUT),
                ({"image": "absent", "pulled": False, "exit_code": -1}, "manifest unknown"),
                ({"image": "broken", "pulled": True, "exit_code": 1}, "Traceback"),
            ],
        )
    )

    assert {image: scan.status for image, scan in scans.items()} == {
        "clean": upstream_releases.CLEAN,
        "dirty": upstream_releases.FINDINGS,
        "absent": upstream_releases.UNAVAILABLE,
        "broken": upstream_releases.ERROR,
    }
    assert scans["dirty"].findings == ("CVE-2026-1", "GHSA-xxxx-yyyy")
    assert scans["clean"].resolved == resolved
    assert upstream_releases.read_scans(tmp_path / "missing.jsonl") == {}


def test_the_report_names_the_pin_a_clean_upstream_image_allows(tmp_path: Path) -> None:
    documents = dict(DOCUMENTS)
    documents[github("helm/helm", "")[0]] = OSError("HTTP 503")
    pins = {**PINS, "HELM_VERSION": "v4.3.1", "HELM_MODE": "source"}
    releases = upstream_releases.check(pins, fetcher(documents), COMPONENTS)
    resolved = f"docker.io/aquasec/trivy:0.77.0@{DIGEST}"
    scans = {"docker.io/aquasec/trivy:0.77.0": Scan("x", upstream_releases.CLEAN, (), resolved)}

    text = upstream_releases.markdown(releases, scans)

    assert (
        "6 component(s) checked, 4 with a newer release, 1 whose release could not be read." in text
    )
    assert f"Set TRIVY_IMAGE_MODE=release and TRIVY_UPSTREAM_IMAGE={resolved}." in text
    assert "- helm (helm/helm). HTTP 503." in text
    for connector in (" - ", "\u2014", "\u2013", ";"):
        assert connector not in text.replace("| --- ", "")


def test_check_writes_the_result_and_the_scan_targets(tmp_path: Path, monkeypatch) -> None:
    versions = tmp_path / "versions.env"
    versions.write_text(
        "TRIVY_MODE=source\nTRIVY_VERSION=v0.76.2\nTRIVY_IMAGE_MODE=build\n"
        f"TRIVY_UPSTREAM_IMAGE=docker.io/aquasec/trivy:0.76.2@{DIGEST}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(upstream_releases, "fetch_json", fetcher(DOCUMENTS))
    output, targets = tmp_path / "out" / "releases.json", tmp_path / "out" / "targets.json"

    assert (
        upstream_releases.main(
            [
                "check",
                "--versions",
                str(versions),
                "--output",
                str(output),
                "--targets",
                str(targets),
            ]
        )
        == 0
    )

    [trivy] = upstream_releases.read_releases(output)
    assert (trivy.component, trivy.newest) == ("trivy", "v0.77.0")
    assert json.loads(targets.read_text()) == [
        {
            "name": "trivy",
            "image": "docker.io/aquasec/trivy:0.77.0",
            "paths": ["/usr/local/bin/trivy"],
        },
        {
            "name": "trivy",
            "binary": "https://github.com/aquasecurity/trivy/releases/download/v0.77.0/"
            "trivy_0.77.0_Linux-ARM64.tar.gz",
            "member": "trivy",
        },
    ]


def test_every_component_names_a_repository_and_a_pin_the_versions_file_holds() -> None:
    from scripts import base_versions

    pins = base_versions.load()
    held = [c.name for c in upstream_releases.COMPONENTS if c.pin in pins]
    assert len({c.name for c in upstream_releases.COMPONENTS}) == len(upstream_releases.COMPONENTS)
    assert {
        "kubectl",
        "trivy",
        "osv-scanner",
        "semgrep",
        "litellm",
        "langfuse-web",
        "clickhouse",
        "zoekt",
    } <= set(held)
    for component in upstream_releases.COMPONENTS:
        assert (
            component.repository in (upstream_releases.GO_FEED, upstream_releases.AL2023_FEED)
            or upstream_releases.go_module(component)
            or component.repository.count("/") == 1
        )


def test_amazon_linux_reads_its_newest_release_from_the_ecr_public_tags() -> None:
    documents = {
        upstream_releases.AL2023_PULL_AUTH: {"token": "anonymous"},
        f"{upstream_releases.AL2023_TAGS}#anonymous": {
            "tags": ["latest", "2023", "2023.12.20261109.0", "2023.12.20261112.0", "2.0.20260101.0"]
        },
    }
    component = Component("al2023", upstream_releases.AL2023_FEED, "AL2023_RELEASE")

    (release,) = upstream_releases.check(
        {"AL2023_RELEASE": "2023.12.20261109"}, fetcher(documents), (component,)
    )

    assert (release.newest, release.newer, release.target) == (
        "2023.12.20261112",
        True,
        "2023.12.20261112",
    )


def test_a_repository_without_releases_is_read_from_its_version_tags() -> None:
    documents = {
        f"{upstream_releases.GITHUB_API}/repos/sourcegraph/scip-python/releases/latest": (
            LookupError("404")
        ),
        f"{upstream_releases.GITHUB_API}/repos/sourcegraph/scip-python/tags?per_page=100": [
            {"name": "v0.6.8"},
            {"name": "v0.6.10"},
            {"name": "v0.7.0-rc.1"},
        ],
    }
    component = Component("scip-python", "sourcegraph/scip-python", "SCIP_PYTHON_VERSION")

    (release,) = upstream_releases.check(
        {"SCIP_PYTHON_VERSION": "0.6.8"}, fetcher(documents), (component,)
    )

    assert (release.newest, release.newer) == ("v0.6.10", True)
    assert release.url == "https://github.com/sourcegraph/scip-python/tree/v0.6.10"


ZOEKT = Component(
    "zoekt", f"{upstream_releases.GO_MODULE_PROXY}/github.com/sourcegraph/zoekt", "ZOEKT_VERSION"
)
ZOEKT_LATEST = f"https://{upstream_releases.GO_MODULE_PROXY}/github.com/sourcegraph/zoekt/@latest"


@pytest.mark.parametrize(
    ("latest", "newer"),
    [
        ("v0.0.0-20261120203655-b55ce727df8c", True),
        ("v0.0.0-20260729135938-2cb19912a407", False),
        ("v0.0.0-20260601000000-0123456789ab", False),
    ],
)
def test_a_pseudo_version_pin_is_compared_by_commit_time_from_the_module_proxy(
    latest: str, newer: bool
) -> None:
    documents = {ZOEKT_LATEST: {"Version": latest, "Time": "2026-11-20T20:36:55Z"}}

    (release,) = upstream_releases.check(
        {"ZOEKT_VERSION": "v0.0.0-20260729135938-2cb19912a407"}, fetcher(documents), (ZOEKT,)
    )

    assert (release.newest, release.newer, release.target) == (latest, newer, latest)
    assert release.url == f"https://pkg.go.dev/github.com/sourcegraph/zoekt@{latest}"


def test_module_versions_order_a_pseudo_version_below_the_release_it_precedes() -> None:
    assert upstream_releases.is_newer_module("v1.2.4", "v1.2.4-0.20261120203655-b55ce727df8c")
    assert upstream_releases.is_newer_module("v1.2.4-0.20261120203655-b55ce727df8c", "v1.2.3")
    assert upstream_releases.is_newer_module("v0.1.0", "v0.0.0-20261120203655-b55ce727df8c")
    assert not upstream_releases.is_newer_module("main", "v0.0.0-20261120203655-b55ce727df8c")


class _Response:
    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, str]:
        return {"tag_name": "v1"}


def test_a_rate_limited_request_is_retried_after_the_wait_the_api_names(monkeypatch) -> None:
    import httpx

    answers = [_Response(403, {"retry-after": "7"}), _Response(429), _Response(200)]
    requests: list[dict[str, str]] = []
    waits: list[float] = []

    def get(url, headers, **_):
        requests.append(headers)
        return answers.pop(0)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setenv("GH_TOKEN", "workflow-token")

    document = upstream_releases.fetch_json(f"{upstream_releases.GITHUB_API}/x", waits.append)

    assert document == {"tag_name": "v1"}
    assert waits == [7.0, 8.0]
    assert requests[0]["Authorization"] == "Bearer workflow-token"


def test_a_missing_document_raises_lookup_error_and_a_fragment_carries_the_bearer(
    monkeypatch,
) -> None:
    import httpx

    seen: list[tuple[str, dict[str, str]]] = []

    def get(url, headers, **_):
        seen.append((url, headers))
        return _Response(404)

    monkeypatch.setattr(httpx, "get", get)

    with pytest.raises(LookupError):
        upstream_releases.fetch_json("https://public.ecr.aws/v2/x/tags/list#anonymous")

    assert seen == [
        (
            "https://public.ecr.aws/v2/x/tags/list",
            {"Accept": "application/vnd.github+json", "Authorization": "Bearer anonymous"},
        )
    ]


def test_a_refused_token_is_retried_once_without_it(monkeypatch) -> None:
    import httpx

    seen: list[bool] = []

    def get(url, headers, **_):
        seen.append("Authorization" in headers)
        return _Response(403) if "Authorization" in headers else _Response(200)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setenv("GH_TOKEN", "workflow-token")

    document = upstream_releases.fetch_json(f"{upstream_releases.GITHUB_API}/x", lambda _: None)

    assert document == {"tag_name": "v1"}
    assert seen == [True, True, True, True, False]


@pytest.mark.parametrize(
    ("latest", "newer"),
    [("v0.77.1", True), ("v0.77.0", False)],
)
def test_a_release_pin_built_from_a_main_commit_is_ordered_by_its_pseudo_version(
    latest: str, newer: bool
) -> None:
    trivy = Component("trivy", "aquasecurity/trivy", "TRIVY_VERSION", "TRIVY")
    pins = {"TRIVY_VERSION": "v0.77.1-0.20261211142237-775a5e4b4ce7", "TRIVY_MODE": "source"}

    (release,) = upstream_releases.check(
        pins, fetcher(dict([github("aquasecurity/trivy", latest)])), (trivy,)
    )

    assert (release.newer, release.target) == (newer, latest)


def test_an_unscored_finding_counts_and_a_dockerfile_check_does_not() -> None:
    output = (
        "[image-scan]   CVE-2026-97044 (none) usr/bin/trivy 1.0 fixed in 1.1\r\n"
        "[image-scan]   RUSTSEC-2026-0592 (unknown) Cargo.lock 2.5.8 fixed in 2.5.9\r\n"
        "[image-scan]   CVE-2026-3 () usr/bin/trivy 1.0 fixed in no fix\r\n"
        "[image-scan]   IN-DOCKER-004 (info) dockerfile:Dockerfile lines 1-2\r\n"
    )

    assert upstream_releases.parse_findings(output) == (
        "CVE-2026-97044",
        "RUSTSEC-2026-0592",
        "CVE-2026-3",
    )


def test_an_npm_package_reports_the_newest_stable_release_on_its_pins_major_line() -> None:
    prisma = Component("prisma", f"{upstream_releases.NPM_REGISTRY}/prisma", "PRISMA_VERSION")
    registry = {
        f"https://{upstream_releases.NPM_REGISTRY}/prisma": {
            "versions": {"6.19.3": {}, "6.19.10": {}, "7.2.0": {}, "8.0.0-rc.43": {}}
        }
    }

    (release,) = upstream_releases.check({"PRISMA_VERSION": "6.19.3"}, fetcher(registry), (prisma,))

    assert (release.newest, release.newer) == ("6.19.10", True)
    assert release.url == "https://www.npmjs.com/package/prisma/v/6.19.10"
