"""Build the platform container images and the third-party components, and push them to ECR.

The ECS tasks and the EKS pods pull only from ECR, because DNS Firewall resolves no public
registry.

- The platform image carries the Temporal Worker Deployment build ID, a release version and a
  UTC timestamp that `scripts.build_id` orders. Its tag is `<build id>-<source hash>-<arch>`,
  so a build whose sources are already in the repository reuses that image and its build ID
  instead of minting a new Worker Deployment version.
- The repository-intelligence, collector, TLS sidecar, OPA, eks-deployer, and buildah builder
  images, the example gate engine images under `examples/gate-engines`, and the catalog sandbox
  images `agent-server-jvm`, `agent-server-go`, and `checks-*` are tagged
  `<version>-<content hash>-<arch>`.
- trivy, osv-scanner, semgrep, ClickHouse, LiteLLM, and Langfuse web and worker are built on the
  hardened base and tagged `<version>-<content hash>-<arch>`. A component whose `<NAME>_IMAGE_MODE`
  pin is `build` builds from the versions `docker/al2023/versions.env` pins. One whose pin is
  `release` copies the released artifacts from its pinned upstream image digest onto the base,
  through its Dockerfile's `<name>-release` stage. The Dockerfile's ARG defaults carry the mode and
  the upstream digest, so the content hash changes with either.

The images are built from the files git tracks or would track, so ignored local artifacts such
as the binaries under `vendor/bin` never reach an image.

The references are written to `images.auto.tfvars.json` in the `private-bedrock` composition
root, which Terraform loads with no flag, and optionally to a manifest that marks the images
this run pushed.

Every image whose Dockerfile starts FROM ${AL2023_IMAGE:?...} builds on the hardened base that
`scripts.al2023_base` describes. Every image is scanned with the Amazon Inspector SBOM generator
and the Inspector Scan API, as `scripts.image_scan` describes, and against the CIS benchmark
before it is pushed, and the results of each CIS scan are written under `--cis-evidence`. An
image with an unaccepted finding at `--block-severity` or above or not yet scored, or a CIS rule
that neither passes nor is accepted, is not pushed, and the run writes no references.

`--stage` splits the run for parallel CI jobs. `base` pushes the hardened base and the CIS scanner,
`group` pulls them and publishes the images one PUBLISH_GROUPS entry names into a partial file, and
`finalize` merges the partials, signs, and writes the references. The default, `all`, does every
step in one process.

With a signing profile, every image a tenant pod may run from the platform catalog is signed with
it through notation and the AWS Signer plugin, run from the buildah builder image this publish
built, so the publishing host needs neither installed. An image that already carries a signature
from that profile is not signed again.

`--release` marks a run whose catalog images will get signed provenance. Each catalog image is
built and pushed under `release-<version>-<content hash>-<arch>`, a form no other run pushes, even
when its content tag already exists, and `--release-record` receives the references the run
pushed under that form, the only images provenance is signed for. ECR tags are immutable, so a
release tag that already exists came from another push, and the run fails unless an earlier
attempt of the same workflow run recorded that digest in the records `--earlier-records` holds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from services import process

from scripts import base_versions, build_capacity
from scripts.build_id import generate_build_id, release_version, source_digest
from scripts.docker_api import Docker, DockerError, ecr_auth
from scripts.image_signing import (
    Signer,
    signing_profile,
)
from scripts.publish_temporal_images import (
    BUILD_TIMEOUT_SECONDS,
    GO_COMPONENTS_FILES,
    PLATFORMS,
    ImageSpec,
    _docker_login,
    _pushed_digest,
    build_command,
    content_hash,
)
from scripts.worker_slots import RELEASE_TAG_PREFIX, build_id_of

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG = "[publish-platform-images]"
IMAGES_FILE = (
    REPO_ROOT / "infra" / "terraform" / "examples" / "private-bedrock" / "images.auto.tfvars.json"
)
TFVARS_KEYS = {
    "platform": "container_platform_image",
    "repo-intelligence": "container_repo_intelligence_image",
    "otel-collector": "container_collector_image",
    "tls-sidecar": "container_tls_sidecar_image",
    "langfuse-web": "container_langfuse_web_image",
    "langfuse-worker": "container_langfuse_worker_image",
    "clickhouse": "container_clickhouse_image",
    "opa": "eks_opa_image",
    "litellm": "eks_litellm_image",
    "openhands-agent-server": "eks_agent_server_image",
    "buildah": "eks_buildah_image",
    "semgrep": "eks_semgrep_image",
    "trivy": "eks_trivy_image",
    "osv-scanner": "eks_osv_scanner_image",
    "eks-deployer": "eks_deployer_image",
    "agent-sandbox-controller": "eks_agent_sandbox_controller_image",
}
PLATFORM = ImageSpec("platform", "docker/Dockerfile", ())
REPO_INTELLIGENCE = ImageSpec(
    "repo-intelligence",
    "docker/repo-intelligence.Dockerfile",
    (
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        "NOTICE",
        "services",
        "adapters",
        "schemas",
        "database",
        "scripts",
        "docker/platform-entrypoint.sh",
    ),
)
COLLECTOR = ImageSpec(
    "otel-collector",
    "docker/otel-collector.Dockerfile",
    ("docker/healthprobe", "docker/al2023/go-component.sh"),
)
OPA = ImageSpec("opa", "docker/opa.Dockerfile", ("docker/healthprobe",))
EKS_DEPLOYER = ImageSpec(
    "eks-deployer",
    "docker/eks-deployer.Dockerfile",
    (
        "LICENSE",
        "NOTICE",
        "docker/eks-deployer",
        "scripts/__init__.py",
        "scripts/agent_sandbox.py",
        "scripts/kube_api.py",
        "scripts/eks_render.py",
        "scripts/tenant_render.py",
        "scripts/tenant_registry.py",
        "scripts/tenant_settings.py",
        "scripts/webhook_eks_render.py",
        "scripts/validation_job.py",
        "scripts/worker_slots.py",
        "scripts/eks_deploy_task.py",
        "scripts/eks_token.py",
        "services/__init__.py",
        "services/litellm_ca.py",
        "services/process.py",
        "deploy/kubernetes",
        "openhands/policies",
        "config/platform/litellm-config.yaml",
        "config/platform/litellm_redaction.py",
        "config/policies",
    ),
)
BUILDAH = ImageSpec("buildah", "docker/buildah.Dockerfile", ("docker/buildah",))
TLS_SIDECAR = ImageSpec(
    "tls-sidecar", "docker/tls-sidecar.Dockerfile", ("docker/tls-sidecar", "docker/healthprobe")
)
GATE_ENGINE_ROOT = "examples/gate-engines"
GATE_ENGINE_IMAGES_KEY = "eks_gate_engine_images"
GATE_ENGINES = {
    name: ImageSpec(f"gate-engine-{name}", "Dockerfile", ("bin", "policy.py", "rules.toml"))
    for name in ("security-policy", "test-policy")
}
RUNTIME_IMAGES_KEY = "eks_runtime_images"
TRIVY = ImageSpec("trivy", "docker/trivy.Dockerfile", ())
OSV_SCANNER = ImageSpec("osv-scanner", "docker/osv-scanner.Dockerfile", ())
SEMGREP = ImageSpec("semgrep", "docker/semgrep.Dockerfile", ("docker/semgrep",))
CLICKHOUSE = ImageSpec("clickhouse", "docker/clickhouse.Dockerfile", ())
LITELLM = ImageSpec("litellm", "docker/litellm.Dockerfile", ("docker/litellm",))
LANGFUSE_WEB = ImageSpec(
    "langfuse-web",
    "docker/langfuse.Dockerfile",
    ("docker/al2023/go-component.sh",),
    target="langfuse-web",
)
LANGFUSE_WORKER = ImageSpec(
    "langfuse-worker",
    "docker/langfuse.Dockerfile",
    ("docker/al2023/go-component.sh",),
    target="langfuse-worker",
)
BUILD = "build"
RELEASE = "release"
# Third-party images the platform builds on the hardened base, with the versions.env key of each
# one's upstream image. The <NAME>_IMAGE_MODE pin selects the Dockerfile's <name>-build stage, or
# its <name>-release stage, which copies the artifacts from the <name>-upstream stage.
IMAGE_COMPONENTS = {
    "trivy": (TRIVY, "TRIVY_UPSTREAM_IMAGE"),
    "osv-scanner": (OSV_SCANNER, "OSV_SCANNER_UPSTREAM_IMAGE"),
    "semgrep": (SEMGREP, "SEMGREP_UPSTREAM_IMAGE"),
    "clickhouse": (CLICKHOUSE, "CLICKHOUSE_IMAGE"),
    "litellm": (LITELLM, "LITELLM_UPSTREAM_IMAGE"),
    "langfuse-web": (LANGFUSE_WEB, "LANGFUSE_WEB_UPSTREAM_IMAGE"),
    "langfuse-worker": (LANGFUSE_WORKER, "LANGFUSE_WORKER_UPSTREAM_IMAGE"),
}
# Third-party images the platform only mirrors from the pinned upstream release.
MIRRORED_IMAGES = {"agent-sandbox-controller": "AGENT_SANDBOX_CONTROLLER_IMAGE"}
AGENT_SERVER_DOCKERFILE = "docker/agent-server.Dockerfile"
AGENT_SERVER_INPUTS = ("docker/agent-server", "docker/al2023/go-component.sh")
# The repository keeps the name the mirrored upstream image used, so its signatures and the
# eks_agent_server_image variable carry over.
AGENT_SERVER = ImageSpec(
    "openhands-agent-server",
    AGENT_SERVER_DOCKERFILE,
    AGENT_SERVER_INPUTS,
    target="agent-server-python-node",
)
CHECKS_DOCKERFILE = "docker/checks.Dockerfile"
# The catalog images beside the agent-server image that runtime profiles name as catalog:<name>.
RUNTIME_IMAGES = {
    **{
        name: ImageSpec(name, AGENT_SERVER_DOCKERFILE, AGENT_SERVER_INPUTS, target=name)
        for name in ("agent-server-jvm", "agent-server-go")
    },
    **{
        name: ImageSpec(name, CHECKS_DOCKERFILE, (), target=name)
        for name in ("checks-python", "checks-node", "checks-jvm", "checks-go")
    },
}
# The catalog repositories a tenant pod may run, which the platform signs.
SIGNED_CATALOG = frozenset(
    {
        "semgrep",
        "trivy",
        "osv-scanner",
        "gate-engine-security-policy",
        "gate-engine-test-policy",
        "openhands-agent-server",
        "tls-sidecar",
        "agent-server-jvm",
        "agent-server-go",
        "checks-python",
        "checks-node",
        "checks-jvm",
        "checks-go",
        "buildah",
    }
)
_PINNED_REFERENCE = re.compile(
    r"^(?P<source>[^@\s]+):(?P<tag>[\w.-]+)@(?P<digest>sha256:[0-9a-f]{64})$"
)


class PublishError(Exception):
    """An image could not be published as pinned."""


@dataclass(frozen=True)
class Mirror:
    name: str
    source: str
    tag: str
    digest: str
    origin: str = "compose.yaml"


def pinned(name: str, reference: str, origin: str) -> Mirror:
    match = _PINNED_REFERENCE.match(reference)
    if match is None:
        raise PublishError(f"{origin} pins {name} as {reference}, without a tag and digest")
    return Mirror(name, match["source"], match["tag"], match["digest"], origin)


def mode_pin(name: str) -> str:
    return f"{name.upper().replace('-', '_')}_IMAGE_MODE"


def component_mode(pins: Mapping[str, str], name: str) -> str:
    return pins.get(mode_pin(name), BUILD)


def image_mode(root: Path, name: str) -> str:
    """Return the image mode versions.env pins for a third-party component, else an empty string.

    The Dockerfile's `<NAME>_IMAGE_MODE` ARG default repeats the pin, so it is the mode the build
    runs in.
    """
    if name not in IMAGE_COMPONENTS:
        return ""
    return component_mode(base_versions.load(root / "docker" / "al2023" / "versions.env"), name)


def release_stage(dockerfile: str, name: str) -> bool:
    """Return whether the Dockerfile has the `<name>-release` stage that release mode selects."""
    stage = rf"^FROM\s+\S+\s+AS\s+{re.escape(name)}-release\s*$"
    return re.search(stage, dockerfile, re.M | re.I) is not None


def build_inputs_stage(dockerfile: str, name: str) -> bool:
    """Return whether the Dockerfile has the `<name>-build-inputs` stage the findings compare."""
    stage = rf"^FROM\s+scratch\s+AS\s+{re.escape(name)}-build-inputs\s*$"
    return re.search(stage, dockerfile, re.M | re.I) is not None


def upstream_artifacts(dockerfile: str, name: str) -> tuple[str, ...]:
    """Return the paths the Dockerfile copies from its `<name>-upstream` stage."""
    paths: list[str] = []
    copies = rf"^COPY\s+(.*--from={re.escape(name)}-upstream\s.*)$"
    for line in re.findall(copies, dockerfile, re.M):
        arguments = [part for part in line.split() if not part.startswith("--")]
        paths.extend(arguments[:-1])
    return tuple(dict.fromkeys(paths))


def image_mode_problems(pins: Mapping[str, str], root: Path) -> list[str]:
    """Return one problem for each <NAME>_IMAGE_MODE pin that its Dockerfile cannot build.

    A component that declares a build-mode memory requirement also needs the
    `<name>-build-inputs` stage that a refusal compares the release findings against.
    """
    problems = []
    for name, (spec, _) in IMAGE_COMPONENTS.items():
        mode = component_mode(pins, name)
        if name in build_capacity.BUILD_MODE_MEMORY_MIB and not build_inputs_stage(
            (root / spec.dockerfile).read_text(encoding="utf-8"), name
        ):
            problems.append(
                f"{name} declares a build-mode memory requirement, and {spec.dockerfile} has no "
                f"{name}-build-inputs stage to compare its release findings with."
            )
        if mode not in (BUILD, RELEASE):
            problems.append(f"{mode_pin(name)} is {mode}, not {BUILD} or {RELEASE}.")
        elif mode == RELEASE and not release_stage(
            (root / spec.dockerfile).read_text(encoding="utf-8"), name
        ):
            problems.append(
                f"{mode_pin(name)} is {RELEASE}, and {spec.dockerfile} has no {name}-release "
                "stage to install the upstream artifacts on the hardened base."
            )
    return problems


def base_image_version(dockerfile: str, image: str) -> str:
    """Return the version of the pinned `image` a FROM line or an ARG default names."""
    match = re.search(
        rf"^(?:FROM \S*|ARG \w+=\S*){re.escape(image)}:([0-9.]+)@sha256:", dockerfile, re.M
    )
    if match is None:
        raise PublishError(f"the Dockerfile pins no {image} image by version and digest")
    return match.group(1)


def pinned_version(dockerfile: str, name: str) -> str:
    """Return the version an `ARG <name>=v<version>` default pins, without its leading v."""
    match = re.search(rf"^ARG {re.escape(name)}=v?([0-9][0-9.]*)$", dockerfile, re.M)
    if match is None:
        raise PublishError(f"the Dockerfile pins no {name}")
    return match.group(1)


def platform_source_hash(root: Path, arch: str) -> str:
    digest = hashlib.sha256(source_digest(root).encode())
    digest.update(f"\0{arch}".encode())
    return digest.hexdigest()[:12]


def _tagged_images(ecr, repository: str) -> Iterator[tuple[str, str]]:
    paginator = ecr.get_paginator("describe_images")
    for page in paginator.paginate(repositoryName=repository, filter={"tagStatus": "TAGGED"}):
        for detail in page["imageDetails"]:
            for tag in detail.get("imageTags", []):
                yield tag, detail["imageDigest"]


def published_platform_tag(ecr, repository: str, source_hash: str, arch: str) -> tuple[str, str]:
    """Return the tag and digest of a platform image already built from these sources."""
    suffix = f"-{source_hash}-{arch}"
    for tag, digest in _tagged_images(ecr, repository):
        if tag.endswith(suffix):
            return tag, digest
    return "", ""


@contextmanager
def build_context(root: Path) -> Iterator[Path]:
    """Copy the files git tracks or would track into a temporary build context."""
    listing = process.run(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        check=True,
    )
    with tempfile.TemporaryDirectory(prefix="platform-image-") as directory:
        context = Path(directory)
        for name in filter(None, listing.stdout.decode().split("\0")):
            source = root / name
            if not source.is_file():
                continue
            target = context / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        yield context


class Publisher:
    def __init__(
        self,
        ecr,
        registry: str,
        name_prefix: str,
        arch: str,
        scanner=None,
        run=None,
        log=LOG,
        base=None,
        release: bool = False,
        recorded: Collection[str] = (),
    ) -> None:
        self.log = log
        self.release = release
        self.recorded = frozenset(recorded)
        self.base = base
        self.ecr = ecr
        self.registry = registry
        self.name_prefix = name_prefix
        self.arch = arch
        self.scanner = scanner
        self.run = run or process.run
        self._logged_in = False
        self._login_lock = threading.Lock()
        self.gate: build_capacity.Gate | None = None
        self.pushed: list[str] = []
        self.released: list[str] = []
        self.refused: list[str] = []

    def _passes_scan(self, local: str, keys: list[str]) -> bool:
        """Scan an image the local Docker holds, recording it as refused when it fails."""
        if self.scanner is None:
            return True
        result = self.scanner.scan(local, keys)
        print(f"{self.log} {result.describe()}")
        for line in result.detail():
            print(f"{self.log}   {line}")
        if not result.passed:
            self.refused.append(result.describe())
        return result.passed

    def _passes_cis(self, context: Path, image: str, name: str) -> bool:
        """Scan an image against the CIS benchmark, recording it as refused when it fails."""
        if self.base is None:
            return True
        problems = self.base.scan(context, image, name)
        print(f"{self.log} {image} {'fails' if problems else 'passes'} the CIS benchmark scan")
        for problem in problems:
            print(f"{self.log}   {problem}")
        if problems:
            self.refused.append(f"{image} fails {len(problems)} CIS benchmark check(s)")
        return not problems

    def _repository(self, name: str) -> str:
        return f"{self.name_prefix}/{name}" if self.name_prefix else name

    def _login(self) -> None:
        with self._login_lock:
            if not self._logged_in:
                _docker_login(self.ecr, self.registry)
                self._logged_in = True

    def _build(
        self, spec: ImageSpec, context: Path, tag: str, build_args: dict[str, str] | None = None
    ) -> str:
        release = self.release and spec.name in SIGNED_IMAGES
        if release:
            tag = f"{RELEASE_TAG_PREFIX}{tag}"
        repository = self._repository(spec.name)
        image = f"{self.registry}/{repository}:{tag}"
        digest = _pushed_digest(self.ecr, repository, tag)
        if digest and not release:
            print(f"{self.log} {image} is already pushed")
            return f"{image}@{digest}"
        if digest:
            reference = f"{image}@{digest}"
            if reference not in self.recorded:
                raise PublishError(
                    f"{image} already exists with digest {digest}, and this run did not push it. "
                    "Release tags are immutable, so publish the release under a new v tag."
                )
            print(f"{self.log} {image} was pushed by an earlier attempt of this run")
            self.released.append(reference)
            return reference
        dockerfile = build_capacity.dockerfile_digest(
            (context / spec.dockerfile).read_text(encoding="utf-8")
        )
        mode = image_mode(context, spec.name)
        if self.gate is None:
            build_capacity.refuse_unless_fits(
                spec.name, partial(self._probe_image, context), dockerfile, mode, self.arch
            )
        building = self.gate.building(spec.name, dockerfile, mode) if self.gate else nullcontext()
        with building:
            return self._build_and_push(spec, context, image, tag, build_args, release)

    def _build_and_push(
        self,
        spec: ImageSpec,
        context: Path,
        image: str,
        tag: str,
        build_args: dict[str, str] | None,
        release: bool,
    ) -> str:
        self._login()
        dockerfile = (context / spec.dockerfile).read_text(encoding="utf-8")
        if self.base is not None:
            build_args = {**self.base.build_args(context, dockerfile), **(build_args or {})}
        print(f"{self.log} building {image} for {PLATFORMS[self.arch]}")
        if self.scanner is None and self.base is None:
            self.run(
                build_command(spec, context, image, self.arch, build_args),
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )
        else:
            if built_locally(image):
                # The tag names the content hash of these sources, so the local image is the one
                # this build would produce, and a pre-push exception that cites its ID still holds.
                print(f"{self.log} {image} is already built locally from these sources")
            else:
                self.run(
                    build_command(spec, context, image, self.arch, build_args, output="--load"),
                    timeout=BUILD_TIMEOUT_SECONDS,
                    check=True,
                )
            if not self._passes_scan(image, [f"{image}@{local_image_id(image)}"]):
                return f"{image}@refused"
            if not self._passes_cis(context, image, spec.name):
                return f"{image}@refused"
            with Docker(timeout=BUILD_TIMEOUT_SECONDS) as docker:
                docker.push(image, auth=ecr_auth(self.ecr, self.registry))
        digest = _pushed_digest(self.ecr, self._repository(spec.name), tag)
        self.pushed.append(f"{image}@{digest}")
        if release:
            self.released.append(f"{image}@{digest}")
        return f"{image}@{digest}"

    def platform(self, context: Path) -> str:
        """Push the platform image, or reuse one these sources built outside a release run."""
        repository = self._repository(PLATFORM.name)
        source_hash = platform_source_hash(context, self.arch)
        tag, digest = ("", "")
        if not self.release:
            tag, digest = published_platform_tag(self.ecr, repository, source_hash, self.arch)
        if tag:
            image = f"{self.registry}/{repository}:{tag}"
            print(f"{self.log} {image} is already pushed, build ID {build_id_of(tag)}")
            return f"{image}@{digest}"
        build_id = generate_build_id()
        build_args = {"AGENT_BUILD_ID": build_id}
        return self._build(PLATFORM, context, f"{build_id}-{source_hash}-{self.arch}", build_args)

    def _probe_image(self, context: Path) -> str:
        """Return the image a throwaway container reads the Docker host's memory from."""
        if self.base is not None:
            return self.base.reference(context)
        return base_versions.load(context / "docker" / "al2023" / "versions.env")["AL2023_IMAGE"]

    def built(self, spec: ImageSpec, context: Path, version: str) -> str:
        return self._build(spec, context, f"{version}-{content_hash(spec, context)}-{self.arch}")

    def tagged(self, spec: ImageSpec, context: Path, tag: str) -> str:
        return self._build(spec, context, tag)

    def mirror(self, mirror: Mirror) -> str:
        repository = self._repository(mirror.name)
        image = f"{self.registry}/{repository}:{mirror.tag}"
        digest = _pushed_digest(self.ecr, repository, mirror.tag)
        if digest:
            print(f"{self.log} {image} is already pushed")
        else:
            self._login()
            upstream = f"{mirror.source}@{mirror.digest}"
            if self.scanner is not None:
                with Docker(timeout=BUILD_TIMEOUT_SECONDS) as docker:
                    docker.pull(upstream, PLATFORMS[self.arch])
                if not self._passes_scan(upstream, [upstream, f"{image}@{mirror.digest}"]):
                    return f"{image}@refused"
            print(f"{self.log} copying {upstream} to {image}")
            self.run(
                [
                    "docker",
                    "buildx",
                    "imagetools",
                    "create",
                    "--tag",
                    image,
                    f"{mirror.source}@{mirror.digest}",
                ],
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )
            digest = _pushed_digest(self.ecr, repository, mirror.tag)
            self.pushed.append(f"{image}@{digest}")
        if digest != mirror.digest:
            raise PublishError(
                f"{image} has digest {digest}, and {mirror.origin} pins {mirror.digest}. "
                "Delete the tag from the repository and publish again."
            )
        return f"{image}@{digest}"


