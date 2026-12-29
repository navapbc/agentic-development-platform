"""Pull the low-churn images ECR already holds for these sources, in place of building them.

A local reload under the platform-development preset looks up each low-churn image by the tag
a publish of these sources writes, `<version>-<hash>-<arch>` or its release form
`release-<version>-<hash>-<arch>`, with the checkout's version and the content hash of its local
sources. A third-party component's Dockerfile names its image mode and its pinned upstream digest,
so the hash matches only an image built in the same mode from the same upstream release. A match
is reused only when a Notation signature of the platform's signing profile targets its digest,
and it is then pulled and tagged as the local image the build would have produced, and the build
skips it. A missing tag, a missing signature, no AWS session, or an unreachable registry falls back
to the local build with one printed line, and nothing here pushes to ECR.

The signature check reads the signature's envelope without verifying it, because only the
principals that sign may push to the platform repositories, as the ECR repository policy that
`image_push_admin_arns` turns on enforces.

Low-churn images are every published image except the platform image, which changes with every
source edit, and the EKS deployer image, which only AWS runs. The Temporal server, admin-tools,
and UI images are matched by the `<version>-<hash>-<arch>` tag the Temporal publisher writes.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services import process

from scripts import build_capacity
from scripts.docker_api import Docker, DockerError, RegistryAuth, ecr_auth
from scripts.publish_platform_images import (
    CLICKHOUSE,
    COLLECTOR,
    LANGFUSE_WEB,
    LANGFUSE_WORKER,
    PUBLISH_GROUPS,
    RELEASE_TAG_PREFIX,
    REPO_INTELLIGENCE,
    REPO_ROOT,
    build_context,
    content_hash,
    image_mode,
)

LOG = "[image-reuse]"
REGISTRY_TIMEOUT_SECONDS = 15.0
NOT_LOW_CHURN = frozenset({"platform", "eks-deployer"})
LOW_CHURN = tuple(
    name for names in PUBLISH_GROUPS.values() for name in names if name not in NOT_LOW_CHURN
)
COMPOSE_IMAGES = {
    "clickhouse": CLICKHOUSE,
    "langfuse-web": LANGFUSE_WEB,
    "langfuse-worker": LANGFUSE_WORKER,
    "otel-collector": COLLECTOR,
    "repo-intelligence": REPO_INTELLIGENCE,
    "repo-index-worker": REPO_INTELLIGENCE,
}
TEMPORAL_COMPOSE_IMAGES = {
    "temporal": "temporal-server",
    "temporal-admin-tools": "temporal-admin-tools",
    "temporal-ui": "temporal-ui",
}

Runner = Callable[..., Any]


@dataclass(frozen=True)
class Source:
    """The platform ECR a workstation reads published images from."""

    ecr: Any
    registry: str
    arch: str
    name_prefix: str = "agentic-platform"
    profile: str = ""
    token: str = ""
    registry_client: Callable[[], Any] | None = None

    def _repository(self, name: str) -> str:
        return f"{self.name_prefix}/{name}" if self.name_prefix else name

    def published(self, spec: Any, root: Path = REPO_ROOT) -> str:
        """Return the published reference of the image these sources build, or an empty string.

        `root` must be a build context, because the publisher hashes one, and a checkout also
        holds untracked files such as `__pycache__` that no published hash covers.
        """
        from scripts import publish_temporal_images
        from scripts.publish_platform_images import image_version
        from scripts.publish_temporal_images import _pushed_digest

        repository = self._repository(spec.name)
        if spec in publish_temporal_images.IMAGES:
            tags = [publish_temporal_images.image_tag(spec, root, self.arch)]
        else:
            tag = f"{image_version(spec, root)}-{content_hash(spec, root)}-{self.arch}"
            tags = [tag, f"{RELEASE_TAG_PREFIX}{tag}"]
        for tag in tags:
            digest = _pushed_digest(self.ecr, repository, tag)
            if digest:
                return f"{self.registry}/{repository}@{digest}"
        return ""

    def signed(self, reference: str) -> bool:
        """Return whether a signature of the platform's signing profile targets the reference."""
        import httpx
        from services.integration.oci_referrers import signed_by

        factory = self.registry_client or (
            lambda: httpx.Client(timeout=REGISTRY_TIMEOUT_SECONDS, follow_redirects=True)
        )
        with factory() as client:
            return signed_by(reference, self.profile, self.token, client)


