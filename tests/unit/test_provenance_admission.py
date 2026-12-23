"""The worker checks each required provenance statement's fields, and each pull verifies one."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import boto3
import httpx
import pytest
from scripts import provenance
from scripts.config import get_settings
from services.integration import tenant_config
from services.integration.credentials import ConfigError
from services.integration.image_policy import parse_policy, tighten_for_tenant
from services.integration.tenant_config import (
    BundleStore,
    DirectorySource,
    TenantConfig,
    validate_bundle,
)
from services.orchestration.gates import image_admission, registry_auth
from services.orchestration.gates.image_admission import (
    VERIFY_FAILED_EXIT,
    ImageRefusedError,
    ProvenanceUnavailableError,
)
from tests.support import PERMISSIVE_IMAGE_POLICY, configure_tenant, write_image_policy

HOST = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
CATALOG_REPOSITORY = "agentic-platform/semgrep"
TENANT_REPOSITORY = "agentic-platform/tenants/adp/app"
IMAGE_DIGEST = "sha256:" + "a" * 64
CATALOG_IMAGE = f"{HOST}/{CATALOG_REPOSITORY}@{IMAGE_DIGEST}"
TENANT_IMAGE = f"{HOST}/{TENANT_REPOSITORY}@{IMAGE_DIGEST}"
IMAGE_MANIFEST = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
PLATFORM_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform"
PRODUCTION_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/production"
TENANT_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/t_adp"
TOKEN = base64.b64encode(b"AWS:password").decode()
PLATFORM = "navapbc/agentic-development-platform"
RELEASE = {
    "repository": PLATFORM,
    "repository_id": "1339837798",
    "ref": "refs/tags/v0.3.0",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "workflow_ref": f"{PLATFORM}/.github/workflows/publish-images.yml@refs/tags/v0.3.0",
    "job_workflow_ref": f"{PLATFORM}/.github/workflows/sign-provenance.yml@refs/tags/v0.3.0",
    "runner_environment": "github-hosted",
}
TENANT_RELEASE = {
    **RELEASE,
    "repository": "client/app",
    "repository_id": "77",
    "ref": "refs/tags/release-1",
    "workflow_ref": "client/app/.github/workflows/publish.yml@refs/tags/release-1",
}
_PATH = re.compile(r"^/v2/(?P<repository>.+?)/(?P<kind>manifests|referrers|blobs/uploads|blobs)/")


class _Registry:
    """An OCI 1.1 registry holding each image manifest, blob, and artifact the tests push."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[tuple[str, str], bytes] = {
            (repository, IMAGE_DIGEST): IMAGE_MANIFEST
            for repository in (CATALOG_REPOSITORY, TENANT_REPOSITORY)
        }
        self.outage = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.outage:
            return httpx.Response(503, text="service unavailable")
        assert request.headers["Authorization"] == f"Basic {TOKEN}"
        match = _PATH.match(request.url.path)
        assert match is not None, request.url.path
        repository, kind = match["repository"], match["kind"]
        reference = request.url.path.rsplit("/", 1)[1]
        if kind == "blobs/uploads" and request.method == "POST":
            return httpx.Response(202, headers={"Location": f"/v2/{repository}/blobs/uploads/s"})
        if kind == "blobs/uploads" and request.method == "PUT":
            self.blobs[request.url.params["digest"]] = request.content
            return httpx.Response(201)
        if kind == "blobs":
            return httpx.Response(200, content=self.blobs[reference])
        if kind == "manifests" and request.method == "PUT":
            self.manifests[(repository, reference)] = request.content
            return httpx.Response(201)
        if kind == "manifests":
            body = self.manifests[(repository, reference)]
            media_type = json.loads(body)["mediaType"]
            return httpx.Response(200, content=body, headers={"Content-Type": media_type})
        descriptors = []
        for (held, digest), body in self.manifests.items():
            manifest = json.loads(body)
            if held == repository and (manifest.get("subject") or {}).get("digest") == reference:
                descriptors.append(
                    {
                        "mediaType": manifest["mediaType"],
                        "artifactType": manifest["artifactType"],
                        "digest": digest,
                        "size": len(body),
                    }
                )
        return httpx.Response(200, json={"schemaVersion": 2, "manifests": descriptors})

    def fetched(self, kind: str) -> int:
        return sum(
            1
            for request in self.requests
            if request.method == "GET" and f"/{kind}/" in request.url.path
        )