def image_version(spec: ImageSpec, context: Path) -> str:
    """Return the version an image's tag carries, its upstream version or the platform release."""
    if spec.name == COLLECTOR.name:
        dockerfile = (context / COLLECTOR.dockerfile).read_text(encoding="utf-8")
        return base_image_version(dockerfile, "opentelemetry-collector-contrib")
    if spec.name == OPA.name:
        dockerfile = (context / GO_COMPONENTS_FILES[0]).read_text(encoding="utf-8")
        return pinned_version(dockerfile, "OPA_VERSION")
    return release_version()


def image_steps(
    publisher: Publisher, context: Path, pins: Mapping[str, str]
) -> dict[str, Callable[[], str]]:
    """Return the step that publishes each image, keyed by its repository name, in build order."""
    release = release_version()
    steps: dict[str, Callable[[], str]] = {
        PLATFORM.name: partial(publisher.platform, context),
        REPO_INTELLIGENCE.name: partial(publisher.built, REPO_INTELLIGENCE, context, release),
        COLLECTOR.name: partial(
            publisher.built, COLLECTOR, context, image_version(COLLECTOR, context)
        ),
        TLS_SIDECAR.name: partial(publisher.built, TLS_SIDECAR, context, release),
        EKS_DEPLOYER.name: partial(publisher.built, EKS_DEPLOYER, context, release),
        BUILDAH.name: partial(publisher.built, BUILDAH, context, release),
    }
    for name, spec in GATE_ENGINES.items():
        steps[spec.name] = partial(
            publisher.built, spec, context / GATE_ENGINE_ROOT / name, release
        )
    for spec in RUNTIME_IMAGES.values():
        steps[spec.name] = partial(publisher.built, spec, context, release)
    steps[AGENT_SERVER.name] = partial(publisher.built, AGENT_SERVER, context, release)
    steps[OPA.name] = partial(publisher.built, OPA, context, image_version(OPA, context))
    problems = image_mode_problems(pins, context)
    if problems:
        raise PublishError(" ".join(problems))
    for name, (spec, _) in IMAGE_COMPONENTS.items():
        steps[name] = partial(publisher.built, spec, context, release)
    for name, key in MIRRORED_IMAGES.items():
        steps[name] = partial(
            publisher.mirror, pinned(name, pins[key], "docker/al2023/versions.env")
        )
    return steps


