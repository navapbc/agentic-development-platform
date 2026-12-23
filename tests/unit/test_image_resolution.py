"""Each run resolves its tagged images to digests at its start, and every pod uses those digests."""

from __future__ import annotations

import httpx
import pytest
from services.integration import image_resolution
from services.integration.image_resolution import (
    ImageResolutionError,
    bound_digests,
    recorded,
    resolve_digests,
)
from tests.support import configure_tenant, hermetic_settings, write_image_policy

ECR_TAG = "123456789012.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/buildah:release-v0.3.0"
LOCAL_TAG = "host.docker.internal:5001/semgrep:adp-local-v1"
OSV_TAG = "host.docker.internal:5001/osv-scanner:adp-local-v1"
ECR_DIGEST = "sha256:" + "e" * 64
LOCAL_DIGEST = "sha256:" + "1" * 64
TAGS_ALLOWED = """config_version: 1
preset: platform-development
registries: [registry.example/, host.docker.internal:5001/, docker.io/]
"""
SIGNED_SANDBOX = """config_version: 1
catalog: [registry.example/sandbox]
registries: [registry.example/]
signatures:
  verification: true
  platform_profile: arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform
"""


def _digest(name: str, character: str) -> tuple[str, str]:
    tag = f"registry.example/{name}:adp-local-v1"
    return tag, f"{tag}@sha256:{character * 64}"


BUILDER_TAG, BUILDER = _digest("buildah", "b")
ENGINE_TAG, ENGINE = _digest("gate-engine", "c")
SCANNER_TAG, SCANNER = _digest("semgrep", "d")
CHECKS_TAG, CHECKS = _digest("checks", "f")
SANDBOX_TAG, SANDBOX = _digest("sandbox", "a")


class _Ecr:
    def __init__(self, digest: str = ECR_DIGEST) -> None:
        self.calls: list[dict] = []
        self._digest = digest

    def describe_images(self, **kwargs):
        self.calls.append(kwargs)
        return {"imageDetails": [{"imageDigest": self._digest}]}


class _Registry:
    """The OCI distribution API of each registry a test serves, keyed by host."""

    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.routes.get(f"{request.method} {request.url}", httpx.Response(404))


@pytest.fixture
def network(monkeypatch):
    """Serve the ECR and registry APIs from stubs, and fail a test that reaches either unasked."""
    served = {"ecr": _Ecr(), "registry": _Registry({})}

    def ecr_client(region):
        served["ecr"].region = region
        return served["ecr"]

    monkeypatch.setattr(image_resolution, "_ecr_client", ecr_client)
    monkeypatch.setattr(
        image_resolution,
        "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(served["registry"])),
    )
    return served


def _local_route(repository: str = "semgrep") -> dict[str, httpx.Response]:
    url = f"https://host.docker.internal:5001/v2/{repository}/manifests/adp-local-v1"
    return {f"HEAD {url}": httpx.Response(200, headers={"Docker-Content-Digest": LOCAL_DIGEST})}


async def _record_manifest(monkeypatch, tmp_path, policy: str, **images):
    import services.coordination.manifest as coordination_manifest
    import services.orchestration.gates.config as gates_config
    import services.orchestration.temporal_activities.manifest as manifest_mod
    from services.orchestration.temporal_activities.manifest import (
        RecordManifestRequest,
        record_manifest,
    )

    bundle = configure_tenant(monkeypatch, tmp_path)
    write_image_policy(tmp_path, policy)
    (bundle / "repositories.yaml").write_text("config_version: 1\nrepositories: {}\n")
    settings = hermetic_settings(**images)
    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)

    async def bundle_version():
        return "0.3.0"

    async def models():
        return {}

    recorded_manifests = []

    class _Store:
        async def record(self, manifest):
            recorded_manifests.append(manifest)
            return coordination_manifest.ManifestRecord("event-1", manifest)

    gates = gates_config.parse_gates_config({"profile": "government"})
    monkeypatch.setattr(gates_config, "load_gates_config", lambda *args, **kwargs: gates)
    monkeypatch.setattr(manifest_mod, "_resolve_bundle_version", bundle_version)
    monkeypatch.setattr(manifest_mod, "_resolve_models", models)
    monkeypatch.setattr(coordination_manifest, "PostgresManifestStore", _Store)
    await record_manifest(RecordManifestRequest(execution_id="exec-1", task_id="ADP-1"))
    return recorded_manifests[0]