class _Ecr:
    def get_authorization_token(self, registryIds):
        assert registryIds == ["123456789012"]
        return {"authorizationData": [{"authorizationToken": TOKEN}]}


@pytest.fixture
def registry(monkeypatch) -> _Registry:
    served = _Registry()
    monkeypatch.setattr(
        image_admission,
        "_registry_client",
        lambda: httpx.Client(transport=httpx.MockTransport(served)),
    )
    monkeypatch.setattr(boto3, "client", lambda service, **kwargs: _Ecr())
    monkeypatch.setattr(image_admission, "_STATEMENTS", {})
    return served


def _attest(
    registry: _Registry, image: str, claims: dict | None = None, *, signed: bool = True
) -> str:
    """Attach a statement built from the claims to the image, returning the artifact digest.

    A signed statement also gets a Notation signature artifact whose subject is the statement.
    """
    document = provenance.statement(image, claims or RELEASE, "https://github.com")
    client = httpx.Client(transport=httpx.MockTransport(registry))
    artifact = provenance.attach(image, document, TOKEN, client).partition("@")[2]
    if signed:
        repository = image.partition("@")[0].split("/", 1)[1].rsplit(":", 1)[0]
        signature = json.dumps(
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "artifactType": "application/vnd.cncf.notary.signature",
                "subject": {"digest": artifact},
            }
        ).encode()
        key = "sha256:" + hashlib.sha256(signature).hexdigest()
        registry.manifests[(repository, key)] = signature
    registry.requests.clear()
    return artifact


def _policy(preset: str = "production", **publisher):
    return parse_policy(
        {
            "preset": preset,
            "platform_registries": [HOST],
            "catalog": [f"{HOST}/{CATALOG_REPOSITORY}"],
            "tenant_prefix": f"{HOST}/agentic-platform/tenants/{{tenant}}/",
            "signatures": {
                "platform_profile": PLATFORM_PROFILE,
                "tenant_profiles": {"adp": TENANT_PROFILE},
            },
            "provenance": {"catalog_publisher": {"profile_arn": PRODUCTION_PROFILE, **publisher}},
        }
    )


def _declaring(policy, **declared):
    tenant_images = {
        "required": True,
        "repository": "client/app",
        "workflow": ".github/workflows/publish.yml",
        "ref": "refs/tags/release-*",
        **declared,
    }
    return tighten_for_tenant(
        policy, {"config_version": 1, "provenance": {"tenant_images": tenant_images}}
    )


async def _scan_clean(*args, **kwargs) -> None:
    return None


def _serve(monkeypatch, policy) -> None:
    monkeypatch.setattr(image_admission, "load_policy", lambda: policy)
    monkeypatch.setattr(image_admission, "tenant_exceptions", lambda policy: ())
    monkeypatch.setattr(image_admission, "_tenant_mirrors", lambda: ("adp", {}))
    monkeypatch.setattr(image_admission, "require_clean_scan", _scan_clean)


async def _admit(monkeypatch, policy, *images: str):
    _serve(monkeypatch, policy)
    return await image_admission.admit_images(list(images))


async def test_a_matching_catalog_statement_hands_its_digest_and_profile_to_the_pull(
    monkeypatch, registry
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE)

    admission = await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    [found] = admission.provenance
    assert (found.image.resolved.digest, found.artifacts, found.profile) == (
        IMAGE_DIGEST,
        (artifact,),
        PRODUCTION_PROFILE,
    )
    script = image_admission.verify_script(admission)
    assert f"{HOST}/{CATALOG_REPOSITORY}@{artifact}" in script


class _LocalOps:
    """Copy what a pod would receive into the test directory, so its script can run here."""

    def __init__(self, root: Path) -> None:
        self.root = root

    async def copy_in(self, pod, namespace, source_dir, dest_dir) -> None:
        target = Path(dest_dir)
        if not target.is_relative_to(self.root):
            target = self.root / dest_dir.lstrip("/")
        shutil.copytree(source_dir, target, dirs_exist_ok=True)


FAKE_NOTATION = """#!{python}
import json, os, sys

reference = sys.argv[-1]
home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.environ["HOME"], ".config")
config = os.path.join(home, "notation")
if not os.path.isdir(os.path.join(config, "truststore")):
    sys.exit(2)
with open(os.path.join(config, "trustpolicy.json")) as handle:
    policies = json.load(handle)["trustPolicies"]
with open(os.environ["SIGNATURES"]) as handle:
    signer = json.load(handle).get(reference)
if signer == "FAULT":
    print('revocation check failed with reason "GetRevocationStatus call failed"', file=sys.stderr)
    sys.exit(1)
for policy in policies:
    if reference.partition("@")[0] in policy["registryScopes"]:
        sys.exit(0 if signer in policy["trustedIdentities"] else 1)
sys.exit(1)
"""