ALL = "all"
BASE_STAGE = "base"
GROUP_STAGE = "group"
FINALIZE_STAGE = "finalize"
# The images each parallel job of the publish-images workflow builds, balanced by build time.
# The groups together hold every image image_steps publishes, which a unit test checks.
PUBLISH_GROUPS = {
    "langfuse-web": ("langfuse-web",),
    "langfuse-worker": ("langfuse-worker",),
    "scanners": ("trivy", "osv-scanner", "repo-intelligence"),
    "platform": ("platform", "eks-deployer", "opa", "agent-sandbox-controller"),
    "sandbox": ("openhands-agent-server", "agent-server-jvm", "agent-server-go"),
    "checks": ("checks-python", "checks-node", "checks-jvm", "checks-go"),
    "services": ("litellm", "semgrep", "clickhouse"),
    "tools": (
        "buildah",
        "gate-engine-security-policy",
        "gate-engine-test-policy",
        "otel-collector",
        "tls-sidecar",
    ),
}
# Every image the publish run pushes is signed, and a release run tags each one it builds
# `release-{version}-{hash}-{arch}` and attaches its provenance. The base and the CIS scanner are
# build tools a later run reuses by content hash, as are the Go components, so they are signed
# without provenance.
SIGNED_IMAGES = frozenset(
    {name for names in PUBLISH_GROUPS.values() for name in names}
    | SIGNED_CATALOG
    | {"al2023-base", "al2023-openscap", "go-components"}
)