async def test_an_ecr_tag_and_a_local_registry_tag_resolve_into_the_run_manifest(
    monkeypatch, tmp_path, network
) -> None:
    network["registry"].routes.update(_local_route() | _local_route("osv-scanner"))

    manifest = await _record_manifest(
        monkeypatch,
        tmp_path,
        TAGS_ALLOWED,
        gate_engine_builder_image=ECR_TAG,
        semgrep_image=LOCAL_TAG,
        osv_scanner_image=OSV_TAG,
    )

    assert manifest.image_digests == {
        ECR_TAG: f"{ECR_TAG}@{ECR_DIGEST}",
        LOCAL_TAG: f"{LOCAL_TAG}@{LOCAL_DIGEST}",
        OSV_TAG: f"{OSV_TAG}@{LOCAL_DIGEST}",
    }
    assert network["ecr"].calls == [
        {
            "registryId": "123456789012",
            "repositoryName": "agentic-platform/buildah",
            "imageIds": [{"imageTag": "release-v0.3.0"}],
        }
    ]
    assert network["ecr"].region == "us-east-1"
    assert manifest.to_dict()["image_digests"] == manifest.image_digests


async def test_a_digest_only_policy_resolves_no_tag(monkeypatch, tmp_path, network) -> None:
    manifest = await _record_manifest(
        monkeypatch,
        tmp_path,
        "config_version: 1\nregistries: [registry.example/]\n",
        semgrep_image=LOCAL_TAG,
    )

    assert manifest.image_digests == {}
    assert network["ecr"].calls == []
    assert network["registry"].requests == []


async def test_a_tag_that_does_not_resolve_fails_the_run_start_naming_the_image(
    monkeypatch, tmp_path, network
) -> None:
    with pytest.raises(ImageResolutionError, match=LOCAL_TAG) as raised:
        await _record_manifest(monkeypatch, tmp_path, TAGS_ALLOWED, semgrep_image=LOCAL_TAG)

    assert not getattr(raised.value, "non_retryable", False)


async def test_an_ecr_tag_with_no_image_or_a_digest_of_another_algorithm_fails_naming_it(
    network,
) -> None:
    class _Missing(_Ecr):
        def describe_images(self, **kwargs):
            self.calls.append(kwargs)
            return {"imageDetails": []}

    network["ecr"] = _Missing()
    with pytest.raises(ImageResolutionError, match="ECR holds no image tagged release-v0.3.0"):
        await resolve_digests([ECR_TAG])

    network["ecr"] = _Ecr(digest="sha512:" + "a" * 128)
    with pytest.raises(ImageResolutionError, match="which is not a sha256 digest"):
        await resolve_digests([ECR_TAG])


async def test_a_digest_reference_resolves_without_a_registry_call(network) -> None:
    pinned = f"{LOCAL_TAG}@{LOCAL_DIGEST}"

    assert await resolve_digests([pinned]) == {}
    assert recorded(pinned) == pinned
    assert network["ecr"].calls == []
    assert network["registry"].requests == []


async def test_a_public_registry_tag_resolves_with_an_anonymous_token(network) -> None:
    manifest = "https://registry-1.docker.io/v2/semgrep/semgrep/manifests/1.177.0"
    realm = "https://auth.docker.io/token"
    challenge = (
        f'Bearer realm="{realm}",service="registry.docker.io",'
        'scope="repository:semgrep/semgrep:pull"'
    )
    authorized = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.copy_with(query=None) == realm:
            assert dict(request.url.params) == {
                "service": "registry.docker.io",
                "scope": "repository:semgrep/semgrep:pull",
            }
            return httpx.Response(200, json={"token": "anonymous"})
        assert (request.method, str(request.url)) == ("HEAD", manifest)
        if request.headers.get("Authorization") == "Bearer anonymous":
            authorized.append(request.headers["Accept"])
            return httpx.Response(200, headers={"Docker-Content-Digest": LOCAL_DIGEST})
        return httpx.Response(401, headers={"WWW-Authenticate": challenge})

    network["registry"] = handler
    reference = "docker.io/semgrep/semgrep:1.177.0"

    assert await resolve_digests([reference]) == {reference: f"{reference}@{LOCAL_DIGEST}"}
    assert "application/vnd.oci.image.index.v1+json" in authorized[0]


class _Ops:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.scripts: list[str] = []

    async def create(self, manifest):
        self.created.append(manifest)

    async def wait_ready(self, pod, namespace):
        return None

    async def copy_in(self, pod, namespace, source_dir, dest_dir):
        return None

    async def copy_out(self, pod, namespace, source_dir, dest_dir, manifest_path):
        return None

    async def exec_capture(self, pod, namespace, script, outputs=()):
        self.scripts.append(script)
        return 0, "{}", ""

    async def delete(self, pod, namespace):
        return None

    def pod_image(self) -> str:
        return self.created[0]["spec"]["containers"][0]["image"]


