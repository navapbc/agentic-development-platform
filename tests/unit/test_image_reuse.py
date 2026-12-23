"""A workstation reload pulls the low-churn images ECR holds for its sources and builds the rest."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from botocore.exceptions import EndpointConnectionError, NoCredentialsError
from scripts import build_capacity, image_reuse, publish_temporal_images
from scripts.docker_api import DockerError
from scripts.image_reuse import LOW_CHURN, Source
from scripts.publish_platform_images import (
    CLICKHOUSE,
    LANGFUSE_WEB,
    REPO_ROOT,
    build_context,
    content_hash,
)
from scripts.publish_temporal_images import ImageSpec
from services.integration import image_policy
from tests.unit._docker_client_fake import FakeDocker

REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
DIGEST = "sha256:" + "d" * 64
PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/platform"
OTHER_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/production"
COMPOSE = "docker compose --env-file config/local/platform.env -f compose.yaml"


class FakeEcr:
    """ECR holding the tags each repository names, or refusing every call when unreachable."""

    def __init__(self, tags: dict[str, list[str]] | None = None, *, unreachable=False) -> None:
        self.tags = tags or {}
        self.unreachable = unreachable
        self.calls = 0

    def describe_images(self, repositoryName, imageIds):
        self.calls += 1
        if self.unreachable:
            raise EndpointConnectionError(endpoint_url=f"https://api.ecr.{REGISTRY}")
        [wanted] = imageIds
        if wanted["imageTag"] in self.tags.get(repositoryName, []):
            return {"imageDetails": [{"imageDigest": DIGEST}]}
        raise self.exceptions.ImageNotFoundException()

    def get_authorization_token(self):
        return {"authorizationData": [{"authorizationToken": "QVdTOnRva2Vu"}]}

    class exceptions:  # noqa: N801
        class ImageNotFoundException(Exception):
            pass


def _encoded(document: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(document).encode()).decode().rstrip("=")


class SignedRegistry:
    """The OCI API of the platform ECR, serving a Notation signature of `profile` per digest."""

    def __init__(self, profile: str | None = PROFILE, target: str = DIGEST) -> None:
        envelope = json.dumps(
            {
                "protected": _encoded(
                    {"com.amazonaws.signer.signingProfileVersion": f"{profile}/v1"}
                ),
                "payload": _encoded({"targetArtifact": {"digest": target}}),
                "signature": "c2ln",
                "header": {},
            }
        ).encode()
        self.envelope = envelope
        self.layer = f"sha256:{hashlib.sha256(envelope).hexdigest()}"
        self.signature = "sha256:" + "5" * 64
        self.profile = profile

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/referrers/" in path:
            manifests = []
            if self.profile is not None:
                manifests = [
                    {
                        "digest": self.signature,
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "artifactType": "application/vnd.cncf.notary.signature",
                    }
                ]
            return httpx.Response(200, json={"schemaVersion": 2, "manifests": manifests})
        if path.endswith(f"/manifests/{self.signature}"):
            layer = {"mediaType": "application/jose+json", "digest": self.layer}
            return httpx.Response(200, json={"layers": [layer]})
        if path.endswith(f"/blobs/{self.layer}"):
            return httpx.Response(200, content=self.envelope)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def _build_profile(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "build-profile.json")


class Recorder:
    """The docker CLI and daemon, answering compose config with the services the test names."""

    def __init__(
        self, services: dict[str, dict] | None = None, local_images: set[str] | None = None
    ) -> None:
        self.services = services or {}
        self.local_images = local_images or set()
        self.calls: list[list[str]] = []
        self.docker = FakeDocker(self.calls, present=lambda image: image in self.local_images)

    def __call__(self, args, **kwargs) -> subprocess.CompletedProcess:
        if args[0] == "git":
            return subprocess.run(args, **kwargs)
        self.calls.append(list(args))
        if "config" in args:
            body = {"name": "agentic-dev-platform", "services": self.services}
            return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def builds(self) -> list[str]:
        batches = [call for call in self.calls if "build" in call]
        return sorted(
            name for call in batches for name in call[call.index("AGENT_BUILD_ID=b1") + 1 :]
        )


@pytest.fixture
def recorder(monkeypatch):
    """Return a Recorder factory whose daemon each Docker client of image_reuse reaches."""

    def make(services=None, local_images=None) -> Recorder:
        made = Recorder(services, local_images)
        made.docker.install(monkeypatch, image_reuse)
        return made

    return make


def _tag(spec, *, release=False, root=REPO_ROOT) -> str:
    prefix = "release-0.3.0" if release else "0.3.0"
    return f"{prefix}-{content_hash(spec, root)}-arm64"


def _source(ecr: FakeEcr, registry: SignedRegistry | None = None) -> Source:
    return Source(
        ecr=ecr,
        registry=REGISTRY,
        arch="arm64",
        profile=PROFILE,
        token="QVdTOnRva2Vu",
        registry_client=(registry or SignedRegistry()).client,
    )


@pytest.mark.parametrize("release", [False, True])
def test_a_published_tag_for_these_sources_is_pulled_and_tagged_in_place_of_a_build(
    release, recorder
):
    ecr = FakeEcr({f"agentic-platform/{CLICKHOUSE.name}": [_tag(CLICKHOUSE, release=release)]})
    run = recorder()

    reused = image_reuse.reuse({"clickhouse": (CLICKHOUSE, "local-clickhouse")}, _source(ecr))

    reference = f"{REGISTRY}/agentic-platform/clickhouse@{DIGEST}"
    assert reused == {"clickhouse"}
    assert run.calls == [
        ["docker", "pull", "--platform", "linux/arm64", reference],
        ["docker", "tag", reference, "local-clickhouse"],
    ]
    [auth] = run.docker.auths
    assert (auth.username, auth.password, auth.server) == ("AWS", "token", REGISTRY)


def test_a_release_mode_component_is_matched_by_its_content_hash_not_its_upstream_tag():
    from scripts.publish_platform_images import LANGFUSE_WORKER

    with build_context(REPO_ROOT) as context:
        tag = _tag(LANGFUSE_WORKER, root=context)
        dockerfile = context / LANGFUSE_WORKER.dockerfile
        text = dockerfile.read_text(encoding="utf-8")
        assert "ARG LANGFUSE_WORKER_IMAGE_MODE=release" in text
        ecr = FakeEcr({"agentic-platform/langfuse-worker": [tag, "4.97.0"]})
        reference = _source(ecr).published(LANGFUSE_WORKER, context)
        dockerfile.write_text(
            text.replace("LANGFUSE_WORKER_IMAGE_MODE=release", "LANGFUSE_WORKER_IMAGE_MODE=build"),
            encoding="utf-8",
        )
        rebuilt = _source(ecr).published(LANGFUSE_WORKER, context)

    assert reference == f"{REGISTRY}/agentic-platform/langfuse-worker@{DIGEST}"
    assert rebuilt == ""


def test_a_missing_tag_or_an_unreachable_registry_leaves_the_image_to_the_build(capsys, recorder):
    run = recorder()
    images = {"clickhouse": (CLICKHOUSE, "local-clickhouse")}

    assert image_reuse.reuse(images, _source(FakeEcr())) == set()
    assert image_reuse.reuse(images, _source(FakeEcr(unreachable=True))) == set()

    assert run.calls == []
    printed = capsys.readouterr().out.splitlines()
    assert (
        printed[0]
        == "[image-reuse] clickhouse: no published tag carries these sources, so it builds"
    )
    assert printed[1].startswith(
        "[image-reuse] clickhouse: the published image could not be pulled"
    )


def test_a_pull_that_times_out_leaves_the_image_to_the_build(monkeypatch, capsys):
    ecr = FakeEcr({f"agentic-platform/{CLICKHOUSE.name}": [_tag(CLICKHOUSE)]})

    class Hangs(FakeDocker):
        def pull(self, image, platform="", auth=None):
            raise DockerError("the docker daemon did not answer POST /images/create: timed out")

    Hangs().install(monkeypatch, image_reuse)
    images = {"clickhouse": (CLICKHOUSE, "local-clickhouse")}

    assert image_reuse.reuse(images, _source(ecr)) == set()
    assert "the published image could not be pulled" in capsys.readouterr().out


SERVICES = {
    "clickhouse": {"build": {}, "image": "agentic-dev-platform-clickhouse:local"},
    "langfuse-web": {"build": {}, "image": "agentic-dev-platform-langfuse-web:local"},
    "workflow-worker": {"build": {}},
    "postgres": {"image": "postgres:17"},
}


def _policy(monkeypatch, preset: str, profile: str = PROFILE) -> None:
    signatures = {"platform_profile": profile} if profile else {}
    policy = image_policy.parse_policy({"preset": preset, "signatures": signatures})
    monkeypatch.setattr(image_policy, "load_policy", lambda root=None: policy)
    monkeypatch.delenv("IMAGE_SIGNING_PROFILE_ARN", raising=False)


def _session(ecr):
    clients = {"sts": SimpleNamespace(get_caller_identity=lambda: {"Account": "123456789012"})}
    clients["ecr"] = ecr
    return lambda region_name: SimpleNamespace(client=lambda service: clients[service])


def test_the_compose_build_builds_only_the_services_no_published_image_was_pulled_for(
    monkeypatch, recorder
):
    _policy(monkeypatch, "platform-development")
    monkeypatch.setattr(Source, "signed", lambda self, reference: self.profile == PROFILE)
    ecr = FakeEcr({"agentic-platform/clickhouse": [_tag(CLICKHOUSE)]})
    run = recorder(SERVICES)

    built = image_reuse.compose_build(COMPOSE, "b1", "arm64", run, _session(ecr))

    assert built == ["langfuse-web", "workflow-worker"]
    assert run.builds() == ["langfuse-web", "workflow-worker"]
    assert [
        "docker",
        "tag",
        f"{REGISTRY}/agentic-platform/clickhouse@{DIGEST}",
        "agentic-dev-platform-clickhouse:local",
    ] in run.calls
    assert not [call for call in run.calls if "push" in call]


def test_a_temporal_service_is_pulled_under_the_tag_the_temporal_publisher_writes(
    monkeypatch, recorder
):
    _policy(monkeypatch, "platform-development")
    monkeypatch.setattr(Source, "signed", lambda self, reference: self.profile == PROFILE)
    [server] = [spec for spec in publish_temporal_images.IMAGES if spec.name == "temporal-server"]
    with build_context(REPO_ROOT) as context:
        tag = publish_temporal_images.image_tag(server, context, "arm64")
    ecr = FakeEcr({"agentic-platform/temporal-server": [tag]})
    run = recorder(
        {
            "temporal": {"build": {}, "image": "agentic-dev-platform-temporal:local"},
            "workflow-worker": {"build": {}},
        }
    )

    built = image_reuse.compose_build(COMPOSE, "b1", "arm64", run, _session(ecr))

    assert built == ["workflow-worker"]
    assert [
        "docker",
        "tag",
        f"{REGISTRY}/agentic-platform/temporal-server@{DIGEST}",
        "agentic-dev-platform-temporal:local",
    ] in run.calls


def test_a_reload_without_an_aws_session_builds_every_service_and_says_why(
    monkeypatch, capsys, recorder
):
    _policy(monkeypatch, "platform-development")

    def no_session(region_name):
        raise NoCredentialsError()

    run = recorder(SERVICES)

    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    assert run.builds() == ["clickhouse", "langfuse-web", "workflow-worker"]
    [line] = capsys.readouterr().out.splitlines()
    assert line.startswith(
        "[image-reuse] the published images are not used, because no AWS session"
    )


def test_client_development_never_reads_the_registry(monkeypatch, recorder):
    _policy(monkeypatch, "client-development")
    ecr = FakeEcr({"agentic-platform/clickhouse": [_tag(CLICKHOUSE)]})

    def session(region_name):
        raise AssertionError("client development reads no registry")

    run = recorder(SERVICES)
    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, session)

    assert ecr.calls == 0
    assert run.builds() == ["clickhouse", "langfuse-web", "workflow-worker"]


def test_the_platform_and_eks_deployer_images_are_never_reused():
    assert {"platform", "eks-deployer"}.isdisjoint(LOW_CHURN)
    assert {LANGFUSE_WEB.name, CLICKHOUSE.name, "opa", "buildah", "checks-python"} <= set(LOW_CHURN)
    assert "workflow-worker" not in image_reuse.COMPOSE_IMAGES


@pytest.mark.parametrize(
    ("registry", "reason"),
    [
        (SignedRegistry(profile=None), "no signature"),
        (SignedRegistry(profile=OTHER_PROFILE), "another profile"),
        (SignedRegistry(target="sha256:" + "e" * 64), "another digest"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_an_image_no_platform_signature_targets_is_left_to_the_build(
    registry, reason, capsys, recorder
):
    ecr = FakeEcr({f"agentic-platform/{CLICKHOUSE.name}": [_tag(CLICKHOUSE)]})
    run = recorder()

    reused = image_reuse.reuse(
        {"clickhouse": (CLICKHOUSE, "local-clickhouse")}, _source(ecr, registry)
    )

    assert reused == set()
    assert run.calls == []
    assert capsys.readouterr().out.strip() == (
        f"[image-reuse] clickhouse: no signature of {PROFILE} targets "
        f"{REGISTRY}/agentic-platform/clickhouse@{DIGEST}, so it builds"
    )


def test_a_tag_that_only_ends_in_the_content_hash_is_not_reused():
    suffix = f"{content_hash(CLICKHOUSE, REPO_ROOT)}-arm64"
    ecr = FakeEcr({f"agentic-platform/{CLICKHOUSE.name}": [f"pushed-by-anyone-{suffix}"]})

    assert _source(ecr).published(CLICKHOUSE) == ""


def test_a_preset_that_reuses_without_a_platform_profile_builds_every_service_and_says_why(
    monkeypatch, capsys, recorder
):
    _policy(monkeypatch, "platform-development", profile="")

    def session(region_name):
        raise AssertionError("no registry is read without a profile to check signatures against")

    run = recorder(SERVICES)
    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, session)

    assert run.builds() == ["clickhouse", "langfuse-web", "workflow-worker"]
    assert "names no signatures.platform_profile" in capsys.readouterr().out


LANGFUSE_SERVICES = {
    "langfuse-web": {
        "build": {"context": str(REPO_ROOT), "dockerfile": "docker/langfuse.Dockerfile"},
        "image": "agentic-dev-platform-langfuse-web:local",
    },
    "langfuse-worker": {
        "build": {"context": str(REPO_ROOT), "dockerfile": "docker/langfuse.Dockerfile"},
        "image": "agentic-dev-platform-langfuse-worker:local",
    },
    "workflow-worker": {"build": {"context": str(REPO_ROOT), "dockerfile": "docker/Dockerfile"}},
}


def _no_reuse(monkeypatch, tmp_path):
    _policy(monkeypatch, "platform-development")
    monkeypatch.setenv("AL2023_IMAGE", "al2023-base")

    def no_session(region_name):
        raise NoCredentialsError()

    return no_session


def test_the_langfuse_services_build_alone_after_the_others(monkeypatch, tmp_path, recorder):
    no_session = _no_reuse(monkeypatch, tmp_path)
    run = recorder(LANGFUSE_SERVICES)

    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    builds = [call[call.index("AGENT_BUILD_ID=b1") + 1 :] for call in run.calls if "build" in call]
    assert builds == [["workflow-worker"], ["langfuse-web"], ["langfuse-worker"]]


def test_a_langfuse_service_that_cannot_fit_is_refused_before_any_service_builds(
    monkeypatch, tmp_path, capsys, recorder
):
    _no_reuse(monkeypatch, tmp_path)
    dockerfile = (REPO_ROOT / LANGFUSE_WEB.dockerfile).read_text(encoding="utf-8")
    peak = {
        "disk_mib": 0,
        "memory_mib": 8000,
        "dockerfile": build_capacity.dockerfile_digest(dockerfile),
    }
    (tmp_path / "build-profile.json").write_text(json.dumps({"langfuse-web": peak}))
    monkeypatch.setattr(
        build_capacity, "current", lambda image: build_capacity.Capacity(8000, 6000, 1, 1, 4)
    )
    run = recorder(LANGFUSE_SERVICES)
    monkeypatch.setattr(image_reuse.process, "run", run)
    monkeypatch.setattr(image_reuse, "reuse_source", lambda arch, log, factory: None)

    assert image_reuse.main(["--compose", COMPOSE, "--build-id", "b1"]) == 1

    assert run.builds() == []
    printed = capsys.readouterr().out
    assert "BUILD REFUSED" in printed and "Required:     8000 MiB" in printed


def _langfuse_web_sources_tag() -> str:
    with build_context(REPO_ROOT) as context:
        return f"agentic-dev-platform-langfuse-web:sources-{content_hash(LANGFUSE_WEB, context)}"


def test_a_langfuse_build_tags_the_image_with_its_sources(monkeypatch, tmp_path, recorder):
    no_session = _no_reuse(monkeypatch, tmp_path)
    run = recorder(LANGFUSE_SERVICES)

    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    tag = ["docker", "tag", "agentic-dev-platform-langfuse-web:local", _langfuse_web_sources_tag()]
    assert tag in run.calls


def test_a_langfuse_image_built_here_from_the_same_sources_is_not_built_again(
    monkeypatch, tmp_path, recorder
):
    no_session = _no_reuse(monkeypatch, tmp_path)
    marker = _langfuse_web_sources_tag()
    run = recorder(LANGFUSE_SERVICES, local_images={marker})

    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    builds = [call[call.index("AGENT_BUILD_ID=b1") + 1 :] for call in run.calls if "build" in call]
    assert builds == [["workflow-worker"], ["langfuse-worker"]]
    assert ["docker", "tag", marker, "agentic-dev-platform-langfuse-web:local"] in run.calls


def test_the_collector_is_found_under_its_upstream_version_tag():
    from scripts.publish_platform_images import COLLECTOR, image_version

    with build_context(REPO_ROOT) as context:
        tag = f"{image_version(COLLECTOR, context)}-{content_hash(COLLECTOR, context)}-arm64"
        reference = _source(FakeEcr({"agentic-platform/otel-collector": [tag]})).published(
            COLLECTOR, context
        )

    assert not tag.startswith("0.3.0-")
    assert reference == f"{REGISTRY}/agentic-platform/otel-collector@{DIGEST}"


def test_files_git_ignores_in_the_checkout_leave_the_published_hash_unchanged(
    monkeypatch, tmp_path, recorder
):
    spec = ImageSpec("service", "Dockerfile", ("src",))
    for root in (tmp_path / "published", tmp_path / "checkout"):
        (root / "src").mkdir(parents=True)
        (root / "Dockerfile").write_text("FROM scratch\n")
        (root / "src" / "app.py").write_text("print('app')\n")
        (root / ".gitignore").write_text("__pycache__/\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    (tmp_path / "checkout" / "src" / "__pycache__").mkdir()
    (tmp_path / "checkout" / "src" / "__pycache__" / "app.cpython-314.pyc").write_bytes(b"\0")
    tag = f"0.3.0-{content_hash(spec, tmp_path / 'published')}-arm64"
    monkeypatch.setattr(Source, "signed", lambda self, reference: True)
    recorder()

    reused = image_reuse.reuse(
        {"service": (spec, "local-service")},
        _source(FakeEcr({"agentic-platform/service": [tag]})),
        root=tmp_path / "checkout",
    )

    assert reused == {"service"}
    assert content_hash(spec, tmp_path / "checkout") != content_hash(spec, tmp_path / "published")


@pytest.fixture
def langfuse_web_build_mode(monkeypatch) -> list[tuple[str, str]]:
    """Pin langfuse-web to build mode on an 8 GiB Docker host, and answer its comparison."""
    from scripts import base_versions, build_mode_findings

    load = base_versions.load
    monkeypatch.setattr(
        base_versions, "load", lambda *path: {**load(*path), "LANGFUSE_WEB_IMAGE_MODE": "build"}
    )
    monkeypatch.setattr(
        build_capacity, "current", lambda image: build_capacity.Capacity(7841, 6000, 1, 1, 4)
    )
    compared: list[tuple[str, str]] = []

    def section(name, arch):
        compared.append((name, arch))
        return ["Release findings the build fixes (stub):"]

    monkeypatch.setattr(build_mode_findings, "section", section)
    return compared


def test_a_build_mode_langfuse_web_without_a_recorded_peak_stops_the_compose_build(
    monkeypatch, tmp_path, recorder, langfuse_web_build_mode
):
    no_session = _no_reuse(monkeypatch, tmp_path)
    run = recorder(LANGFUSE_SERVICES)

    with pytest.raises(build_capacity.CapacityError, match="can never provide 13312 MiB"):
        image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    assert run.builds() == []
    assert langfuse_web_build_mode == [("langfuse-web", "arm64")]


def test_a_pulled_build_mode_langfuse_web_is_never_checked(
    monkeypatch, tmp_path, recorder, langfuse_web_build_mode
):
    no_session = _no_reuse(monkeypatch, tmp_path)
    monkeypatch.setattr(image_reuse, "reuse", lambda images, source: {"langfuse-web"})
    run = recorder(LANGFUSE_SERVICES)

    image_reuse.compose_build(COMPOSE, "b1", "arm64", run, no_session)

    assert run.builds() == ["langfuse-worker", "workflow-worker"]
    assert langfuse_web_build_mode == []