def publish(
    publisher: Publisher,
    root: Path = REPO_ROOT,
    only: Collection[str] | None = None,
    jobs: str = "1",
) -> list[str]:
    """Push every image, or the images `only` names, whose tag is not yet in its repository.

    With `jobs` other than 1, the builds run in parallel as `scripts.build_capacity` admits them.
    """
    pins = base_versions.load(root / "docker" / "al2023" / "versions.env")
    with build_context(root) as context:
        steps = image_steps(publisher, context, pins)
        unknown = sorted(set(only or ()) - set(steps))
        if unknown:
            raise PublishError(f"no image is named {', '.join(unknown)}")
        selected = [(name, step) for name, step in steps.items() if only is None or name in only]
        if jobs.strip() == "1" or len(selected) < 2:
            return [step() for _, step in selected]
        return _publish_parallel(publisher, context, pins, selected, jobs)


def _publish_parallel(
    publisher: Publisher,
    context: Path,
    pins: Mapping[str, str],
    selected: list[tuple[str, Callable[[], str]]],
    jobs: str,
) -> list[str]:
    """Run the steps through a capacity gate, stopping new builds after the first failure."""
    from concurrent.futures import ThreadPoolExecutor

    probe_image = pins["AL2023_IMAGE"]
    if publisher.base is not None:
        probe_image = publisher.base.reference(context)
        publisher.base.go_components(context)
    failed = threading.Event()
    with build_capacity.probe(probe_image) as read:
        gate = build_capacity.Gate(
            read, build_capacity.job_limit(jobs, read()), arch=publisher.arch
        )
        print(f"{publisher.log} building up to {gate.limit} images at once")

        def run_step(name: str, step: Callable[[], str]) -> str:
            if failed.is_set():
                raise PublishError(f"{name} was not built, because an earlier build failed")
            try:
                return step()
            except BaseException:
                failed.set()
                raise

        publisher.gate = gate
        try:
            with gate.sampling(), ThreadPoolExecutor(gate.limit) as pool:
                futures = [pool.submit(run_step, name, step) for name, step in selected]
                return [future.result() for future in futures]
        finally:
            publisher.gate = None


