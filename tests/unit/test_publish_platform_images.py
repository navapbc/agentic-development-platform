"""Building, tagging, and mirroring the images the platform ECS services run."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import shutil
import subprocess
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from scripts import base_versions, image_signing
from scripts import publish_platform_images as publisher
from scripts.docker_api import Completed
from tests.unit._docker_client_fake import FakeDocker

REPO_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = "111111111111.dkr.ecr.us-east-1.amazonaws.com"
DIGEST = "sha256:" + "a" * 64


class _ImageNotFound(Exception):
    pass


class _Paginator:
    def __init__(self, ecr: _FakeEcr) -> None:
        self._ecr = ecr

    def paginate(self, repositoryName: str, filter: dict[str, str]):
        details = [
            {"imageDigest": digest, "imageTags": [tag]}
            for (repository, tag), digest in self._ecr.pushed.items()
            if repository == repositoryName
        ]
        yield {"imageDetails": details}


class _FakeEcr:
    class exceptions:
        ImageNotFoundException = _ImageNotFound

    def __init__(self, pushed: dict[tuple[str, str], str] | None = None) -> None:
        self.pushed = dict(pushed or {})

    def describe_images(self, repositoryName: str, imageIds: list[dict[str, str]]):
        key = (repositoryName, imageIds[0]["imageTag"])
        if key not in self.pushed:
            raise _ImageNotFound
        return {"imageDetails": [{"imageDigest": self.pushed[key]}]}

    def get_paginator(self, name: str) -> _Paginator:
        assert name == "describe_images"
        return _Paginator(self)

    def get_authorization_token(self):
        token = base64.b64encode(b"AWS:secret").decode()
        return {"authorizationData": [{"authorizationToken": token}]}


_MEMINFO = (
    "MemTotal: 16097280 kB\nMemAvailable: 8894464 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n"
    "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
    "overlay 205313000 134375176 60435732 69% /\n"
)


@pytest.fixture(autouse=True)
def _build_profile(monkeypatch, tmp_path) -> None:
    """Answer the capacity probe the publisher runs, as a 12 CPU, 16 GiB Docker host would."""
    from scripts import build_capacity

    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "build-profile.json")
    monkeypatch.setattr(build_capacity, "current", lambda image: build_capacity.parse(_MEMINFO, 12))


@pytest.fixture(autouse=True)
def _daemon(monkeypatch) -> FakeDocker:
    """Answer each Docker client of the publish as a daemon that holds every image."""
    from scripts import al2023_base

    return FakeDocker().install(monkeypatch, publisher, al2023_base, image_signing)


@pytest.fixture
def commands(monkeypatch) -> list[list[str]]:
    """Record every command, pushing the image a build or copy names with a fixed digest."""
    recorded: list[list[str]] = []

    def _run(command, **_):
        recorded.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    return recorded


def _pushes(ecr: _FakeEcr, commands: list[list[str]]) -> None:
    for command in commands:
        if "--tag" in command:
            image = command[command.index("--tag") + 1]
            repository, _, tag = image.removeprefix(f"{REGISTRY}/").partition(":")
            copied = "imagetools" in command and "@" in command[-1]
            ecr.pushed[(repository, tag)] = command[-1].split("@")[1] if copied else DIGEST


def test_the_collector_and_opa_versions_come_from_their_pinned_bases() -> None:
    collector = (REPO_ROOT / "docker/otel-collector.Dockerfile").read_text(encoding="utf-8")
    opa = (REPO_ROOT / "docker/go-components.Dockerfile").read_text(encoding="utf-8")

    pins = base_versions.load()
    collector_version = pins["OTEL_COLLECTOR_IMAGE"].split(":")[1].split("@")[0]

    assert publisher.base_image_version(collector, "opentelemetry-collector-contrib") == (
        collector_version
    )
    assert publisher.pinned_version(opa, "OPA_VERSION") == pins["OPA_VERSION"].removeprefix("v")


def test_a_base_image_without_a_digest_is_refused() -> None:
    with pytest.raises(publisher.PublishError, match="pins no openpolicyagent/opa image"):
        publisher.base_image_version("FROM openpolicyagent/opa:1.20.1\n", "openpolicyagent/opa")


def test_the_platform_and_litellm_images_pin_the_rds_ca_bundle_the_temporal_images_pin() -> None:
    def checksum(path: str) -> str:
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        match = re.search(r"^ARG RDS_CA_BUNDLE_SHA256=([0-9a-f]{64})$", text, re.M)
        assert match is not None
        return match.group(1)

    for path in ("docker/Dockerfile", "docker/litellm.Dockerfile"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert 'echo "${RDS_CA_BUNDLE_SHA256}  /out/rds-global-bundle.pem" | sha256sum -c -' in text
        assert "COPY --from=rds-ca --chmod=0444 /out/rds-global-bundle.pem" in text
        assert checksum(path) == checksum("docker/temporal.Dockerfile")


def test_the_source_hash_follows_the_architecture() -> None:
    plain = publisher.platform_source_hash(REPO_ROOT, "arm64")

    assert plain == publisher.platform_source_hash(REPO_ROOT, "arm64")
    assert plain != publisher.platform_source_hash(REPO_ROOT, "amd64")


def test_sources_already_published_reuse_their_image_and_build_id(commands) -> None:
    source_hash = publisher.platform_source_hash(REPO_ROOT, "arm64")
    tag = f"0.3.0.20261101000000-{source_hash}-arm64"
    ecr = _FakeEcr({("agentic-platform/platform", tag): DIGEST})
    platform = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")

    reference = platform.platform(REPO_ROOT)

    assert reference == f"{REGISTRY}/agentic-platform/platform:{tag}@{DIGEST}"
    assert commands == []
    assert platform.pushed == []


def test_a_release_run_builds_the_platform_image_under_a_release_tag_despite_a_published_one(
    monkeypatch,
) -> None:
    from scripts.worker_slots import image_build

    source_hash = publisher.platform_source_hash(REPO_ROOT, "arm64")
    published = f"0.3.0.20261101000000-{source_hash}-arm64"
    ecr = _FakeEcr({("agentic-platform/platform", published): OTHER_DIGEST})
    monkeypatch.setattr(publisher, "generate_build_id", lambda: "0.3.0.20261105120000")
    release = _release_publisher(monkeypatch, ecr)

    reference = release.platform(REPO_ROOT)

    tag = f"release-0.3.0.20261105120000-{source_hash}-arm64"
    assert reference == f"{REGISTRY}/agentic-platform/platform:{tag}@{DIGEST}"
    assert release.released == [reference]
    assert image_build(reference) == "0.3.0.20261105120000"


def test_new_sources_mint_a_build_id_and_bake_it_into_the_image(commands, monkeypatch) -> None:
    monkeypatch.setattr(publisher, "generate_build_id", lambda: "0.3.0.20261105120000")
    ecr = _FakeEcr()
    platform = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")

    def _run(command, **_):
        commands.append(command)
        _pushes(ecr, commands)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    reference = platform.platform(REPO_ROOT)

    build = commands[-1]
    assert build[:3] == ["docker", "buildx", "build"]
    arguments = [build[index + 1] for index, part in enumerate(build) if part == "--build-arg"]
    assert arguments == ["AGENT_BUILD_ID=0.3.0.20261105120000"]
    assert platform.pushed == [reference]
    tag = reference.split(":")[1].split("@")[0]
    assert publisher.build_id_of(tag) == "0.3.0.20261105120000"
    assert re.fullmatch(r"0\.3\.0\.20261105120000-[0-9a-f]{12}-arm64", tag)


def test_a_mirror_keeps_the_pinned_digest(commands, monkeypatch) -> None:
    ecr = _FakeEcr()
    mirror = publisher.Mirror(
        "clickhouse", "docker.io/clickhouse/clickhouse-server", "26.9", DIGEST
    )

    def _run(command, **_):
        commands.append(command)
        _pushes(ecr, commands)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    reference = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64").mirror(mirror)

    assert commands[-1][:5] == ["docker", "buildx", "imagetools", "create", "--tag"]
    assert commands[-1][-1] == f"docker.io/clickhouse/clickhouse-server@{DIGEST}"
    assert reference == f"{REGISTRY}/agentic-platform/clickhouse:26.9@{DIGEST}"


def test_a_mirror_whose_digest_differs_from_the_pin_is_refused(commands) -> None:
    other = "sha256:" + "c" * 64
    ecr = _FakeEcr({("agentic-platform/clickhouse", "26.9"): other})
    mirror = publisher.Mirror(
        "clickhouse", "docker.io/clickhouse/clickhouse-server", "26.9", DIGEST
    )

    with pytest.raises(publisher.PublishError, match="compose.yaml pins"):
        publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64").mirror(mirror)


def test_a_versions_env_mirror_whose_digest_differs_names_the_pins_file(commands) -> None:
    controller = publisher.pinned(
        "agent-sandbox-controller",
        f"registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.14@{DIGEST}",
        "docker/al2023/versions.env",
    )
    ecr = _FakeEcr(
        {("agentic-platform/agent-sandbox-controller", controller.tag): "sha256:" + "c" * 64}
    )

    with pytest.raises(publisher.PublishError, match="docker/al2023/versions.env pins"):
        publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64").mirror(controller)


def test_a_publish_writes_every_composition_root_variable(commands, monkeypatch) -> None:
    monkeypatch.setattr(publisher, "generate_build_id", lambda: "0.3.0.20261105120000")
    ecr = _FakeEcr()

    def _run(command, **_):
        if command[0] == "git":
            return subprocess.run(command, capture_output=True, check=True)
        commands.append(command)
        _pushes(ecr, commands)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    platform = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")

    references = publisher.publish(platform)

    values = publisher.tfvars(references)
    assert set(values) == set(publisher.TFVARS_KEYS.values()) | {
        publisher.GATE_ENGINE_IMAGES_KEY,
        publisher.RUNTIME_IMAGES_KEY,
    }
    assert set(cast(dict[str, str], values[publisher.GATE_ENGINE_IMAGES_KEY])) == {
        "security-policy",
        "test-policy",
    }
    assert set(cast(dict[str, str], values[publisher.RUNTIME_IMAGES_KEY])) == {
        "agent-server-jvm",
        "agent-server-go",
        "checks-python",
        "checks-node",
        "checks-jvm",
        "checks-go",
    }
    built = {
        command[command.index("--tag") + 1].split(":")[0]
        for command in commands
        if "--tag" in command
    }
    assert f"{REGISTRY}/agentic-platform/opa" in built


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_the_build_context_holds_no_ignored_file(tmp_path) -> None:
    repository = tmp_path / "repository"
    (repository / "vendor/bin").mkdir(parents=True)
    (repository / ".gitignore").write_text("vendor/bin/*\n!vendor/bin/.gitkeep\n", encoding="utf-8")
    (repository / "vendor/bin/.gitkeep").write_text("", encoding="utf-8")
    (repository / "vendor/bin/acli").write_text("darwin binary", encoding="utf-8")
    (repository / "tracked.py").write_text("print(1)\n", encoding="utf-8")
    (repository / "untracked.py").write_text("print(2)\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(
        ["git", "-C", str(repository), "add", ".gitignore", "tracked.py", "vendor"], check=True
    )

    with publisher.build_context(repository) as context:
        files = sorted(
            path.relative_to(context).as_posix() for path in context.rglob("*") if path.is_file()
        )

    assert files == [".gitignore", "tracked.py", "untracked.py", "vendor/bin/.gitkeep"]


PUSHED = f"{REGISTRY}/agentic-platform/platform:0.3.0.20261105120000-abc-arm64@{DIGEST}"
REUSED = f"{REGISTRY}/agentic-platform/clickhouse:26.9@sha256:{'c' * 64}"


def test_the_references_map_to_the_composition_root_variables() -> None:
    assert publisher.tfvars([PUSHED, REUSED]) == {
        "container_platform_image": PUSHED,
        "container_clickhouse_image": REUSED,
    }


def test_every_published_image_has_a_composition_root_variable() -> None:
    from scripts.publish_temporal_images import ImageSpec

    published = {spec.name for spec in vars(publisher).values() if isinstance(spec, ImageSpec)}

    assert published | set(publisher.MIRRORED_IMAGES) == set(publisher.TFVARS_KEYS)
    variables = (REPO_ROOT / "infra/terraform/examples/private-bedrock/variables.tf").read_text()
    assert all(f'variable "{key}"' in variables for key in publisher.TFVARS_KEYS.values())


def _terraform_list(path: str, name: str) -> set[str]:
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    match = re.search(rf"{name} = (?:toset\()?\[(.*?)\]", text, re.S)
    assert match is not None
    body = match.group(1)
    return set(re.findall(r'"([^"]+)"', body))


def test_every_published_image_has_an_ecr_repository_and_the_catalog_matches_terraform() -> None:
    steps = publisher.image_steps(_stub_publisher(), REPO_ROOT, base_versions.load())

    repositories = _terraform_list("infra/terraform/container-services/images.tf", "images")
    catalog = _terraform_list(
        "infra/terraform/examples/private-bedrock/image-governance.tf",
        "image_catalog_repositories",
    )

    assert set(steps) <= repositories
    assert catalog == publisher.SIGNED_CATALOG


def test_the_gate_engine_images_map_to_their_engine_names() -> None:
    engine = f"{REGISTRY}/agentic-platform/gate-engine-test-policy:0.3.0-abc-arm64@{DIGEST}"

    assert publisher.tfvars([PUSHED, engine]) == {
        "container_platform_image": PUSHED,
        "eks_gate_engine_images": {"test-policy": engine},
    }
    variables = (REPO_ROOT / "infra/terraform/examples/private-bedrock/variables.tf").read_text()
    assert f'variable "{publisher.GATE_ENGINE_IMAGES_KEY}"' in variables


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_each_gate_engine_builds_from_its_own_directory(monkeypatch) -> None:
    commands: list[list[str]] = []
    contexts: list[set[str]] = []

    digest = hashlib.sha256(b'{"manifest": 1}').hexdigest()
    monkeypatch.setattr(
        publisher, "local_registry_digest", lambda registry, reference: f"sha256:{digest}"
    )

    def _build(command, **_):
        if command[:3] == ["docker", "buildx", "build"]:
            commands.append(command)
            contexts.append({p.name for p in Path(command[-1]).iterdir()})
        return subprocess.CompletedProcess(command, 0, b"", b"")

    pushed = publisher.push_engines_locally("localhost:5001", "arm64", REPO_ROOT, _build)

    assert set(pushed) == {"security-policy", "test-policy"}
    assert all(image.endswith(f"@sha256:{digest}") for image in pushed.values())
    for command in commands:
        context = Path(command[-1])
        assert context.name in pushed
        assert command[command.index("--file") + 1] == str(context / "Dockerfile")
        assert "--push" in command
    assert all({"Dockerfile", "bin", "policy.py", "rules.toml"} <= names for names in contexts)
    assert pushed["test-policy"].startswith("localhost:5001/gate-engine-test-policy:")
    assert all(
        command[command.index("--build-arg") + 1].startswith(
            "AL2023_IMAGE=agentic-dev-platform-al2023-base:"
        )
        for command in commands
    )


def test_the_local_engine_references_name_the_registry_as_the_pods_address_it() -> None:
    from scripts.gate_engine_images import pull_references

    pushed = {"security-policy": "localhost:5001/gate-engine-security-policy:1"}

    assert pull_references(pushed, "localhost:5001", "host.docker.internal:5001") == {
        "security-policy": "host.docker.internal:5001/gate-engine-security-policy:1"
    }


def test_the_manifest_marks_only_the_images_this_run_pushed() -> None:
    entries = publisher.manifest([PUSHED, REUSED], [PUSHED])

    assert entries == [
        {
            "name": "platform",
            "repository": f"{REGISTRY}/agentic-platform/platform",
            "digest": DIGEST,
            "reference": PUSHED,
            "pushed": True,
        },
        {
            "name": "clickhouse",
            "repository": f"{REGISTRY}/agentic-platform/clickhouse",
            "digest": f"sha256:{'c' * 64}",
            "reference": REUSED,
            "pushed": False,
        },
    ]


def test_a_local_build_loads_each_image_on_the_hardened_base(commands, monkeypatch) -> None:
    def _run(command, **_):
        if command[0] == "git":
            return subprocess.run(command, capture_output=True, check=True)
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)

    publisher.build_locally([(publisher.OPA, "agentic-dev-platform-opa:1", {})], "arm64", REPO_ROOT)

    build = commands[-1]
    assert build[:3] == ["docker", "buildx", "build"]
    assert "--load" in build and "--push" not in build
    assert build[build.index("--tag") + 1] == "agentic-dev-platform-opa:1"
    base = build[build.index("--build-arg") + 1]
    assert base.startswith("AL2023_IMAGE=agentic-dev-platform-al2023-base:")


def test_the_images_file_is_ignored_by_git() -> None:
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", str(publisher.IMAGES_FILE)], cwd=REPO_ROOT, check=False
    )

    assert ignored.returncode == 0


def test_each_catalog_image_is_a_target_of_the_sandbox_or_checks_dockerfile() -> None:
    dockerfile = (REPO_ROOT / publisher.AGENT_SERVER_DOCKERFILE).read_text(encoding="utf-8")

    for spec in (publisher.AGENT_SERVER, *publisher.RUNTIME_IMAGES.values()):
        assert spec.dockerfile in (publisher.AGENT_SERVER_DOCKERFILE, publisher.CHECKS_DOCKERFILE)
        text = (REPO_ROOT / spec.dockerfile).read_text(encoding="utf-8")
        assert f" AS {spec.target}\n" in text, spec.target
    assert "FROM agent-server-python-node AS agent-server-jvm\n" in dockerfile
    assert "FROM agent-server-python-node AS agent-server-go\n" in dockerfile


def test_a_spec_with_a_target_builds_only_that_target() -> None:
    command = publisher.build_command(
        publisher.AGENT_SERVER, REPO_ROOT, "registry/openhands-agent-server:t", "arm64"
    )

    assert command[command.index("--target") + 1] == "agent-server-python-node"


class _Credentials:
    access_key, secret_key, token = "AKIA", "secret", "session"

    def get_frozen_credentials(self):
        return self


class _Session:
    region_name = "us-east-1"

    def get_credentials(self):
        return _Credentials()


PRODUCTION_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/production"
DEVELOPMENT_PROFILE = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/development"


def _notation_inspection(*profiles: str) -> str:
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "Signatures": [
                {
                    "signedAttributes": {
                        "com.amazonaws.signer.signingProfileVersion": f"{profile}/AbCdEf1234",
                    }
                }
                for profile in profiles
            ],
        }
    )


def _signing_docker(monkeypatch, signatures: dict[str, tuple[str, ...]], **options) -> FakeDocker:
    def run(command, **_):
        stdout = ""
        if "inspect" in command:
            stdout = _notation_inspection(*signatures.get(command[-1], ()))
        return Completed(0, stdout, "")

    return FakeDocker(on_run=run, **options).install(monkeypatch, image_signing)


def _notation_signs(calls: list[list[str]]) -> list[list[str]]:
    return [
        command[command.index("--entrypoint") + 3 :]
        for command in calls
        if "--entrypoint" in command and command[command.index("--entrypoint") + 3] == "sign"
    ]


def test_the_catalog_images_are_signed_once_inside_the_builder_image(monkeypatch) -> None:
    from services.orchestration.gates import registry_auth

    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    registry = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    signed_before = f"{registry}/agentic-platform/semgrep:1@sha256:{'a' * 64}"
    unsigned = f"{registry}/agentic-platform/gate-engine-test-policy:1@sha256:{'b' * 64}"
    platform = f"{registry}/agentic-platform/platform:1@sha256:{'c' * 64}"
    builder = f"{registry}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    service = f"{registry}/agentic-platform/clickhouse:1@sha256:{'e' * 64}"
    docker = _signing_docker(monkeypatch, {signed_before: (PRODUCTION_PROFILE,)})
    calls = docker.commands

    signer = publisher.Signer(_Session(), None, registry, PRODUCTION_PROFILE, "arm64")
    outside = f"{registry}/agentic-platform-docker-hub/library/python:3@sha256:{'f' * 64}"
    signed = signer.sign([signed_before, unsigned, platform, service, outside], builder)

    assert signed == [unsigned, platform, service]
    sign = next(command for command in calls if "sign" in command)
    assert sign[sign.index("--entrypoint") + 1 :] == [
        "notation",
        builder,
        "sign",
        "--force-referrers-tag=false",
        "--plugin",
        "com.amazonaws.signer.notation.plugin",
        "--id",
        PRODUCTION_PROFILE,
        unsigned,
    ]
    assert not any(outside in command for command in calls)
    assert all(run["env"]["AWS_SECRET_ACCESS_KEY"] == "secret" for run in docker.runs)
    assert not any("secret" in part for command in calls for part in command)
    assert not any(command[:2] == ["docker", "pull"] for command in calls)


def test_an_absent_builder_is_pulled_with_the_credentials_of_its_registry(monkeypatch) -> None:
    from services.orchestration.gates import registry_auth

    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    registry = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    artifact = f"{registry}/agentic-platform/semgrep@sha256:{'e' * 64}"
    builder = f"{registry}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    docker = _signing_docker(monkeypatch, {}, present=False)

    signer = publisher.Signer(_Session(), _FakeEcr(), registry, PRODUCTION_PROFILE, "arm64")

    assert signer.signed(artifact, builder) is False
    assert docker.commands[:2] == [
        ["docker", "image", "inspect", builder],
        ["docker", "pull", "--platform", "linux/arm64", builder],
    ]
    [auth] = docker.auths
    assert (auth.username, auth.password, auth.server) == ("AWS", "secret", registry)


def test_a_builder_the_daemon_cannot_run_fails_the_signing_with_the_daemon_message(
    monkeypatch,
) -> None:
    from services.orchestration.gates import registry_auth

    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    registry = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    artifact = f"{registry}/agentic-platform/semgrep@sha256:{'e' * 64}"
    builder = f"{registry}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    _signing_docker(monkeypatch, {}, present=False, pull_fails=[builder])

    signer = publisher.Signer(_Session(), _FakeEcr(), registry, PRODUCTION_PROFILE, "arm64")

    with pytest.raises(publisher.PublishError, match=f"pull access denied for {builder}"):
        signer.signed(artifact, builder)


def test_an_artifact_signed_only_by_another_profile_is_signed_by_the_signing_profile(
    monkeypatch,
) -> None:
    from services.orchestration.gates import registry_auth

    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    registry = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    artifact = f"{registry}/agentic-platform/semgrep@sha256:{'e' * 64}"
    builder = f"{registry}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    docker = _signing_docker(monkeypatch, {artifact: (DEVELOPMENT_PROFILE,)})

    signer = publisher.Signer(_Session(), None, registry, PRODUCTION_PROFILE, "arm64")

    assert signer.signed(artifact, builder) is False
    assert signer.sign([artifact], builder) == [artifact]
    assert _notation_signs(docker.commands) == [
        [
            "sign",
            "--force-referrers-tag=false",
            "--plugin",
            "com.amazonaws.signer.notation.plugin",
            "--id",
            PRODUCTION_PROFILE,
            artifact,
        ]
    ]


def test_a_profile_whose_name_extends_the_signing_profile_does_not_count_as_signed(
    monkeypatch,
) -> None:
    from services.orchestration.gates import registry_auth

    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    registry = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    artifact = f"{registry}/agentic-platform/semgrep@sha256:{'e' * 64}"
    builder = f"{registry}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    _signing_docker(monkeypatch, {artifact: (f"{PRODUCTION_PROFILE}-old",)})

    signer = publisher.Signer(_Session(), None, registry, PRODUCTION_PROFILE, "arm64")

    assert signer.signed(artifact, builder) is False


def test_publishing_without_a_signing_profile_stops_before_any_aws_call(
    monkeypatch, capsys
) -> None:
    monkeypatch.setattr(publisher, "signing_profile", lambda explicit: "")
    monkeypatch.setattr(
        "scripts.config.get_settings",
        lambda: (_ for _ in ()).throw(AssertionError("no AWS call without a signing profile")),
    )

    assert publisher.main([]) == 1
    assert "no signing profile, so nothing is published" in capsys.readouterr().out


def test_unsigned_publishing_proceeds_without_a_signing_profile(monkeypatch) -> None:
    monkeypatch.setattr(publisher, "signing_profile", lambda explicit: "")

    class _Reached(Exception):
        pass

    def reached(settings):
        raise _Reached

    monkeypatch.setattr("scripts.aws_clients.configure_aws_fips", reached)

    with pytest.raises(_Reached):
        publisher.main(["--unsigned"])


def _release_modes(mode: str) -> dict[str, str]:
    """Return the mode pins that set `mode` for each component whose Dockerfile can build it."""
    return {
        publisher.mode_pin(name): mode
        for name, (spec, _) in publisher.IMAGE_COMPONENTS.items()
        if mode == publisher.BUILD
        or publisher.release_stage((REPO_ROOT / spec.dockerfile).read_text(), name)
    }


@pytest.mark.parametrize("mode", [publisher.BUILD, publisher.RELEASE])
def test_an_image_component_in_either_mode_is_built_on_the_hardened_base(mode) -> None:
    calls = []
    recorder = SimpleNamespace(
        platform=lambda context: "platform",
        built=lambda spec, context, version: calls.append(("built", spec.name)),
        mirror=lambda mirror: calls.append(("mirror", mirror.name)),
    )

    steps = publisher.image_steps(
        cast(publisher.Publisher, recorder),
        REPO_ROOT,
        {**base_versions.load(), **_release_modes(mode)},
    )
    for name in publisher.IMAGE_COMPONENTS:
        steps[name]()

    assert calls == [("built", name) for name in publisher.IMAGE_COMPONENTS]


def test_a_mode_pin_no_stage_of_its_dockerfile_builds_is_refused() -> None:
    pins = {**base_versions.load(), "TRIVY_IMAGE_MODE": "latest", "SEMGREP_IMAGE_MODE": "release"}

    assert publisher.image_mode_problems(pins, REPO_ROOT) == [
        "TRIVY_IMAGE_MODE is latest, not build or release.",
        "SEMGREP_IMAGE_MODE is release, and docker/semgrep.Dockerfile has no semgrep-release "
        "stage to install the upstream artifacts on the hardened base.",
    ]
    with pytest.raises(publisher.PublishError, match="SEMGREP_IMAGE_MODE is release"):
        publisher.image_steps(_stub_publisher(), REPO_ROOT, pins)


def test_each_release_stage_selects_by_its_mode_pin_and_copies_from_the_pinned_upstream() -> None:
    staged = []
    for name, (spec, upstream) in publisher.IMAGE_COMPONENTS.items():
        dockerfile = (REPO_ROOT / spec.dockerfile).read_text(encoding="utf-8")
        if not publisher.release_stage(dockerfile, name):
            continue
        key = publisher.mode_pin(name)
        assert re.search(rf"^ARG {key}=(build|release)$", dockerfile, re.M), name
        assert re.search(rf"^ARG {upstream}=\S+@sha256:[0-9a-f]{{64}}$", dockerfile, re.M), name
        assert f"FROM ${{{upstream}}} AS {name}-upstream" in dockerfile, name
        target = f" AS {spec.target}" if spec.target else ""
        assert f"FROM {name}-${{{key}}}{target}\n" in dockerfile, name
        assert publisher.upstream_artifacts(dockerfile, name), name
        staged.append(name)

    assert staged


def test_the_upstream_artifacts_are_the_sources_each_copy_from_the_upstream_stage_names() -> None:
    dockerfile = (
        "FROM ${X_UPSTREAM_IMAGE} AS web-upstream\n"
        "FROM base AS web-release\n"
        "COPY --from=web-upstream --chown=1001:1001 /app /srv/app\n"
        "COPY --from=web-upstream /usr/bin/a /usr/bin/b /usr/bin/\n"
        "COPY --from=web-build /out /out\n"
        "COPY --from=web-upstream-extra /skipped /skipped\n"
    )

    assert publisher.upstream_artifacts(dockerfile, "web") == ("/app", "/usr/bin/a", "/usr/bin/b")
    assert publisher.release_stage(dockerfile, "web")
    assert not publisher.release_stage(dockerfile, "api")


def test_the_content_hash_follows_the_image_mode_and_the_upstream_digest(tmp_path) -> None:
    from scripts.publish_temporal_images import GO_COMPONENTS_FILES, HARDENED_BASE_FILES

    for name in (publisher.TRIVY.dockerfile, *HARDENED_BASE_FILES, *GO_COMPONENTS_FILES):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / name, tmp_path / name)
    dockerfile = tmp_path / publisher.TRIVY.dockerfile
    text = dockerfile.read_text(encoding="utf-8")
    upstream = base_versions.load()["TRIVY_UPSTREAM_IMAGE"]
    hashes = []
    for mode, digest in (("build", DIGEST), ("release", DIGEST), ("release", OTHER_DIGEST)):
        dockerfile.write_text(
            re.sub(
                r"^ARG TRIVY_IMAGE_MODE=\w+$", f"ARG TRIVY_IMAGE_MODE={mode}", text, flags=re.M
            ).replace(upstream, f"{upstream.partition('@')[0]}@{digest}"),
            encoding="utf-8",
        )
        hashes.append(publisher.content_hash(publisher.TRIVY, tmp_path))

    assert len(set(hashes)) == 3


def test_every_image_component_pins_its_mode_and_upstream_image() -> None:
    pins = base_versions.load()

    for name, (spec, upstream) in publisher.IMAGE_COMPONENTS.items():
        assert pins[publisher.mode_pin(name)] in (publisher.BUILD, publisher.RELEASE), name
        assert "@sha256:" in pins[upstream], name
        assert spec.name == name
    assert publisher.image_mode_problems(pins, REPO_ROOT) == []


def test_the_platform_image_installs_every_executable_the_worker_runs() -> None:
    dockerfile = (REPO_ROOT / publisher.PLATFORM.dockerfile).read_text(encoding="utf-8")
    runtime = dockerfile[dockerfile.rindex("FROM ${AL2023_IMAGE:?") :]
    install = re.search(r"install ([^\\]+)\\", runtime)
    assert install is not None
    installed = set(install.group(1).split())
    sources = [
        path.read_text(encoding="utf-8")
        for root in ("services", "adapters", "openhands")
        for path in (REPO_ROOT / root).rglob("*.py")
    ]
    called = {name for text in sources for name in re.findall(r'\[\s*"([a-z][\w-]*)",', text)}
    packages = {
        "git": "git",
        "tar": "tar",
        "ssh": "openssh-clients",
        "ssh-keygen": "openssh-clients",
    }

    assert "git" in called
    assert {packages[name] for name in called & packages.keys()} <= installed


def _stub_publisher() -> publisher.Publisher:
    return cast(
        publisher.Publisher,
        SimpleNamespace(
            platform=lambda context: "platform",
            built=lambda spec, context, version: spec.name,
            mirror=lambda mirror: mirror.name,
        ),
    )


@pytest.mark.parametrize("mode", [publisher.BUILD, publisher.RELEASE])
def test_the_publish_groups_hold_every_image_once(mode) -> None:
    pins = {**base_versions.load(), **_release_modes(mode)}
    names = [name for group in publisher.PUBLISH_GROUPS.values() for name in group]

    steps = publisher.image_steps(_stub_publisher(), REPO_ROOT, pins)

    assert sorted(names) == sorted(steps)
    assert len(names) == len(set(names))


def test_a_publish_of_named_images_runs_only_their_steps(monkeypatch) -> None:
    monkeypatch.setattr(publisher, "build_context", lambda root: contextlib.nullcontext(REPO_ROOT))

    published = publisher.publish(_stub_publisher(), only=("checks-go", "platform"))

    assert published == ["platform", "checks-go"]
    with pytest.raises(publisher.PublishError, match="no image is named nope"):
        publisher.publish(_stub_publisher(), only=("nope",))


def _partial(directory: Path, name: str, references: list[str], refused=()) -> None:
    (directory / f"{name}.json").write_text(
        json.dumps(
            {
                "references": references,
                "pushed": references[:1],
                "released": references[:1],
                "refused": list(refused),
            }
        )
    )


def _references(names) -> list[str]:
    return [f"{REGISTRY}/agentic-platform/{name}:t@{DIGEST}" for name in names]


def test_merging_the_partials_returns_every_reference_and_push(tmp_path) -> None:
    for group, names in publisher.PUBLISH_GROUPS.items():
        _partial(tmp_path, group, _references(names))

    references, pushed, released = publisher.merge_partials(tmp_path)

    assert len(references) == sum(len(names) for names in publisher.PUBLISH_GROUPS.values())
    assert len(pushed) == len(publisher.PUBLISH_GROUPS)
    assert released == pushed


def test_a_missing_group_or_a_refusal_stops_the_merge(tmp_path) -> None:
    groups = dict(publisher.PUBLISH_GROUPS)
    skipped = groups.pop("checks")
    for group, names in groups.items():
        _partial(tmp_path, group, _references(names))

    with pytest.raises(
        publisher.PublishError, match=f"no group published {', '.join(sorted(skipped))}"
    ):
        publisher.merge_partials(tmp_path)

    _partial(tmp_path, "checks", _references(skipped), refused=["checks-go carries 1 finding"])
    with pytest.raises(publisher.PublishError, match="checks.json refused checks-go"):
        publisher.merge_partials(tmp_path)


OTHER_DIGEST = "sha256:" + "f" * 64


class _RecordingPublisher(publisher.Publisher):
    commands: list[list[str]]


def _release_publisher(monkeypatch, ecr: _FakeEcr, recorded=()) -> _RecordingPublisher:
    commands: list[list[str]] = []

    def _run(command, **_):
        if command[0] == "git":
            return subprocess.run(command, capture_output=True, check=True)
        commands.append(command)
        _pushes(ecr, commands)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    release = _RecordingPublisher(
        ecr, REGISTRY, "agentic-platform", "arm64", release=True, recorded=recorded
    )
    release.commands = commands
    return release


def _builds(commands: list[list[str]]) -> list[str]:
    return [command[command.index("--tag") + 1] for command in commands if "--tag" in command]


def _tag(spec, prefix: str = "") -> str:
    return f"{prefix}0.3.0-{publisher.content_hash(spec, REPO_ROOT)}-arm64"


def test_a_release_run_builds_each_published_image_under_a_release_tag_despite_its_content_tag(
    monkeypatch,
) -> None:
    ecr = _FakeEcr(
        {
            ("agentic-platform/semgrep", _tag(publisher.SEMGREP)): OTHER_DIGEST,
            ("agentic-platform/tls-sidecar", _tag(publisher.TLS_SIDECAR)): OTHER_DIGEST,
        }
    )
    release = _release_publisher(monkeypatch, ecr)

    semgrep = release.built(publisher.SEMGREP, REPO_ROOT, "0.3.0")
    sidecar = release.built(publisher.TLS_SIDECAR, REPO_ROOT, "0.3.0")

    release_tag = f"release-0.3.0-{publisher.content_hash(publisher.SEMGREP, REPO_ROOT)}-arm64"
    sidecar_tag = f"release-0.3.0-{publisher.content_hash(publisher.TLS_SIDECAR, REPO_ROOT)}-arm64"
    assert _builds(release.commands) == [
        f"{REGISTRY}/agentic-platform/semgrep:{release_tag}",
        f"{REGISTRY}/agentic-platform/tls-sidecar:{sidecar_tag}",
    ]
    assert semgrep == f"{REGISTRY}/agentic-platform/semgrep:{release_tag}@{DIGEST}"
    assert release.released == [semgrep, sidecar]


def test_a_run_outside_a_release_keeps_the_content_tag_and_reuses_it(commands) -> None:
    ecr = _FakeEcr({("agentic-platform/semgrep", _tag(publisher.SEMGREP)): OTHER_DIGEST})
    normal = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")

    reference = normal.built(publisher.SEMGREP, REPO_ROOT, "0.3.0")

    assert (
        reference == f"{REGISTRY}/agentic-platform/semgrep:{_tag(publisher.SEMGREP)}@{OTHER_DIGEST}"
    )
    assert commands == []
    assert normal.released == []


def test_a_release_run_fails_on_a_release_tag_it_did_not_push(monkeypatch) -> None:
    ecr = _FakeEcr(
        {("agentic-platform/semgrep", _tag(publisher.SEMGREP, "release-")): OTHER_DIGEST}
    )
    release = _release_publisher(monkeypatch, ecr)

    with pytest.raises(publisher.PublishError, match="this run did not push"):
        release.built(publisher.SEMGREP, REPO_ROOT, "0.3.0")

    assert release.commands == []
    assert release.released == []


def test_a_rerun_accepts_the_release_tags_its_record_holds_and_refuses_any_other(
    monkeypatch,
) -> None:
    semgrep = f"{REGISTRY}/agentic-platform/semgrep:{_tag(publisher.SEMGREP, 'release-')}"
    trivy = f"{REGISTRY}/agentic-platform/trivy:{_tag(publisher.TRIVY, 'release-')}"
    ecr = _FakeEcr(
        {
            ("agentic-platform/semgrep", _tag(publisher.SEMGREP, "release-")): DIGEST,
            ("agentic-platform/trivy", _tag(publisher.TRIVY, "release-")): OTHER_DIGEST,
        }
    )
    release = _release_publisher(
        monkeypatch, ecr, recorded={f"{semgrep}@{DIGEST}", f"{trivy}@{DIGEST}"}
    )

    accepted = release.built(publisher.SEMGREP, REPO_ROOT, "0.3.0")
    with pytest.raises(publisher.PublishError, match="this run did not push"):
        release.built(publisher.TRIVY, REPO_ROOT, "0.3.0")

    assert accepted == f"{semgrep}@{DIGEST}"
    assert release.commands == []
    assert release.released == [accepted]


def test_a_rerun_reads_only_the_records_of_earlier_attempts_of_its_own_run(tmp_path) -> None:
    def record(name: str, run_id: str, attempt: int, pushed: list[str]) -> None:
        (tmp_path / f"{name}.json").write_text(
            json.dumps({"run_id": run_id, "attempt": attempt, "pushed": pushed})
        )

    record("first", "4242", 1, ["a"])
    record("second", "4242", 2, ["b"])
    record("this", "4242", 3, ["c"])
    record("other-run", "1717", 1, ["d"])

    assert publisher.earlier_releases(tmp_path, "4242", 3) == {"a", "b"}


def test_the_signing_input_holds_only_the_digests_the_run_pushed(monkeypatch, tmp_path) -> None:
    upstream = f"registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.14@{OTHER_DIGEST}"
    pins = {
        **publisher.base_versions.load(REPO_ROOT / "docker" / "al2023" / "versions.env"),
        "AGENT_SANDBOX_CONTROLLER_IMAGE": upstream,
    }
    monkeypatch.setattr(publisher.base_versions, "load", lambda path: pins)
    ecr = _FakeEcr(
        {
            ("agentic-platform/trivy", _tag(publisher.TRIVY)): OTHER_DIGEST,
            ("agentic-platform/agent-sandbox-controller", "v1.0.14"): OTHER_DIGEST,
        }
    )
    monkeypatch.setattr(publisher, "release_version", lambda: "0.3.0")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    release = _release_publisher(monkeypatch, ecr)

    references = publisher.publish(release, only=("trivy", "agent-sandbox-controller"))
    pushed = f"{REGISTRY}/agentic-platform/trivy:{_tag(publisher.TRIVY, 'release-')}@{DIGEST}"
    controller = f"{REGISTRY}/agentic-platform/agent-sandbox-controller:v1.0.14@{OTHER_DIGEST}"

    assert sorted(references) == sorted([pushed, controller])
    assert release.released == [pushed]


def test_the_finalize_stage_records_only_the_release_references_the_groups_pushed(
    monkeypatch, tmp_path
) -> None:
    import boto3

    class _Sts:
        def get_caller_identity(self):
            return {"Account": "111111111111"}

    class _Boto3Session:
        def __init__(self, region_name):
            self.region_name = region_name

        def client(self, service):
            return _Sts()

    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(publisher, "signing_profile", lambda explicit: "")
    monkeypatch.setattr("scripts.aws_clients.configure_aws_fips", lambda settings: None)
    monkeypatch.setattr(
        "scripts.config.get_settings", lambda: SimpleNamespace(aws_region="us-east-1")
    )
    monkeypatch.setattr(boto3, "Session", _Boto3Session)
    released = f"{REGISTRY}/agentic-platform/trivy:release-0.3.0-abc-arm64@{DIGEST}"
    partials = tmp_path / "partials"
    for group, names in publisher.PUBLISH_GROUPS.items():
        references = [
            f"{REGISTRY}/agentic-platform/{name}:0.3.0-abc-arm64@{DIGEST}" for name in names
        ]
        (partials / group).mkdir(parents=True)
        (partials / group / "partial.json").write_text(
            json.dumps(
                {
                    "references": references,
                    "pushed": references,
                    "released": [released] if "trivy" in names else [],
                    "refused": [],
                }
            )
        )
    record = tmp_path / "release-digests.json"

    code = publisher.main(
        [
            "--stage",
            "finalize",
            "--unsigned",
            "--partials",
            str(partials),
            "--release-record",
            str(record),
            "--images-file",
            str(tmp_path / "images.auto.tfvars.json"),
        ]
    )

    assert code == 0
    assert json.loads(record.read_text()) == {"run_id": "4242", "attempt": 1, "pushed": [released]}


def test_a_failed_release_attempt_records_its_pushes_for_the_rerun(monkeypatch, tmp_path) -> None:
    import boto3

    class _Sts:
        def get_caller_identity(self):
            return {"Account": "111111111111"}

    class _Boto3Session:
        def __init__(self, region_name):
            self.region_name = region_name

        def client(self, service):
            return _Sts()

    pushed = f"{REGISTRY}/agentic-platform/trivy:release-0.3.0-abc-arm64@{DIGEST}"
    seen: list[frozenset[str]] = []

    def fails_after_one_push(release, only=None, jobs="1"):
        seen.append(release.recorded)
        release.released.append(pushed)
        raise publisher.PublishError("the scan refused semgrep")

    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setattr(publisher, "signing_profile", lambda explicit: "")
    monkeypatch.setattr(publisher, "publish", fails_after_one_push)
    monkeypatch.setattr(publisher.build_capacity, "bound_build_cache", lambda log: None)
    monkeypatch.setattr("scripts.aws_clients.configure_aws_fips", lambda settings: None)
    monkeypatch.setattr(
        "scripts.config.get_settings", lambda: SimpleNamespace(aws_region="us-east-1")
    )
    monkeypatch.setattr(
        "services.integration.image_exceptions.platform_exceptions", lambda settings, path: ()
    )
    monkeypatch.setattr("scripts.image_scan.ImageScanner", lambda *args, **kwargs: None)
    monkeypatch.setattr("scripts.al2023_base.Base", lambda *args, **kwargs: None)
    monkeypatch.setattr(boto3, "Session", _Boto3Session)
    records = tmp_path / "records"
    arguments = ["--unsigned", "--release", "--earlier-records", str(records)]

    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    first = publisher.main([*arguments, "--release-record", str(records / "1" / "record.json")])
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    second = publisher.main([*arguments, "--release-record", str(records / "2" / "record.json")])

    assert (first, second) == (1, 1)
    assert json.loads((records / "1" / "record.json").read_text())["pushed"] == [pushed]
    assert seen == [frozenset(), frozenset({pushed})]


def test_the_finalize_stage_signs_the_shared_base_and_scanner_with_the_published_images(
    monkeypatch, tmp_path
) -> None:
    from scripts import al2023_base

    base = f"{REGISTRY}/agentic-platform/al2023-base:0.3.0-abc-arm64@{DIGEST}"
    builder = f"{REGISTRY}/agentic-platform/buildah:0.3.0-abc-arm64@{DIGEST}"
    signed: list[list[str]] = []

    class _Signer:
        def __init__(self, *args) -> None:
            pass

        def sign(self, references, builder_image):
            assert builder_image == builder
            signed.append(list(references))
            return references

    monkeypatch.setattr(publisher, "Signer", _Signer)
    monkeypatch.setattr(publisher, "_docker_login", lambda ecr, registry: None)
    monkeypatch.setattr(
        al2023_base.Base, "shared_references", lambda self, context, ecr, registry, prefix: [base]
    )
    args = SimpleNamespace(
        arch="arm64",
        name_prefix="agentic-platform",
        images_file=tmp_path / "images.auto.tfvars.json",
        manifest=None,
    )

    code = publisher._finish(args, None, None, REGISTRY, PRODUCTION_PROFILE, [builder], [builder])

    assert code == 0
    assert signed == [[builder, base]]
    assert base not in (tmp_path / "images.auto.tfvars.json").read_text()


def test_a_parallel_publish_gates_only_the_images_it_builds_and_stops_after_a_failure(
    commands, monkeypatch, tmp_path
) -> None:
    from contextlib import contextmanager

    from scripts import build_capacity

    @contextmanager
    def probe(image):
        yield lambda: build_capacity.Capacity(16000, 12000, 200000, 100000, 4)

    acquired: list[str] = []

    class _Gate(build_capacity.Gate):
        def acquire(self, name, dockerfile="", mode=""):
            acquired.append(name)
            super().acquire(name, dockerfile, mode)

    monkeypatch.setattr(build_capacity, "probe", probe)
    monkeypatch.setattr(build_capacity, "PROFILE", tmp_path / "profile.json")
    monkeypatch.setattr(build_capacity, "Gate", _Gate)
    monkeypatch.setattr(build_capacity, "SAMPLE_SECONDS", 0.01)
    ecr = _FakeEcr({("agentic-platform/clickhouse", _tag(publisher.CLICKHOUSE)): DIGEST})
    publisher_ = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")
    publisher_._logged_in = True

    def build_semgrep():
        reference = publisher_.built(publisher.SEMGREP, REPO_ROOT, "0.3.0")
        _pushes(ecr, commands)
        return reference

    def failing():
        raise publisher.PublishError("trivy refused")

    steps = [
        ("clickhouse", partial(publisher_.built, publisher.CLICKHOUSE, REPO_ROOT, "0.3.0")),
        ("semgrep", build_semgrep),
        ("trivy", failing),
    ]
    with pytest.raises(publisher.PublishError, match="trivy refused"):
        publisher._publish_parallel(publisher_, tmp_path, {"AL2023_IMAGE": "al2023"}, steps, "2")

    assert acquired == ["semgrep"]
    assert publisher_.gate is None


def test_one_job_publishes_in_order_without_probing_the_host(monkeypatch) -> None:
    from scripts import build_capacity

    monkeypatch.setattr(build_capacity, "probe", lambda image: pytest.fail("probed the host"))
    ecr = _FakeEcr(
        {
            ("agentic-platform/semgrep", _tag(publisher.SEMGREP)): DIGEST,
            ("agentic-platform/trivy", _tag(publisher.TRIVY)): OTHER_DIGEST,
        }
    )
    normal = publisher.Publisher(ecr, REGISTRY, "agentic-platform", "arm64")
    monkeypatch.setattr(publisher, "release_version", lambda: "0.3.0")

    references = publisher.publish(normal, only=("semgrep", "trivy"), jobs="1")

    assert [publisher.image_name(reference) for reference in references] == ["trivy", "semgrep"]


def test_a_langfuse_build_whose_recorded_peak_exceeds_the_free_memory_is_refused(
    commands, tmp_path
) -> None:
    from scripts import build_capacity

    dockerfile = (REPO_ROOT / publisher.LANGFUSE_WEB.dockerfile).read_text(encoding="utf-8")
    peak = {
        "memory_mib": 13000,
        "disk_mib": 0,
        "dockerfile": build_capacity.dockerfile_digest(dockerfile),
    }
    build_capacity.PROFILE.write_text(json.dumps({"langfuse-web": peak}))
    refused = publisher.Publisher(_FakeEcr(), REGISTRY, "agentic-platform", "arm64")
    refused._logged_in = True

    with pytest.raises(build_capacity.CapacityError, match="Required:     13000 MiB"):
        refused.built(publisher.LANGFUSE_WEB, REPO_ROOT, "0.3.0")
    assert _builds(commands) == []


@pytest.fixture
def langfuse_web_build_mode(monkeypatch) -> list[tuple[str, str]]:
    """Pin langfuse-web to build mode and answer the comparison of its findings."""
    from scripts import build_mode_findings

    load = base_versions.load
    monkeypatch.setattr(
        base_versions,
        "load",
        lambda *path: {**load(*path), "LANGFUSE_WEB_IMAGE_MODE": publisher.BUILD},
    )
    compared: list[tuple[str, str]] = []

    def section(name, arch):
        compared.append((name, arch))
        return ["Release findings the build fixes (stub):"]

    monkeypatch.setattr(build_mode_findings, "section", section)
    return compared


def test_a_build_mode_langfuse_web_without_a_recorded_peak_is_refused_before_it_builds(
    commands, langfuse_web_build_mode
) -> None:
    from scripts import build_capacity

    refused = publisher.Publisher(_FakeEcr(), REGISTRY, "agentic-platform", "arm64")
    refused._logged_in = True

    with pytest.raises(build_capacity.CapacityError, match="Required:     13312 MiB") as error:
        refused.built(publisher.LANGFUSE_WEB, REPO_ROOT, "0.3.0")

    assert "Release findings the build fixes (stub):" in str(error.value)
    assert langfuse_web_build_mode == [("langfuse-web", "arm64")]
    assert _builds(commands) == []


def test_a_gated_build_mode_langfuse_web_is_refused_before_it_builds(
    commands, monkeypatch, tmp_path, langfuse_web_build_mode
) -> None:
    from contextlib import contextmanager

    from scripts import build_capacity

    @contextmanager
    def probe(image):
        yield lambda: build_capacity.Capacity(16000, 12000, 200000, 100000, 4)

    monkeypatch.setattr(build_capacity, "probe", probe)
    refused = publisher.Publisher(_FakeEcr(), REGISTRY, "agentic-platform", "arm64")
    refused._logged_in = True
    steps = [
        ("langfuse-web", partial(refused.built, publisher.LANGFUSE_WEB, REPO_ROOT, "0.3.0")),
        ("clickhouse", partial(refused.built, publisher.CLICKHOUSE, REPO_ROOT, "0.3.0")),
    ]

    with pytest.raises(build_capacity.CapacityError, match="Only the free memory is short"):
        publisher._publish_parallel(refused, tmp_path, {"AL2023_IMAGE": "al2023"}, steps, "1")

    assert langfuse_web_build_mode == [("langfuse-web", "arm64")]
    assert _builds(commands) == []


def test_a_release_mode_langfuse_web_builds_without_reading_the_host(commands, monkeypatch) -> None:
    from scripts import build_capacity

    monkeypatch.setattr(build_capacity, "current", lambda image: pytest.fail("read the host"))
    released = publisher.Publisher(_FakeEcr(), REGISTRY, "agentic-platform", "arm64")
    released._logged_in = True

    released.built(publisher.LANGFUSE_WEB, REPO_ROOT, "0.3.0")

    image = f"{REGISTRY}/agentic-platform/langfuse-web:{_tag(publisher.LANGFUSE_WEB)}"
    assert _builds(commands) == [image]


def test_a_local_build_refuses_a_build_mode_langfuse_web_before_any_image_builds(
    commands, monkeypatch, langfuse_web_build_mode
) -> None:
    from scripts import build_capacity

    def _run(command, **_):
        if command[0] == "git":
            return subprocess.run(command, capture_output=True, check=True)
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(publisher.process, "run", _run)
    images = [
        (publisher.OPA, "agentic-dev-platform-opa:1", {}),
        (publisher.LANGFUSE_WEB, "agentic-dev-platform-langfuse-web:1", {}),
    ]

    with pytest.raises(build_capacity.CapacityError, match="BUILD REFUSED"):
        publisher.build_locally(images, "arm64", REPO_ROOT)

    assert _builds(commands) == []


def test_a_component_with_a_memory_requirement_needs_a_build_inputs_stage(tmp_path) -> None:
    dockerfile = (REPO_ROOT / publisher.LANGFUSE_WEB.dockerfile).read_text(encoding="utf-8")
    assert publisher.build_inputs_stage(dockerfile, "langfuse-web")
    without = dockerfile.replace("AS langfuse-web-build-inputs", "AS langfuse-web-inputs")
    (tmp_path / "docker").mkdir()
    (tmp_path / publisher.LANGFUSE_WEB.dockerfile).write_text(without, encoding="utf-8")
    builds = {publisher.mode_pin(name): publisher.BUILD for name in publisher.IMAGE_COMPONENTS}

    assert publisher.image_mode_problems(builds, tmp_path) == [
        "langfuse-web declares a build-mode memory requirement, and docker/langfuse.Dockerfile "
        "has no langfuse-web-build-inputs stage to compare its release findings with."
    ]


class _Answer:
    headers = {"Docker-Content-Digest": "sha256:abc"}

    def raise_for_status(self) -> None:
        return None


def test_a_local_registry_digest_is_read_over_tls_from_the_manifest_head(monkeypatch):
    import ssl

    import certifi
    from scripts import local_tls

    ca_reads: list[Path] = []

    def ca_file(directory=None) -> Path:
        ca_reads.append(Path(certifi.where()))
        return ca_reads[-1]

    monkeypatch.setattr(local_tls, "ca_file", ca_file)
    requests: list[tuple[str, dict]] = []

    def head(url: str, **kwargs):
        requests.append((url, kwargs))
        return _Answer()

    digest = publisher.local_registry_digest("localhost:5001", "tenants/adp/java:1-arm64", get=head)

    assert digest == "sha256:abc"
    url, kwargs = requests[0]
    assert url == "https://localhost:5001/v2/tenants/adp/java/manifests/1-arm64"
    assert "application/vnd.oci.image.index.v1+json" in kwargs["headers"]["Accept"]
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["verify"].verify_mode == ssl.CERT_REQUIRED
    assert kwargs["verify"].check_hostname
    assert ca_reads


def test_a_localhost_image_reads_its_digest_from_the_local_registry(monkeypatch):
    monkeypatch.setattr(
        publisher, "local_registry_digest", lambda registry, reference: f"{registry}|{reference}"
    )

    def refuse(*args, **kwargs):
        raise AssertionError("buildx imagetools reaches a localhost registry over plain HTTP")

    assert (
        publisher.registry_digest("localhost:5001/checks-jvm:1-arm64", run=refuse)
        == "localhost:5001|checks-jvm:1-arm64"
    )