@pytest.fixture
def admitted(monkeypatch, tmp_path):
    """Admit pod images under the platform policy, recording each list admit_images receives."""
    from services.orchestration.gates import image_admission

    write_image_policy(configure_tenant(monkeypatch, tmp_path).parent.parent, TAGS_ALLOWED)
    lists: list[list[str]] = []
    admit_images = image_admission.admit_images

    async def recording(images):
        images = list(images)
        lists.append(images)
        return await admit_images(images)

    monkeypatch.setattr(image_admission, "admit_images", recording)
    return lists


async def test_a_gate_engine_pod_runs_the_recorded_digests(admitted, tmp_path) -> None:
    from services.orchestration.gates.pod_runner import PodEngineRunner, PodEngineSpec

    ops = _Ops()
    spec = PodEngineSpec(
        name="ai-review",
        execution_id="exec-1",
        checkout_dir=str(tmp_path),
        entrypoint="review.sh",
        base_ref="main",
        image=ENGINE_TAG,
    )
    with bound_digests({BUILDER_TAG: BUILDER, ENGINE_TAG: ENGINE}):
        await PodEngineRunner(ops, builder_image=BUILDER_TAG).run_engine(spec)

    assert ops.pod_image() == BUILDER
    assert f"img={ENGINE}" in ops.scripts[0]
    assert admitted == [[ENGINE, BUILDER]]


async def test_a_scanner_pod_runs_the_recorded_digests(admitted) -> None:
    from services.orchestration.gates.scanner_pod import PodCommandRunner

    ops = _Ops()
    runner = PodCommandRunner(SCANNER_TAG, scanner="semgrep", ops=ops, builder_image=BUILDER_TAG)
    with bound_digests({BUILDER_TAG: BUILDER, SCANNER_TAG: SCANNER}):
        await runner(["semgrep", "scan"], "")
        assert runner.image == SCANNER

    assert ops.pod_image() == BUILDER
    assert SCANNER in ops.scripts[0]
    assert admitted == [[SCANNER]]


async def test_a_checks_pod_runs_the_recorded_digests(admitted, tmp_path) -> None:
    from services.orchestration.checks.runner import ChecksRunner, ChecksSpec

    ops = _Ops()
    spec = ChecksSpec(
        repo="svc",
        execution_id="exec-1",
        checkout_dir=str(tmp_path),
        command="make test",
        image=CHECKS_TAG,
    )
    with bound_digests({BUILDER_TAG: BUILDER, CHECKS_TAG: CHECKS}):
        await ChecksRunner(ops, builder_image=BUILDER_TAG).run_checks(spec)

    assert ops.pod_image() == BUILDER
    assert f"img={CHECKS}" in ops.scripts[0]
    assert admitted == [[CHECKS, BUILDER]]


async def test_the_sandbox_pod_and_its_signature_check_run_the_recorded_digests(
    monkeypatch, tmp_path
) -> None:
    from services.orchestration.gates.image_admission import admit_sandbox_image
    from services.orchestration.temporal_activities import implementation

    bundle = configure_tenant(monkeypatch, tmp_path)
    write_image_policy(bundle.parent.parent, SIGNED_SANDBOX)
    (bundle / "repositories.yaml").write_text(
        "config_version: 1\nrepositories:\n  svc: {}\n", encoding="utf-8"
    )
    settings = hermetic_settings(
        openhands_agent_server_image=SANDBOX_TAG, gate_engine_builder_image=BUILDER_TAG
    )
    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)
    ops = _Ops()
    with bound_digests({SANDBOX_TAG: SANDBOX, BUILDER_TAG: BUILDER}):
        runtime = implementation._build_runtime("svc", model_api_key="sk-run")
        await admit_sandbox_image(runtime.image, settings, ops)

    assert runtime.image == SANDBOX
    assert ops.pod_image() == BUILDER
    assert "notation verify --verbose" in ops.scripts[0]
    assert f"_verify '' registry.example/sandbox@sha256:{'a' * 64};" in ops.scripts[0]


async def test_a_run_without_recorded_digests_keeps_its_bundle_references(admitted) -> None:
    from services.orchestration.gates.scanner_pod import PodCommandRunner

    ops = _Ops()
    await PodCommandRunner(SCANNER, scanner="semgrep", ops=ops, builder_image=BUILDER)(
        ["semgrep", "scan"], ""
    )

    assert ops.pod_image() == BUILDER
    assert admitted == [[SCANNER]]