def build_locally(
    images: list[tuple[ImageSpec, str, dict[str, str]]],
    arch: str,
    root: Path = REPO_ROOT,
    run=None,
) -> None:
    """Build each (spec, image, build args) into the local image store with the publish command.

    The build context, the hardened base, and the build command are the ones a publish uses, so a
    cluster that runs these images runs what the registry would receive. Every image passes the
    capacity check before the first one builds.
    """
    from scripts.al2023_base import Base

    run = run or process.run
    base = Base(arch, run)
    with build_context(root) as context:
        for spec, _, _ in images:
            build_capacity.refuse_unless_fits(
                spec.name,
                partial(base.reference, context),
                build_capacity.dockerfile_digest(
                    (context / spec.dockerfile).read_text(encoding="utf-8")
                ),
                image_mode(context, spec.name),
                arch,
            )
        for spec, image, build_args in images:
            dockerfile = (context / spec.dockerfile).read_text(encoding="utf-8")
            arguments = {**base.build_args(context, dockerfile), **build_args}
            print(f"{LOG} building {image} for {PLATFORMS[arch]} into the local image store")
            run(
                build_command(spec, context, image, arch, arguments, output="--load"),
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )


def image_name(reference: str) -> str:
    """Return the repository suffix of a registry/prefix/name:tag@digest reference."""
    return reference.split("@", 1)[0].rsplit(":", 1)[0].rsplit("/", 1)[1]


