"""Unit tests for the image policy, the admission before each pull, and the in-pod rules."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import httpx
import pytest
from adapters.interfaces.security_scanner import ScannerUnavailableError
from services.integration.credentials import ConfigError
from services.integration.image_policy import (
    CACHE,
    CATALOG,
    REGISTRY,
    TENANT,
    FindingException,
    ImageReference,
    admit,
    load_policy,
    parse_exceptions,
    parse_policy,
    parse_reference,
    tighten_for_tenant,
)
from services.orchestration.gates import image_admission
from services.orchestration.gates.image_admission import (
    Admission,
    ImageRefusedError,
    ImageScanPendingError,
    containers_policy,
    require_clean_scan,
    trust_policy,
    verify_script,
)
from services.tenant_broker import CACHE_FILLS_PATH, IMAGE_SCANS_PATH
from services.tenant_broker.client import TenantBrokerClient
from tests.registry_fakes import BUCKET, RegistryBucket, record, serve_registry
from tests.support import write_image_policy

HOST = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
DIGEST = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
POLICY_FILE = {
    "platform_registries": [HOST],
    "catalog": [f"{HOST}/agentic-platform/semgrep"],
    "tenant_prefix": f"{HOST}/agentic-platform/tenants/{{tenant}}/",
    "caches": [f"{HOST}/agentic-platform-ecr-public/"],
    "scan": {"gate": "inspector", "severity": "HIGH"},
    "signatures": {
        "verification": True,
        "platform_profile": "arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform",
        "tenant_profiles": {"adp": "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_adp"},
    },
}
POLICY = parse_policy(POLICY_FILE)
MIRRORS = {"docker.io/library": f"{HOST}/agentic-platform-ecr-public/docker/library"}
PRIVATE_BEDROCK = (
    Path(__file__).resolve().parents[2] / "infra" / "terraform" / "examples" / "private-bedrock"
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("python:3.14@" + DIGEST, ImageReference("docker.io", "library/python", "3.14", DIGEST)),
        ("aquasec/trivy:0.74.0", ImageReference("docker.io", "aquasec/trivy", "0.74.0")),
        ("localhost:5001/engine:1", ImageReference("localhost:5001", "engine", "1")),
        (f"{HOST}/a/b@{DIGEST}", ImageReference(HOST, "a/b", "", DIGEST)),
    ],
)
def test_a_reference_names_its_registry_the_way_the_pull_does(text, expected) -> None:
    assert parse_reference(text) == expected


def test_each_kind_of_image_is_admitted_from_its_own_entry() -> None:
    assert admit(f"{HOST}/agentic-platform/semgrep:1@{DIGEST}", POLICY, "adp").kind == CATALOG
    assert admit(f"{HOST}/agentic-platform/tenants/adp/x@{DIGEST}", POLICY, "adp").kind == TENANT
    cached = admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS)
    assert cached.kind == CACHE
    assert cached.resolved.name == f"{HOST}/agentic-platform-ecr-public/docker/library/python"


@pytest.mark.parametrize(
    ("image", "reason"),
    [
        (f"{HOST}/agentic-platform/semgrep:1", "carries no @sha256: digest"),
        (f"{HOST}/agentic-platform/tenants/other/x@{DIGEST}", "does not admit for tenant adp"),
        (f"{HOST}/agentic-platform/semgrep-fork@{DIGEST}", "does not admit"),
        (f"quay.io/buildah/stable@{DIGEST}", "does not admit"),
    ],
)
def test_the_policy_refuses_an_image_it_does_not_admit(image, reason) -> None:
    with pytest.raises(ConfigError, match=reason):
        admit(image, POLICY, "adp", MIRRORS)


def test_a_tenant_mirror_may_not_point_into_another_tenants_prefix() -> None:
    external = {"ghcr.io": "artifactory.example.gov/ghcr-remote"}
    hijack = {"ghcr.io": f"{HOST}/agentic-platform/tenants/other"}

    assert admit(f"ghcr.io/a/b@{DIGEST}", POLICY, "adp", external).kind == REGISTRY
    with pytest.raises(ConfigError, match="does not admit"):
        admit(f"ghcr.io/a/b@{DIGEST}", POLICY, "adp", hijack)


PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform"
PRODUCTION_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/production"


def _preset_policy(preset: str | None, **overrides) -> dict:
    raw: dict = {"platform_registries": [HOST], "catalog": [f"{HOST}/agentic-platform/semgrep"]}
    raw["signatures"] = {"platform_profile": PROFILE}
    raw["provenance"] = {"catalog_publisher": {"profile_arn": PRODUCTION_PROFILE}}
    if preset is not None:
        raw["preset"] = preset
    for key, value in overrides.items():
        section, _, name = key.partition("__")
        if name:
            raw.setdefault(section, {})[name] = value
        else:
            raw[section] = value
    return raw


def _dimensions(policy) -> tuple:
    return (
        policy.references,
        policy.signatures.verification,
        policy.provenance.required,
        policy.low_churn_source,
        policy.scan_gate,
    )


@pytest.mark.parametrize(
    ("preset", "expected"),
    [
        ("platform-development", ("tag", False, False, "published-or-local", "off")),
        ("client-development", ("tag", False, False, "local", "off")),
        ("staging", ("tag", True, False, "published", "inspector")),
        ("production", ("digest", True, True, "published", "inspector")),
    ],
)
def test_each_preset_sets_every_image_dimension(preset, expected) -> None:
    policy = parse_policy(_preset_policy(preset))

    assert policy.preset == preset
    assert _dimensions(policy) == expected


def test_a_policy_without_a_preset_keeps_digest_only_references_and_its_written_values() -> None:
    written = parse_policy(
        _preset_policy(None, signatures__verification=True, scan__gate="inspector")
    )
    unwritten = parse_policy(_preset_policy(None))

    assert _dimensions(written) == ("digest", True, False, "local", "inspector")
    assert _dimensions(unwritten) == ("digest", False, False, "local", "off")
    with pytest.raises(ConfigError, match="carries no @sha256: digest"):
        admit(f"{HOST}/agentic-platform/semgrep:1", unwritten, "adp")


def test_an_unknown_preset_is_refused() -> None:
    with pytest.raises(ConfigError, match="preset must be one of"):
        parse_policy(_preset_policy("development"))


def test_a_deployment_may_tighten_a_preset_and_not_loosen_it() -> None:
    tightened = parse_policy(
        _preset_policy(
            "staging", references="digest", provenance__required=True, scan__gate="inspector"
        )
    )

    assert _dimensions(tightened) == ("digest", True, True, "published", "inspector")
    with pytest.raises(ConfigError, match=r"provenance requirement \(provenance.required\)"):
        parse_policy(_preset_policy("production", provenance__required=False))
    with pytest.raises(ConfigError, match=r"reference form \(references\)"):
        parse_policy(_preset_policy("production", references="tag"))
    with pytest.raises(ConfigError, match=r"signature requirement \(signatures.verification\)"):
        parse_policy(_preset_policy("staging", signatures__verification=False))
    with pytest.raises(ConfigError, match=r"scan gate \(scan.gate\)"):
        parse_policy(_preset_policy("staging", scan__gate="off"))


@pytest.mark.parametrize(
    ("preset", "source"),
    [("production", "local"), ("client-development", "published")],
)
def test_a_deployment_sets_the_low_churn_source_either_way(preset, source) -> None:
    policy = parse_policy(_preset_policy(preset, sources={"low_churn": source}))

    assert policy.low_churn_source == source


def test_the_catalog_publisher_defaults_to_the_platform_release_workflow() -> None:
    publisher = parse_policy(_preset_policy("production")).provenance.catalog_publisher

    assert (
        publisher.repository,
        publisher.repository_id,
        publisher.workflow,
        publisher.ref,
        publisher.runner,
        publisher.profile_arn,
    ) == (
        "navapbc/agentic-development-platform",
        "1339837798",
        ".github/workflows/sign-provenance.yml",
        "refs/tags/v*",
        "github-hosted",
        PRODUCTION_PROFILE,
    )


def test_required_provenance_without_a_catalog_signing_profile_is_refused() -> None:
    with pytest.raises(ConfigError, match="provenance.catalog_publisher.profile_arn"):
        parse_policy(_preset_policy("production", provenance={}))


def test_a_catalog_publisher_in_another_repository_carries_no_platform_repository_id() -> None:
    publisher = parse_policy(
        _preset_policy(
            "production",
            provenance={
                "catalog_publisher": {
                    "repository": "client/fork",
                    "profile_arn": PRODUCTION_PROFILE,
                }
            },
        )
    ).provenance.catalog_publisher

    assert (publisher.repository, publisher.repository_id) == ("client/fork", "")


def test_a_tagged_image_is_admitted_only_where_the_policy_allows_tags() -> None:
    tagged = f"{HOST}/agentic-platform/semgrep:1"

    assert admit(tagged, parse_policy(_preset_policy("platform-development")), "adp").kind == (
        CATALOG
    )
    with pytest.raises(ConfigError, match="carries no @sha256: digest"):
        admit(tagged, parse_policy(_preset_policy("production")), "adp")
    with pytest.raises(ConfigError, match="carries no @sha256: digest"):
        admit(
            tagged,
            parse_policy(_preset_policy("platform-development")),
            "adp",
            digest_required=True,
        )


async def test_the_pod_path_refuses_a_tag_under_a_preset_that_allows_tags(monkeypatch) -> None:
    policy = parse_policy(_preset_policy("platform-development"))
    monkeypatch.setattr(image_admission, "load_policy", lambda: policy)
    monkeypatch.setattr(image_admission, "tenant_exceptions", lambda policy: ())
    monkeypatch.setattr(image_admission, "_tenant_mirrors", lambda: ("adp", {}))

    with pytest.raises(ImageRefusedError, match="carries no @sha256: digest"):
        await image_admission.admit_images([f"{HOST}/agentic-platform/semgrep:1"])


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ({"preset": "production"}, "preset"),
        ({"sources": {"low_churn": "local"}}, "sources.low_churn"),
        (
            {"provenance": {"catalog_publisher": {"repository": "client/app"}}},
            "provenance.catalog_publisher",
        ),
        ({"signatures": {"verification": False}}, r"signature requirement"),
        ({"references": "tag", "scan": {"gate": "off"}}, r"scan gate"),
        (
            {"provenance": {"tenant_images": {"required": True, "workflow": "publish.yml"}}},
            "repository",
        ),
        (
            {"provenance": {"tenant_images": {"repository": "client/app"}}},
            "without provenance.tenant_images.required",
        ),
        ({"provenance": {"repository": "client/app"}}, "belongs under provenance.tenant_images"),
    ],
)
def test_a_tenant_file_refuses_a_deployment_setting_or_a_looser_dimension(raw, reason) -> None:
    with pytest.raises(ConfigError, match=reason):
        tighten_for_tenant(parse_policy(_preset_policy("staging")), {"config_version": 1, **raw})


def test_a_tenant_file_tightens_the_deployment_policy_and_declares_its_publisher() -> None:
    tightened = tighten_for_tenant(
        parse_policy(_preset_policy("staging")),
        {
            "config_version": 1,
            "references": "digest",
            "provenance": {
                "required": True,
                "tenant_images": {
                    "required": True,
                    "repository": "client/app",
                    "workflow": ".github/workflows/publish.yml",
                    "ref": "refs/tags/release-*",
                },
            },
        },
    )

    assert _dimensions(tightened) == ("digest", True, True, "published", "inspector")
    declared = tightened.provenance.tenant_publisher
    assert declared is not None
    assert (
        declared.repository,
        declared.workflow,
        declared.ref,
        declared.reusable_workflow,
        declared.reusable_ref,
    ) == (
        "client/app",
        ".github/workflows/publish.yml",
        "refs/tags/release-*",
        "navapbc/agentic-development-platform/.github/workflows/sign-provenance.yml",
        "refs/tags/v*",
    )


def test_catalog_and_tenant_image_provenance_are_required_independently() -> None:
    staging = parse_policy(_preset_policy("staging"))

    catalog_only = tighten_for_tenant(
        staging, {"config_version": 1, "provenance": {"required": True}}
    )
    tenant_only = tighten_for_tenant(
        staging,
        {
            "config_version": 1,
            "provenance": {"tenant_images": {"required": True, "repository": "client/app"}},
        },
    )

    assert (catalog_only.provenance.required, catalog_only.provenance.tenant_publisher) == (
        True,
        None,
    )
    assert tenant_only.provenance.required is False
    tenant_publisher = tenant_only.provenance.tenant_publisher
    assert tenant_publisher is not None
    assert tenant_publisher.repository == "client/app"


def test_an_exception_needs_a_digest_and_an_expiry() -> None:
    with pytest.raises(ConfigError, match="needs reason, created, expires"):
        parse_exceptions(
            {
                "config_version": 1,
                "exceptions": [{"image": f"python@{DIGEST}", "finding": "CVE-1"}],
            },
            scope="tenant",
        )
    with pytest.raises(ConfigError, match="must carry an @sha256: digest"):
        parse_exceptions(
            {
                "config_version": 1,
                "exceptions": [
                    {
                        "image": "python:3",
                        "finding": "CVE-1",
                        "reason": "r",
                        "created": "2026-12-15",
                        "expires": "2027-01-01",
                    }
                ],
            },
            scope="tenant",
        )


def _broker(scan: dict, requests: list[tuple[str, dict]] | None = None) -> TenantBrokerClient:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer worker-token"
        if requests is not None:
            requests.append((request.url.path, json.loads(request.content)))
        if request.url.path == CACHE_FILLS_PATH:
            return httpx.Response(200, json={"filled": True})
        return httpx.Response(200, json=scan)

    return TenantBrokerClient(
        "https://tenant-broker:8170",
        lambda: "worker-token",
        transport=httpx.MockTransport(answer),
    )


def _scanned(*findings: tuple[str, str]) -> dict:
    return {
        "state": "scanned",
        "digest": CHILD,
        "reason": "",
        "findings": [{"id": finding, "severity": severity} for finding, severity in findings],
    }


async def _scan(image, broker, exceptions=()):
    await require_clean_scan(
        image, POLICY, list(exceptions), broker=broker, today=date(2026, 11, 9), arch="arm64"
    )


async def test_the_worker_asks_the_broker_for_the_scan_of_the_image_the_pull_resolves_to() -> None:
    requests: list[tuple[str, dict]] = []

    await _scan(
        admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS),
        _broker(_scanned(("CVE-LOW", "LOW"), ("CVE-MEDIUM", "MEDIUM")), requests),
    )

    assert requests == [
        (
            IMAGE_SCANS_PATH,
            {
                "image": f"{HOST}/agentic-platform-ecr-public/docker/library/python@{DIGEST}",
                "arch": "arm64",
                "requested": f"docker.io/library/python:3.14@{DIGEST}",
            },
        )
    ]


async def test_the_worker_applies_only_its_tenants_exceptions_and_never_reads_the_platforms(
    monkeypatch,
) -> None:
    from services.integration import image_exceptions

    def platform(*args, **kwargs):
        raise AssertionError("the worker read the platform image exceptions")

    tenant_entry = FindingException(
        "docker.io/library/python@" + DIGEST, ("CVE-TENANT",), "r", date(2999, 1, 1)
    )
    monkeypatch.setattr(image_exceptions, "read_platform", platform)
    monkeypatch.setattr(image_exceptions, "gate_exceptions", platform)
    monkeypatch.setattr(image_exceptions, "read_tenant", lambda settings, policy: (tenant_entry,))
    monkeypatch.setattr(image_admission, "load_policy", lambda: POLICY)
    monkeypatch.setattr(image_admission, "_tenant_mirrors", lambda: ("adp", MIRRORS))
    monkeypatch.setattr(image_admission, "provenance_for", lambda *args: None)
    monkeypatch.setattr(
        image_admission, "tenant_broker", lambda: _broker(_scanned(("CVE-TENANT", "CRITICAL")))
    )

    await image_admission.admit_images([f"python:3.14@{DIGEST}"])

    monkeypatch.setattr(
        image_admission, "tenant_broker", lambda: _broker(_scanned(("CVE-OTHER", "CRITICAL")))
    )
    with pytest.raises(ImageRefusedError, match="CVE-OTHER"):
        await image_admission.admit_images([f"python:3.14@{DIGEST}"])


async def test_an_unscanned_image_waits_and_a_blocking_or_unscored_finding_refuses() -> None:
    image = admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS)
    pending = {"state": "pending", "digest": CHILD, "reason": "PENDING_INITIAL_SCAN"}

    with pytest.raises(ImageScanPendingError, match="PENDING_INITIAL_SCAN"):
        await _scan(image, _broker(pending))
    with pytest.raises(ImageRefusedError, match="CVE-2025-1"):
        await _scan(image, _broker(_scanned(("CVE-2025-1", "HIGH"))))
    with pytest.raises(ImageRefusedError, match="CVE-2025-2"):
        await _scan(image, _broker(_scanned(("CVE-2025-2", "UNTRIAGED"))))


async def test_an_unexpired_exception_accepts_its_finding_and_an_expired_one_does_not() -> None:
    image = admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS)
    accepted = FindingException(
        "docker.io/library/python@" + DIGEST, ("CVE-1",), "r", date(2027, 1, 1)
    )
    expired = FindingException(
        "docker.io/library/python@" + DIGEST, ("CVE-1",), "r", date(2026, 1, 1)
    )

    await _scan(image, _broker(_scanned(("CVE-1", "CRITICAL"))), [accepted])
    with pytest.raises(ImageRefusedError, match="CVE-1"):
        await _scan(image, _broker(_scanned(("CVE-1", "CRITICAL"))), [expired])


async def test_a_catalog_image_missing_from_ecr_is_refused() -> None:
    image = admit(f"{HOST}/agentic-platform/semgrep:1@{DIGEST}", POLICY, "adp")
    absent = {"state": "absent", "digest": DIGEST, "reason": "ECR holds no image"}

    with pytest.raises(ImageRefusedError, match="is not in ECR"):
        await _scan(image, _broker(absent))


async def test_the_broker_fills_the_cache_with_a_missing_cache_image_and_the_scan_waits() -> None:
    requests: list[tuple[str, dict]] = []
    image = admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS)
    absent = {"state": "absent", "digest": DIGEST, "reason": "ECR holds no image"}

    with pytest.raises(ImageScanPendingError, match="pulled into the pull-through cache"):
        await _scan(image, _broker(absent, requests))

    resolved = f"{HOST}/agentic-platform-ecr-public/docker/library/python@{DIGEST}"
    assert requests[1:] == [(CACHE_FILLS_PATH, {"image": resolved})]


@pytest.mark.parametrize(
    ("status", "answer", "raised"),
    [
        (403, {"error": "image_not_admitted", "reason": "under another tenant"}, ImageRefusedError),
        (503, {"error": "unavailable", "reason": "Inspector throttled"}, ScannerUnavailableError),
    ],
)
async def test_a_broker_refusal_refuses_the_image_and_a_broker_fault_retries(
    status, answer, raised
) -> None:
    broker = TenantBrokerClient(
        "https://tenant-broker:8170",
        lambda: "worker-token",
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=answer)),
    )
    image = admit(f"{HOST}/agentic-platform/tenants/adp/app@{DIGEST}", POLICY, "adp")

    with pytest.raises(raised, match=answer["reason"]):
        await _scan(image, broker)


async def test_a_pod_for_an_unscanned_tenant_image_is_never_created(monkeypatch) -> None:
    created = []

    class Ops:
        async def create(self, manifest):
            created.append(manifest)

    pending = {"state": "pending", "digest": DIGEST, "reason": "no scan recorded"}
    monkeypatch.setattr(image_admission, "load_policy", lambda: POLICY)
    monkeypatch.setattr(image_admission, "tenant_exceptions", lambda policy: ())
    monkeypatch.setattr(image_admission, "_tenant_mirrors", lambda: ("adp", {}))
    monkeypatch.setattr(image_admission, "scan_wait_budget", lambda: 0.0)
    monkeypatch.setattr(image_admission, "tenant_broker", lambda: _broker(pending))

    with pytest.raises(ImageScanPendingError, match="no scan recorded"):
        await image_admission.admit_sandbox_image(
            f"{HOST}/agentic-platform/tenants/adp/app@{DIGEST}", settings=None, ops=Ops()
        )
    assert created == []


async def test_without_the_scan_gate_the_broker_fills_the_cache_before_the_pull(
    monkeypatch,
) -> None:
    requests: list[tuple[str, dict]] = []
    unscanned = parse_policy({**POLICY_FILE, "scan": {"gate": "off"}})
    monkeypatch.setattr(image_admission, "load_policy", lambda: unscanned)
    monkeypatch.setattr(image_admission, "tenant_exceptions", lambda policy: ())
    monkeypatch.setattr(image_admission, "_tenant_mirrors", lambda: ("adp", MIRRORS))
    monkeypatch.setattr(image_admission, "provenance_for", lambda *args: None)
    monkeypatch.setattr(image_admission, "tenant_broker", lambda: _broker({}, requests))

    await image_admission.admit_images(
        [f"python:3.14@{DIGEST}", f"{HOST}/agentic-platform/tenants/adp/app@{DIGEST}"]
    )

    resolved = f"{HOST}/agentic-platform-ecr-public/docker/library/python@{DIGEST}"
    assert requests == [(CACHE_FILLS_PATH, {"image": resolved})]


def _iam_actions(policy: str) -> set[str]:
    terraform = "".join(path.read_text() for path in sorted(PRIVATE_BEDROCK.glob("*.tf")))
    block = re.search(rf'resource "aws_iam_policy" "{policy}" {{(.*?)\n}}\n', terraform, re.S)
    assert block, f"no aws_iam_policy.{policy} in private-bedrock"
    return set(re.findall(r'"([a-z0-9]+:[A-Za-z*]+)"', block.group(1)))


def test_no_policy_on_a_tenant_role_reads_image_scans_or_creates_cache_repositories() -> None:
    terraform = "".join(path.read_text() for path in sorted(PRIVATE_BEDROCK.glob("*.tf")))
    worker = re.search(r"tenant_worker_policy_arns = merge\((.*?)\n  \)", terraform, re.S)
    assert worker is not None
    attached = set(re.findall(r"aws_iam_policy\.([a-z0-9_]+)", worker.group(1)))
    for attachment in re.finditer(
        r'resource "aws_iam_role_policy_attachment" "[a-z0-9_]+" {(.*?)\n}', terraform, re.S
    ):
        if 'pod_identity_role_arns["tenant_' in attachment.group(1):
            attached.update(re.findall(r"aws_iam_policy\.([a-z0-9_]+)", attachment.group(1)))

    assert attached
    held = {policy: _iam_actions(policy) for policy in attached}
    assert {
        policy: sorted(
            action
            for action in actions
            if action.startswith("inspector2:") or action == "ecr:CreateRepository"
        )
        for policy, actions in held.items()
    } == {policy: [] for policy in attached}
    broker_block = re.search(r"broker = {(.*?)\n    }", terraform, re.S)
    assert broker_block is not None
    broker = broker_block.group(1)
    assert {"image_scan_read", "eks_registry_cache_fill"} <= set(
        re.findall(r"aws_iam_policy\.([a-z0-9_]+)", broker)
    )


def _admission() -> Admission:
    images = (
        admit(f"{HOST}/agentic-platform/semgrep:1@{DIGEST}", POLICY, "adp"),
        admit(f"{HOST}/agentic-platform/tenants/adp/checks@{DIGEST}", POLICY, "adp"),
        admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS),
    )
    return Admission(images=images, policy=POLICY, tenant="adp", mirrors=MIRRORS)


def test_the_pod_policy_rejects_every_registry_the_image_policy_does_not_admit() -> None:
    policy = json.loads(containers_policy(_admission()))

    assert policy["default"] == [{"type": "reject"}]
    scopes = policy["transports"]["docker"]
    assert f"{HOST}/agentic-platform/tenants/adp" in scopes
    assert "docker.io/library" in scopes
    assert not any("tenants/other" in scope for scope in scopes)


def test_the_pod_verifies_each_signed_image_against_its_own_profile() -> None:
    admission = _admission()
    trust = json.loads(trust_policy(admission))

    identities = {p["registryScopes"][0]: p["trustedIdentities"] for p in trust["trustPolicies"]}
    assert identities == {
        f"{HOST}/agentic-platform/semgrep": [POLICY.signatures.platform_profile],
        f"{HOST}/agentic-platform/tenants/adp/checks": [
            "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_adp"
        ],
    }
    script = verify_script(admission)
    assert script.count("notation verify") == 2
    assert "python" not in script


def test_the_scan_wait_is_capped_at_half_the_activitys_remaining_time() -> None:
    import dataclasses
    from datetime import UTC, datetime, timedelta

    from temporalio.testing import ActivityEnvironment

    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(
        environment.info,
        start_to_close_timeout=timedelta(minutes=20),
        started_time=datetime.now(UTC) - timedelta(minutes=16),
    )

    budget = environment.run(image_admission.scan_wait_budget)

    assert 110 < budget <= 120
    assert image_admission.scan_wait_budget() == 600


async def test_a_scan_still_pending_at_the_deadline_fails_with_its_reason(monkeypatch) -> None:
    import asyncio

    async def pending(*args, **kwargs):
        raise ImageScanPendingError("scan of python pending")

    monkeypatch.setattr(image_admission, "require_clean_scan", pending)
    image = admit(f"python:3.14@{DIGEST}", POLICY, "adp", MIRRORS)
    deadline = asyncio.get_running_loop().time()

    with pytest.raises(ImageScanPendingError, match="scan of python pending"):
        await image_admission._await_clean_scan(image, POLICY, [], deadline)


def test_the_trust_policy_file_is_the_one_the_pinned_notation_reads() -> None:
    import re
    from pathlib import Path

    versions = (Path(__file__).resolve().parents[2] / "docker/al2023/versions.env").read_text()
    pinned = re.search(r"^NOTATION_VERSION=v?(\S+)$", versions, re.M)
    assert pinned is not None
    version = pinned.group(1)

    # notation 1.3 reads trustpolicy.json and ignores trustpolicy.oci.json, so upgrading notation
    # means confirming which file the new release reads and changing TRUST_POLICY_FILE with it.
    assert version.startswith("1.3.")
    assert image_admission.TRUST_POLICY_FILE == "trustpolicy.json"


def test_an_engine_base_image_on_ecr_public_resolves_through_the_cache() -> None:
    cache = f"{HOST}/agentic-platform-ecr-public"
    mirrors = {**MIRRORS, "public.ecr.aws": cache}

    admitted = admit(f"public.ecr.aws/docker/library/python@{DIGEST}", POLICY, "adp", mirrors)
    scopes = json.loads(
        containers_policy(
            Admission(images=(admitted,), policy=POLICY, tenant="adp", mirrors=mirrors)
        )
    )["transports"]["docker"]

    assert admitted.resolved.name == f"{cache}/docker/library/python"
    assert "public.ecr.aws" in scopes


def test_a_failed_verification_stops_the_pull_in_a_pod_without_set_e() -> None:
    script = verify_script(_admission())

    lines = [line for line in script.splitlines() if "if _verify " in line]
    assert lines
    assert all(
        line.endswith(f"exit {image_admission.VERIFY_FAILED_EXIT}; fi")
        and image_admission.VERIFY_REFUSED in line
        and f"exit {image_admission.VERIFY_UNAVAILABLE_EXIT}" in line
        for line in lines
    )


def test_a_pull_pod_runs_as_the_verifier_whenever_provenance_is_verified(monkeypatch) -> None:
    unsigned = parse_policy(
        {"provenance": {"required": True, "catalog_publisher": {"profile_arn": PRODUCTION_PROFILE}}}
    )
    monkeypatch.setattr(image_admission, "load_policy", lambda: unsigned)

    assert image_admission.pod_service_account() == image_admission.VERIFIER_SERVICE_ACCOUNT


def test_a_tenant_image_verifies_against_the_profile_only_its_registry_record_names(
    monkeypatch, tmp_path
) -> None:
    gamma = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_gamma"
    adp = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_adp_record"
    write_image_policy(tmp_path, json.dumps({"config_version": 1, **POLICY_FILE}))
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("TENANT", "")
    monkeypatch.setenv("TENANT_CONFIG_BUCKET", BUCKET)
    serve_registry(
        monkeypatch,
        RegistryBucket(record("gamma", signing_profile=gamma), record("adp", signing_profile=adp)),
    )

    policy = load_policy()
    image = admit(f"{HOST}/agentic-platform/tenants/gamma/app@{DIGEST}", policy, "gamma")

    assert Admission(images=(image,), policy=policy, tenant="gamma").signed() == [(image, gamma)]
    assert policy.signatures.profile_for(TENANT, "adp") == adp


def test_a_tenant_worker_verifies_its_images_against_the_profile_the_deploy_renders(
    monkeypatch, tmp_path
) -> None:
    gamma = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_gamma"
    write_image_policy(tmp_path, json.dumps({"config_version": 1, **POLICY_FILE}))
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("TENANT", "gamma")
    monkeypatch.setenv("TENANT_SIGNING_PROFILE", gamma)

    policy = load_policy()
    image = admit(f"{HOST}/agentic-platform/tenants/gamma/app@{DIGEST}", policy, "gamma")

    assert Admission(images=(image,), policy=policy, tenant="gamma").signed() == [(image, gamma)]