async def test_the_pull_verifies_the_statement_under_a_trust_policy_naming_only_its_profile(
    monkeypatch, registry, tmp_path
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE)
    statement = f"{HOST}/{CATALOG_REPOSITORY}@{artifact}"
    home = tmp_path / "root"
    notation = home / ".config" / "notation"
    for directory in ("truststore", "plugins"):
        (notation / directory).mkdir(parents=True)
    monkeypatch.setattr(image_admission, "NOTATION_CONFIG_DIR", str(notation))
    monkeypatch.setattr(image_admission, "PROVENANCE_CONFIG_HOME", str(home / ".config/prov"))
    _serve(monkeypatch, _policy())

    setup = await registry_auth.install(
        _LocalOps(tmp_path), "pod", "ns", [CATALOG_IMAGE], token=lambda *_: TOKEN, registries=None
    )

    def identities(path: Path) -> dict:
        policies = json.loads(path.read_text())["trustPolicies"]
        return {p["registryScopes"][0]: p["trustedIdentities"] for p in policies}

    repository = f"{HOST}/{CATALOG_REPOSITORY}"
    assert identities(notation / "trustpolicy.json") == {repository: [PLATFORM_PROFILE]}
    assert identities(home / ".config/prov/notation/trustpolicy.json") == {
        repository: [PRODUCTION_PROFILE]
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "notation").write_text(FAKE_NOTATION.format(python=sys.executable))
    (bin_dir / "notation").chmod(0o755)

    def pull(signers: dict[str, str]) -> subprocess.CompletedProcess:
        (tmp_path / "signatures.json").write_text(json.dumps(signers))
        return subprocess.run(
            ["sh", "-c", f"set -e\n{setup.before_pull()}"],
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "HOME": str(home),
                "SIGNATURES": str(tmp_path / "signatures.json"),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    assert pull({CATALOG_IMAGE: PLATFORM_PROFILE, statement: PRODUCTION_PROFILE}).returncode == 0
    refused = pull({CATALOG_IMAGE: PLATFORM_PROFILE, statement: PLATFORM_PROFILE})
    assert refused.returncode == VERIFY_FAILED_EXIT
    assert f"no build provenance statement of {CATALOG_IMAGE} verified" in refused.stderr
    assert pull({CATALOG_IMAGE: "", statement: PRODUCTION_PROFILE}).returncode == (
        VERIFY_FAILED_EXIT
    )
    fault = pull({CATALOG_IMAGE: PLATFORM_PROFILE, statement: "FAULT"})
    assert fault.returncode == image_admission.VERIFY_UNAVAILABLE_EXIT
    assert image_admission.verify_fault(fault.returncode, fault.stderr).startswith(
        f"the build provenance of {CATALOG_IMAGE} could not be checked"
    )


@pytest.mark.parametrize(
    ("claims", "field", "named"),
    [
        ({"repository_id": "999"}, "repository_id", "999"),
        (
            {
                "ref": "refs/heads/main",
                "workflow_ref": f"{PLATFORM}/.github/workflows/publish-images.yml@refs/heads/main",
                "job_workflow_ref": (
                    f"{PLATFORM}/.github/workflows/sign-provenance.yml@refs/heads/main"
                ),
            },
            "ref",
            "refs/heads/main",
        ),
        ({"runner_environment": "self-hosted"}, "runner", "self-hosted"),
        (
            {"workflow_ref": f"{PLATFORM}/.github/workflows/publish-images.yml@refs/heads/main"},
            "ref",
            "caller ref refs/heads/main",
        ),
    ],
)
async def test_a_statement_naming_another_identity_is_refused_naming_the_field(
    monkeypatch, registry, claims, field, named
) -> None:
    _attest(registry, CATALOG_IMAGE, {**RELEASE, **claims})

    with pytest.raises(ImageRefusedError) as refused:
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    message = str(refused.value)
    assert CATALOG_IMAGE in message
    assert f"the {field} field" in message
    assert named in message


async def test_a_statement_for_another_image_is_refused(monkeypatch, registry) -> None:
    other_image = f"{HOST}/{CATALOG_REPOSITORY}@sha256:" + "b" * 64
    document = provenance.statement(other_image, RELEASE, "https://github.com")
    client = httpx.Client(transport=httpx.MockTransport(registry))
    provenance.attach(CATALOG_IMAGE, document, TOKEN, client)
    registry.requests.clear()

    with pytest.raises(ImageRefusedError, match="the subject field"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_a_referrer_whose_digest_is_not_sha256_is_never_read_or_verified(
    monkeypatch, registry
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE)
    registry.manifests[(CATALOG_REPOSITORY, "sha256:$(id)")] = registry.manifests[
        (CATALOG_REPOSITORY, artifact)
    ]

    admission = await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    assert admission.provenance[0].artifacts == (artifact,)
    assert not any("$(id)" in str(request.url) for request in registry.requests)


async def test_statement_bytes_that_do_not_match_their_digest_are_refused(
    monkeypatch, registry
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE)
    manifest = json.loads(registry.manifests[(CATALOG_REPOSITORY, artifact)])
    layer = manifest["layers"][0]["digest"]
    statement = json.loads(registry.blobs[layer])
    statement["predicate"]["buildDefinition"]["externalParameters"]["tampered"] = True
    registry.blobs[layer] = json.dumps(statement).encode()

    with pytest.raises(ImageRefusedError, match="does not match its digest"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_a_statement_from_another_builder_workflow_is_refused(monkeypatch, registry) -> None:
    other_builder = f"{PLATFORM}/.github/workflows/publish-images.yml@refs/tags/v0.3.0"
    _attest(registry, CATALOG_IMAGE, {**RELEASE, "job_workflow_ref": other_builder})

    with pytest.raises(ImageRefusedError, match="the workflow field"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_a_self_hosted_runner_is_admitted_when_the_catalog_publisher_declares_one(
    monkeypatch, registry
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE, {**RELEASE, "runner_environment": "self-hosted"})

    admission = await _admit(monkeypatch, _policy(runner="self-hosted"), CATALOG_IMAGE)

    assert admission.provenance[0].artifacts == (artifact,)


async def test_a_decoy_admits_nothing_and_every_valid_statement_is_a_candidate(
    monkeypatch, registry
) -> None:
    decoy = _attest(registry, CATALOG_IMAGE, {**RELEASE, "repository": "someone/fork"})
    with pytest.raises(ImageRefusedError, match="the repository field"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    valid = _attest(registry, CATALOG_IMAGE)
    beside_decoy = await _admit(monkeypatch, _policy(), CATALOG_IMAGE)
    assert beside_decoy.provenance[0].artifacts == (valid,)

    second = _attest(registry, CATALOG_IMAGE, {**RELEASE, "sha": "f" * 40})
    both = await _admit(monkeypatch, _policy(), CATALOG_IMAGE)
    assert set(both.provenance[0].artifacts) == {valid, second}
    assert decoy not in both.provenance[0].artifacts


async def test_a_catalog_image_without_provenance_is_refused_naming_the_first_release(
    monkeypatch, registry
) -> None:
    with pytest.raises(ImageRefusedError) as refused:
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    message = str(refused.value)
    assert CATALOG_IMAGE in message
    assert "provenance is required" in message
    assert "v0.3.0 is the first release" in message


async def test_a_locally_published_image_runs_under_staging_and_is_refused_under_production(
    monkeypatch, registry
) -> None:
    staging = await _admit(monkeypatch, _policy("staging"), CATALOG_IMAGE)

    assert staging.provenance == ()
    assert [image for image, _ in staging.signed()] == list(staging.images)
    assert registry.fetched("referrers") == 0
    with pytest.raises(ImageRefusedError, match="v0.3.0"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_a_tenant_image_needs_provenance_only_when_its_tenant_declares_a_publisher(
    monkeypatch, registry
) -> None:
    undeclared = await _admit(monkeypatch, _policy(), TENANT_IMAGE)
    assert undeclared.provenance == ()
    assert undeclared.signed()[0][1] == TENANT_PROFILE
    assert registry.fetched("referrers") == 0

    _attest(registry, TENANT_IMAGE, {**TENANT_RELEASE, "repository": "client/other"})
    with pytest.raises(ImageRefusedError, match="the repository field") as refused:
        await _admit(monkeypatch, _declaring(_policy()), TENANT_IMAGE)
    assert "client/other" in str(refused.value)

    own = _attest(registry, TENANT_IMAGE, TENANT_RELEASE)
    catalog = _attest(registry, CATALOG_IMAGE)
    admitted = await _admit(monkeypatch, _declaring(_policy()), TENANT_IMAGE, CATALOG_IMAGE)
    by_image = {str(found.image.requested): found for found in admitted.provenance}
    assert (by_image[TENANT_IMAGE].artifacts, by_image[TENANT_IMAGE].profile) == (
        (own,),
        TENANT_PROFILE,
    )
    assert (by_image[CATALOG_IMAGE].artifacts, by_image[CATALOG_IMAGE].profile) == (
        (catalog,),
        PRODUCTION_PROFILE,
    )


async def test_a_cached_field_result_skips_the_statement_fetch_and_the_pull_still_verifies(
    monkeypatch, registry
) -> None:
    artifact = _attest(registry, CATALOG_IMAGE)
    await _admit(monkeypatch, _policy(), CATALOG_IMAGE)
    fetched = (registry.fetched("manifests"), registry.fetched("blobs"))

    admission = await _admit(monkeypatch, _policy(), CATALOG_IMAGE)

    assert fetched == (1, 1)
    assert (registry.fetched("manifests"), registry.fetched("blobs")) == fetched
    assert f"{CATALOG_REPOSITORY}@{artifact}" in image_admission.verify_script(admission)


async def test_the_sandbox_verify_pod_runs_for_provenance_without_signature_verification(
    monkeypatch, registry
) -> None:
    policy = parse_policy(
        {
            "catalog": [f"{HOST}/{CATALOG_REPOSITORY}"],
            "provenance": {
                "required": True,
                "catalog_publisher": {"profile_arn": PRODUCTION_PROFILE},
            },
        }
    )
    artifact = _attest(registry, CATALOG_IMAGE)
    _serve(monkeypatch, policy)
    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: TOKEN)
    scripts: list[str] = []

    class Ops:
        async def create(self, manifest) -> None:
            self.manifest = manifest

        async def wait_ready(self, pod, namespace) -> None:
            pass

        async def copy_in(self, pod, namespace, source_dir, dest_dir) -> None:
            pass

        async def exec_capture(self, pod, namespace, script, outputs=()):
            scripts.append(script)
            return 0, "", ""

        async def delete(self, pod, namespace) -> None:
            pass

    ops = Ops()
    settings = SimpleNamespace(
        openhands_sandbox_namespace="agent-sandbox",
        gate_engine_builder_image=CATALOG_IMAGE,
        sandbox_node_pool="",
    )

    await image_admission.admit_sandbox_image(CATALOG_IMAGE, settings, ops)

    assert ops.manifest["spec"]["serviceAccountName"] == "image-verifier"
    [script] = scripts
    assert f"_verify '' {CATALOG_IMAGE}" not in script
    assert f"{HOST}/{CATALOG_REPOSITORY}@{artifact}" in script


async def test_a_sandbox_verify_pod_that_could_not_check_the_image_is_retried(
    monkeypatch, registry
) -> None:
    policy = parse_policy(
        {
            "catalog": [f"{HOST}/{CATALOG_REPOSITORY}"],
            "provenance": {
                "required": True,
                "catalog_publisher": {"profile_arn": PRODUCTION_PROFILE},
            },
        }
    )
    _attest(registry, CATALOG_IMAGE)
    _serve(monkeypatch, policy)
    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: TOKEN)
    fault = f"{image_admission.VERIFY_UNAVAILABLE} the build provenance could not be checked\n"

    class Ops:
        async def create(self, manifest) -> None:
            pass

        async def wait_ready(self, pod, namespace) -> None:
            pass

        async def copy_in(self, pod, namespace, source_dir, dest_dir) -> None:
            pass

        async def exec_capture(self, pod, namespace, script, outputs=()):
            return image_admission.VERIFY_UNAVAILABLE_EXIT, "", fault

        async def delete(self, pod, namespace) -> None:
            self.deleted = True

    ops = Ops()
    settings = SimpleNamespace(
        openhands_sandbox_namespace="agent-sandbox",
        gate_engine_builder_image=CATALOG_IMAGE,
        sandbox_node_pool="",
    )

    with pytest.raises(image_admission.ImageVerifyUnavailableError, match="could not be checked"):
        await image_admission.admit_sandbox_image(CATALOG_IMAGE, settings, ops)
    assert ops.deleted


ENV_GATES = "config_version: 1\nprofile: private\ngates:\n  - name: semgrep\n    enabled: false\n"
REPOSITORIES = """config_version: 1
defaults:
  backend: local
repositories:
  svc:
    path: ../svc
"""
TICKETS = """config_version: 1
backend:
  repo_root: /srv/rebar-tickets
  project: ADSER
  default_repo: svc
  status_flow:
    work_started: in_progress
    ready_for_review: in_progress
    terminal: closed
"""
PRODUCTION_POLICY = (
    PERMISSIVE_IMAGE_POLICY
    + f"""preset: production
platform_registries: [{HOST}]
catalog: [{HOST}/{CATALOG_REPOSITORY}]
signatures:
  platform_profile: {PLATFORM_PROFILE}
provenance:
  catalog_publisher:
    profile_arn: {PRODUCTION_PROFILE}
"""
)


@pytest.fixture
def production(tmp_path, monkeypatch):
    environment = tmp_path / "env"
    environment.mkdir()
    (environment / "gates.yaml").write_text(ENV_GATES)
    (environment / "review-trust-root.yaml").write_text("version: 1\n")
    write_image_policy(environment, PRODUCTION_POLICY)
    configure_tenant(monkeypatch, environment)
    tenant_config.reset()
    yield get_settings().model_copy(
        update={
            "tenant": "adp",
            "ticket_backend": "rebar",
            "tenant_config_bucket": "",
            "semgrep_image": CATALOG_IMAGE,
        }
    )
    tenant_config.reset()


def _bundle(directory: Path, repositories: str = REPOSITORIES) -> Path:
    directory.mkdir(exist_ok=True)
    (directory / "repositories.yaml").write_text(repositories)
    (directory / "tickets.yaml").write_text(TICKETS)
    return directory


def test_activation_refuses_a_production_config_naming_a_catalog_image_without_provenance(
    registry, production, tmp_path
) -> None:
    with pytest.raises(ConfigError, match="SEMGREP_IMAGE: .*v0.3.0 is the first release"):
        validate_bundle(_bundle(tmp_path / "bundle"), production)

    _attest(registry, CATALOG_IMAGE)
    validate_bundle(_bundle(tmp_path / "bundle"), production)


def test_activation_refuses_a_builder_image_named_by_tag_under_signature_verification(
    registry, production, tmp_path
) -> None:
    _attest(registry, CATALOG_IMAGE)
    tagged = production.model_copy(
        update={
            "gate_engine_builder_image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/a/buildah:1"
        }
    )

    with pytest.raises(ConfigError, match="GATE_ENGINE_BUILDER_IMAGE: .* must name an @sha256:"):
        validate_bundle(_bundle(tmp_path / "bundle"), tagged)


def test_an_unreachable_registry_at_activation_keeps_the_bundle_unrefused_and_the_last_active(
    registry, production, tmp_path
) -> None:
    _attest(registry, CATALOG_IMAGE)
    source = _bundle(tmp_path / "source")
    rejected: list[str] = []
    store = BundleStore(tmp_path / "store", "adp")
    config = TenantConfig(
        production,
        DirectorySource(source, "adp"),
        store,
        on_rejected=lambda identity, reason: rejected.append(reason),
    )
    assert config.refresh() is True
    first = config.active

    _bundle(source, REPOSITORIES.replace("svc", "web"))
    registry.outage = True
    with pytest.raises(ProvenanceUnavailableError, match="503"):
        config.refresh()

    latest = config.source.latest()
    assert config.active == first
    assert rejected == []
    assert store.rejection(latest) is None
    registry.outage = False
    assert config.refresh() is True
    assert config.active == latest


async def test_an_unsigned_statement_is_never_a_candidate(monkeypatch, registry) -> None:
    _attest(registry, CATALOG_IMAGE, signed=False)

    with pytest.raises(ImageRefusedError, match="carries no signature"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_more_signed_statements_than_the_cap_is_refused_as_possible_flooding(
    monkeypatch, registry
) -> None:
    for index in range(image_admission.MAX_PROVENANCE_CANDIDATES + 1):
        _attest(registry, CATALOG_IMAGE, {**RELEASE, "sha": f"{index:040x}"})

    with pytest.raises(ImageRefusedError, match="may be flooded"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)


async def test_a_registry_slower_than_the_budget_leaves_provenance_unavailable(
    monkeypatch, registry
) -> None:
    _attest(registry, CATALOG_IMAGE)
    monkeypatch.setattr(image_admission, "PROVENANCE_BUDGET_SECONDS", -1.0)

    with pytest.raises(ProvenanceUnavailableError, match="within"):
        await _admit(monkeypatch, _policy(), CATALOG_IMAGE)