def tfvars(references: list[str]) -> dict[str, object]:
    """Map each reference to the composition-root variable that takes it.

    The gate engine images go into one map keyed by the engine name gate_engine.yaml uses, and the
    catalog sandbox images into one keyed by the catalog name a runtime profile uses.
    """
    maps = {
        **{spec.name: (GATE_ENGINE_IMAGES_KEY, name) for name, spec in GATE_ENGINES.items()},
        **{spec.name: (RUNTIME_IMAGES_KEY, name) for name, spec in RUNTIME_IMAGES.items()},
    }
    values: dict[str, object] = {}
    grouped: dict[str, dict[str, str]] = {}
    for reference in references:
        name = image_name(reference)
        if name in maps:
            key, entry = maps[name]
            group = grouped.setdefault(key, {})
            values.setdefault(key, group)
            group[entry] = reference
        else:
            values[TFVARS_KEYS[name]] = reference
    return values


def built_locally(image: str) -> bool:
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        return docker.image(image) is not None


def local_image_id(image: str) -> str:
    """Return the ID of an image the local image store holds, the digest of its index."""
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        inspected = docker.image(image)
    if inspected is None:
        raise DockerError(f"the local image store holds no {image}", 404)
    return str(inspected["Id"])


LOCAL_REGISTRY_HOSTS = frozenset({"localhost", "127.0.0.1"})