def reuse_enabled(root: Path = REPO_ROOT) -> tuple[bool, str]:
    """Return whether the workstation's preset reuses published images, and why not."""
    from services.integration.credentials import ConfigError
    from services.integration.image_policy import PUBLISHED_OR_LOCAL, load_policy

    try:
        policy = load_policy(root=root)
    except ConfigError as exc:
        return False, f"the image policy cannot be read ({exc})"
    if policy.low_churn_source != PUBLISHED_OR_LOCAL:
        return False, f"the image policy's low-churn source is {policy.low_churn_source}"
    return True, ""


def platform_profile(root: Path = REPO_ROOT) -> str:
    """Return the platform signing profile a reused image must be signed with, or an empty string.

    It is the image policy's signatures.platform_profile, else IMAGE_SIGNING_PROFILE_ARN.
    """
    from services.integration.credentials import ConfigError
    from services.integration.image_policy import load_policy

    try:
        configured = load_policy(root=root).signatures.platform_profile
    except ConfigError:
        configured = ""
    return configured or os.environ.get("IMAGE_SIGNING_PROFILE_ARN", "")


def open_source(
    arch: str, profile: str, session_factory: Callable[..., Any] | None = None
) -> tuple[Source | None, str]:
    """Return the ECR source, or None and why it cannot be read."""
    from botocore.exceptions import BotoCoreError, ClientError

    from scripts.config import get_settings

    if session_factory is None:
        import boto3

        session_factory = boto3.Session
    settings = get_settings()
    try:
        session = session_factory(region_name=settings.aws_region)
        account = session.client("sts").get_caller_identity()["Account"]
        ecr = session.client("ecr")
        registry = f"{account}.dkr.ecr.{settings.aws_region}.amazonaws.com"
        token = ecr.get_authorization_token()["authorizationData"][0]["authorizationToken"]
    except (BotoCoreError, ClientError) as exc:
        return None, f"no AWS session can read the platform ECR ({exc})"
    return Source(ecr=ecr, registry=registry, arch=arch, profile=profile, token=token), ""


def pull_as(reference: str, image: str, arch: str, auth: RegistryAuth | None = None) -> None:
    """Pull a published reference for the architecture and tag it as the local image."""
    from scripts.publish_platform_images import PLATFORMS

    with Docker(timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS) as docker:
        docker.pull(reference, PLATFORMS[arch], auth)
        docker.tag(reference, image)


def reuse_source(
    arch: str, log: str, session_factory: Callable[..., Any] | None = None
) -> Source | None:
    """Return the ECR source the preset reuses, or None after printing why none is used."""
    enabled, reason = reuse_enabled()
    source = None
    profile = platform_profile() if enabled else ""
    if enabled and not profile:
        enabled = False
        reason = (
            "image_policy.yaml names no signatures.platform_profile and IMAGE_SIGNING_PROFILE_ARN "
            "is not set, so the signature of a published image cannot be checked"
        )
    if enabled:
        source, reason = open_source(arch, profile, session_factory)
    if source is None:
        print(f"{log} the published images are not used, because {reason}")
    return source


def reuse(
    images: Mapping[str, tuple[Any, str]],
    source: Source | None,
    root: Path = REPO_ROOT,
) -> set[str]:
    """Pull each (spec, local image) ECR holds and the platform signed, returning the keys reused.

    A lookup, signature check, or pull that fails leaves its image to the local build with one
    printed line. The content hashes come from a build context of `root`, as the publisher's do.
    """
    reused: set[str] = set()
    if source is None or not images:
        return reused
    with build_context(root) as context:
        for key, (spec, image) in images.items():
            if _reused(source, spec, image, context):
                reused.add(key)
    return reused


def _reused(source: Source, spec: Any, image: str, context: Path) -> bool:
    """Pull the published image of `spec` as `image` when ECR holds a platform-signed one."""
    import httpx
    from botocore.exceptions import BotoCoreError, ClientError
    from services.integration.oci_referrers import ProvenanceError

    try:
        reference = source.published(spec, context)
        if not reference:
            print(f"{LOG} {spec.name}: no published tag carries these sources, so it builds")
            return False
        if not source.signed(reference):
            print(
                f"{LOG} {spec.name}: no signature of {source.profile} targets {reference}, "
                "so it builds"
            )
            return False
        pull_as(reference, image, source.arch, ecr_auth(source.ecr, source.registry))
    except (BotoCoreError, ClientError, ProvenanceError, httpx.HTTPError, DockerError) as exc:
        print(f"{LOG} {spec.name}: the published image could not be pulled ({exc}), so it builds")
        return False
    print(f"{LOG} {spec.name}: pulled {reference} as {image}")
    return True