def registry_digest(image: str, run=None) -> str:
    """Return the digest a registry holds for `image`, the sha256 of its raw manifest."""
    registry, _, reference = image.partition("/")
    if registry.partition(":")[0] in LOCAL_REGISTRY_HOSTS:
        return local_registry_digest(registry, reference)
    run = run or process.run
    raw = run(
        ["docker", "buildx", "imagetools", "inspect", "--raw", image],
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        check=True,
    ).stdout
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def local_registry_digest(
    registry: str, reference: str, get: Callable[..., Any] | None = None
) -> str:
    """Return the digest the local registry holds for `repository:tag`.

    buildx reaches a localhost registry over plain HTTP, and the local registry serves TLS only,
    so the digest is read over HTTPS verified against the local CA.
    """
    import ssl

    import httpx
    from services.integration.image_resolution import MANIFEST_TYPES

    from scripts.local_tls import ca_file

    repository, _, tag = reference.rpartition(":")
    get = get or httpx.head
    response = get(
        f"https://{registry}/v2/{repository}/manifests/{tag}",
        headers={"Accept": ", ".join(MANIFEST_TYPES)},
        verify=ssl.create_default_context(cafile=str(ca_file())),
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return str(response.headers["Docker-Content-Digest"])


def push_locally(
    images: Mapping[str, tuple[ImageSpec, Path]], registry: str, arch: str, run=None
) -> dict[str, str]:
    """Build each (spec, context) on the hardened base, push it to a registry, and pin it.

    Returns each image by its key, as `<registry>/<spec name>:<tag>@<digest>`.
    """
    from scripts.al2023_base import Base

    run = run or process.run
    base = Base(arch, run)
    pushed = {}
    for key, (spec, context) in images.items():
        tag = f"{release_version()}-{content_hash(spec, context)}-{arch}"
        image = f"{registry}/{spec.name}:{tag}"
        dockerfile = (context / spec.dockerfile).read_text(encoding="utf-8")
        print(f"{LOG} building {image} for {PLATFORMS[arch]}")
        run(
            build_command(spec, context, image, arch, base.build_args(context, dockerfile)),
            timeout=BUILD_TIMEOUT_SECONDS,
            check=True,
        )
        pushed[key] = f"{image}@{registry_digest(image, run)}"
    return pushed


def push_engines_locally(registry: str, arch: str, root: Path = REPO_ROOT, run=None) -> dict:
    """Build each example gate engine, push it to a local registry, and return it by digest."""
    with build_context(root) as context:
        engines = {
            name: (spec, context / GATE_ENGINE_ROOT / name) for name, spec in GATE_ENGINES.items()
        }
        return push_locally(engines, registry, arch, run)


def manifest(references: list[str], pushed: list[str]) -> list[dict[str, object]]:
    """Describe each reference by repository and digest, and whether this run pushed it."""
    entries = []
    for reference in references:
        image, digest = reference.split("@", 1)
        entries.append(
            {
                "name": image_name(reference),
                "repository": image.rsplit(":", 1)[0],
                "digest": digest,
                "reference": reference,
                "pushed": reference in pushed,
            }
        )
    return entries


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _run_attempt() -> int:
    return int(os.environ.get("GITHUB_RUN_ATTEMPT") or "1")


def release_record(released: list[str]) -> dict[str, object]:
    """Describe the release references this attempt of the workflow run pushed or accepted."""
    return {
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "attempt": _run_attempt(),
        "pushed": released,
    }


def earlier_releases(directory: Path, run_id: str, attempt: int) -> frozenset[str]:
    """Return the release references earlier attempts of workflow run `run_id` recorded."""
    found: set[str] = set()
    for path in sorted(directory.rglob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if str(record["run_id"]) == run_id and int(record["attempt"]) < attempt:
            found.update(record["pushed"])
    return frozenset(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name-prefix", default="agentic-platform", help="Repository prefix.")
    parser.add_argument("--arch", choices=sorted(PLATFORMS), default="arm64")
    parser.add_argument("--region", default="", help="Registry region. Defaults to AWS_REGION.")
    parser.add_argument(
        "--images-file", type=Path, default=IMAGES_FILE, help="Where to write the tfvars JSON."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Also describe each image and whether it was pushed.",
    )
    parser.add_argument(
        "--signing-profile",
        default="",
        help=(
            "AWS Signer profile ARN to sign the catalog images with. Defaults to "
            "IMAGE_SIGNING_PROFILE_ARN, then the composition root's image_signing_profile_arn."
        ),
    )
    parser.add_argument(
        "--unsigned",
        action="store_true",
        help="Publish without signing, for a deployment that does not verify signatures.",
    )
    parser.add_argument(
        "--block-severity",
        default="high",
        choices=("low", "medium", "high", "critical"),
        help="Lowest Inspector severity that keeps an image from being pushed.",
    )
    parser.add_argument(
        "--exceptions",
        default="",
        help="A local image_exceptions.yaml to read in place of the platform exceptions file.",
    )
    parser.add_argument(
        "--cis-evidence",
        type=Path,
        default=Path("cis-evidence"),
        help="Directory for the CIS benchmark scan results of the base and of each image.",
    )
    parser.add_argument(
        "--stage",
        choices=(ALL, BASE_STAGE, GROUP_STAGE, FINALIZE_STAGE),
        default=ALL,
        help=(
            "all publishes every image in one process. base pushes the hardened base and the CIS "
            "scanner for parallel jobs, group publishes the images of --group and writes "
            "--partial, and finalize merges the partials in --partials, signs, and writes the "
            "references."
        ),
    )
    parser.add_argument("--group", choices=sorted(PUBLISH_GROUPS), help="The group to publish.")
    parser.add_argument(
        "--jobs",
        default=os.environ.get("PUBLISH_BUILD_JOBS", "auto"),
        help="Most image builds at once, a number or auto, from PUBLISH_BUILD_JOBS by default.",
    )
    parser.add_argument(
        "--partial", type=Path, default=None, help="Where a group writes its references."
    )
    parser.add_argument(
        "--partials", type=Path, default=None, help="The directory finalize reads partials from."
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help=(
            "Build and push every catalog image under a release- tag for provenance signing, and "
            "fail on a release tag this workflow run did not push."
        ),
    )
    parser.add_argument(
        "--release-record",
        type=Path,
        default=None,
        help="Where to write the release references this run pushed, the provenance input.",
    )
    parser.add_argument(
        "--earlier-records",
        type=Path,
        default=None,
        help=(
            "The directory of release records earlier attempts of this workflow run wrote, read "
            "when GITHUB_RUN_ATTEMPT is above 1."
        ),
    )
    args = parser.parse_args(argv)
    if args.stage == GROUP_STAGE and (args.group is None or args.partial is None):
        parser.error("--stage group needs --group and --partial")
    if args.stage == FINALIZE_STAGE and args.partials is None:
        parser.error("--stage finalize needs --partials")

    from scripts.aws_clients import configure_aws_fips
    from scripts.config import get_settings

    profile = signing_profile(args.signing_profile)
    if not profile and not args.unsigned and args.stage in (ALL, FINALIZE_STAGE):
        print(
            f"{LOG} no signing profile, so nothing is published. Set IMAGE_SIGNING_PROFILE_ARN or "
            "--signing-profile to the image_signing_profile_arn output, or pass --unsigned for a "
            "deployment that does not verify signatures."
        )
        return 1

    settings = get_settings()
    configure_aws_fips(settings)

    import boto3

    region = args.region or settings.aws_region
    session = boto3.Session(region_name=region)
    account = session.client("sts").get_caller_identity()["Account"]
    registry = f"{account}.dkr.ecr.{region}.amazonaws.com"
    ecr = session.client("ecr")
    if args.stage == BASE_STAGE:
        from scripts.al2023_base import Base

        with build_context(REPO_ROOT) as context:
            Base(args.arch, evidence=args.cis_evidence).share(
                context, ecr, registry, args.name_prefix
            )
        return 0
    if args.stage == FINALIZE_STAGE:
        try:
            references, pushed, released = merge_partials(args.partials)
        except PublishError as exc:
            print(f"{LOG} {exc}")
            return 1
        if args.release_record is not None:
            write_json(args.release_record, release_record(released))
        return _finish(args, session, ecr, registry, profile, references, pushed)

    from services.integration.image_exceptions import platform_exceptions

    from scripts.al2023_base import Base
    from scripts.image_scan import ImageScanner

    scanner = ImageScanner(
        session,
        args.arch,
        block=args.block_severity,
        exceptions=platform_exceptions(settings, args.exceptions),
    )
    base = Base(args.arch, evidence=args.cis_evidence, record_base=args.stage == ALL)
    recorded = frozenset()
    if args.earlier_records is not None and _run_attempt() > 1:
        recorded = earlier_releases(
            args.earlier_records, os.environ.get("GITHUB_RUN_ID", ""), _run_attempt()
        )
    publisher = Publisher(
        ecr,
        registry,
        args.name_prefix,
        args.arch,
        scanner,
        base=base,
        release=args.release,
        recorded=recorded,
    )
    only = PUBLISH_GROUPS[args.group] if args.stage == GROUP_STAGE else None
    build_capacity.bound_build_cache(LOG)
    try:
        if args.stage == GROUP_STAGE:
            with build_context(REPO_ROOT) as context:
                base.seed(context, ecr, registry, args.name_prefix)
        references = publish(publisher, only=only, jobs=args.jobs)
    except PublishError as exc:
        print(f"{LOG} {exc}")
        return 1
    except build_capacity.CapacityError as exc:
        print(exc)
        return 1
    finally:
        if args.release_record is not None:
            write_json(args.release_record, release_record(publisher.released))
    if args.stage == GROUP_STAGE:
        write_json(
            args.partial,
            {
                "references": references,
                "pushed": publisher.pushed,
                "released": publisher.released,
                "refused": publisher.refused,
            },
        )
        print(f"{LOG} wrote {args.partial}")
    if publisher.refused:
        for refusal in publisher.refused:
            print(f"{LOG} not pushed: {refusal}")
        print(
            f"{LOG} {len(publisher.refused)} image(s) carry blocking findings and were not "
            f"pushed, so {args.images_file} is unchanged. Rebuild each on a patched base, or "
            "accept each finding in the exceptions file with a reason and an expiry."
        )
        return 1
    if args.stage == GROUP_STAGE:
        return 0
    return _finish(args, session, ecr, registry, profile, references, publisher.pushed)


def merge_partials(directory: Path) -> tuple[list[str], list[str], list[str]]:
    """Merge the references, pushes, and release references every group wrote.

    A refusal or a group that is missing stops the merge.
    """
    references: list[str] = []
    pushed: list[str] = []
    released: list[str] = []
    for path in sorted(directory.rglob("*.json")):
        partial_run = json.loads(path.read_text(encoding="utf-8"))
        if partial_run["refused"]:
            raise PublishError(f"{path.name} refused {', '.join(partial_run['refused'])}")
        references += partial_run["references"]
        pushed += partial_run["pushed"]
        released += partial_run["released"]
    expected = {name for names in PUBLISH_GROUPS.values() for name in names}
    missing = sorted(expected - {image_name(reference) for reference in references})
    if missing:
        raise PublishError(f"no group published {', '.join(missing)}")
    return references, pushed, released


def _finish(args, session, ecr, registry, profile, references, pushed) -> int:
    """Sign the catalog images, then write the references and the manifest."""
    try:
        if profile:
            builder = next(r for r in references if image_name(r) == BUILDAH.name)
            from scripts.al2023_base import Base

            bases = Base(args.arch).shared_references(REPO_ROOT, ecr, registry, args.name_prefix)
            Signer(session, ecr, registry, profile, args.arch).sign([*references, *bases], builder)
        else:
            print(f"{LOG} --unsigned, so the catalog images are not signed")
    except PublishError as exc:
        print(f"{LOG} {exc}")
        return 1
    for reference in references:
        print(reference)
    write_json(args.images_file, tfvars(references))
    print(f"{LOG} wrote {args.images_file}")
    if args.manifest is not None:
        write_json(args.manifest, manifest(references, pushed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