def compose_build(
    compose: str,
    build_id: str,
    arch: str,
    run: Runner | None = None,
    session_factory: Callable[..., Any] | None = None,
) -> list[str]:
    """Pull the published compose images, then build the services none was pulled for.

    Every service left to build passes the capacity check before the first build starts, and a
    service pulled or reused from a local build is never checked. Returns the services the build
    was given.
    """
    run = run or process.run
    command = shlex.split(compose)
    config = json.loads(
        run(
            [*command, "config", "--format", "json"],
            timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    services = config.get("services") or {}
    buildable = [name for name, service in services.items() if "build" in service]
    specs = {**COMPOSE_IMAGES, **_temporal_specs()}
    images = {
        name: (specs[name], services[name].get("image") or f"{config['name']}-{name}")
        for name in buildable
        if name in specs
    }
    source = reuse_source(arch, LOG, session_factory) if images else None
    reused = reuse(images, source)
    remaining = [name for name in buildable if name not in reused]
    built_here = _source_tags({name: images[name] for name in remaining if name in images})
    remaining = [name for name in remaining if not _retag_local(name, built_here)]
    for name in remaining:
        if name in images:
            spec = images[name][0]
            dockerfile = (REPO_ROOT / spec.dockerfile).read_text(encoding="utf-8")
            build_capacity.refuse_unless_fits(
                spec.name,
                lambda: os.environ.get("AL2023_IMAGE", ""),
                build_capacity.dockerfile_digest(dockerfile),
                image_mode(REPO_ROOT, spec.name),
                arch,
            )
    exclusive = [name for name in remaining if name in build_capacity.EXCLUSIVE]
    alongside = [name for name in remaining if name not in exclusive]
    for batch in filter(None, [alongside, *([name] for name in exclusive)]):
        # BuildKit's default provenance attestation records the build time, so a rebuild of an
        # unchanged image is a new image index under the containerd image store, and `up` would
        # recreate Temporal and the other built services under the running workers. The compose
        # file's `provenance` key does not reach the builder, so the flag goes on the command.
        run(
            [
                *command,
                "build",
                "--provenance=false",
                "--build-arg",
                f"AGENT_BUILD_ID={build_id}",
                *batch,
            ],
            timeout=process.LONG_COMMAND_TIMEOUT_SECONDS,
            check=True,
        )
        for name in batch:
            if name in built_here:
                image, marker = built_here[name]
                with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
                    docker.tag(image, marker)
    return remaining


def _temporal_specs() -> dict[str, Any]:
    from scripts.publish_temporal_images import IMAGES

    by_name = {spec.name: spec for spec in IMAGES}
    return {service: by_name[name] for service, name in TEMPORAL_COMPOSE_IMAGES.items()}


def _source_tags(images: Mapping[str, tuple[Any, str]]) -> dict[str, tuple[str, str]]:
    """Map each exclusive service to its image and the tag naming the sources it was built from."""
    exclusive = {name: entry for name, entry in images.items() if name in build_capacity.EXCLUSIVE}
    if not exclusive:
        return {}
    tags = {}
    with build_context(REPO_ROOT) as context:
        for name, (spec, image) in exclusive.items():
            repository = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
            tags[name] = (image, f"{repository}:sources-{content_hash(spec, context)}")
    return tags


def _retag_local(name: str, built_here: Mapping[str, tuple[str, str]]) -> bool:
    """Point the service's image at a local build of the same sources, when one exists."""
    if name not in built_here:
        return False
    image, marker = built_here[name]
    with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
        if docker.image(marker) is None:
            return False
        docker.tag(marker, image)
    print(f"{LOG} {name}: reuses {marker}, built here from these sources")
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument(
        "--compose", required=True, help="The docker compose command with its files."
    )
    parser.add_argument("--build-id", required=True, help="The AGENT_BUILD_ID the build receives.")
    args = parser.parse_args(argv)
    from scripts.k8s_cluster import local_arch

    try:
        compose_build(args.compose, args.build_id, local_arch())
    except build_capacity.CapacityError as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
