"""Build the catalog images, the gate pods' builder, and the scanners for the local cluster.

The kubelet pulls the sandbox images and the builder, so they load the way K8S_IMAGE_LOAD names,
the same as the platform image. Buildah pulls the checks and scanner images inside the gate pods,
so they are pushed to the local registry the gate engines use, which the host reaches as
`localhost:5001` and the pods as `host.docker.internal:5001`. The command writes
OPENHANDS_AGENT_SERVER_IMAGE, the agent-server-python-node image, SANDBOX_TLS_SIDECAR_IMAGE, the
TLS sidecar of every sandbox pod, GATE_ENGINE_BUILDER_IMAGE,
RUNTIME_IMAGES, which makes catalog:agent-server-jvm, catalog:agent-server-go, and the
catalog:checks-* images resolve, SEMGREP_IMAGE, TRIVY_IMAGE, and OSV_SCANNER_IMAGE into
config/local/platform.env, each reference pinned by its digest. Under the platform-development
preset, an image the platform ECR already holds for these sources is pulled in place of a build,
as `scripts.image_reuse` describes.
"""

from __future__ import annotations

import argparse
import json

from services import process

LOG = "[runtime-images]"
BUILDER = "agentic-dev-platform-buildah"
SEMGREP_IMAGE = "agentic-dev-platform-semgrep"
TRIVY_IMAGE = "agentic-dev-platform-trivy"
OSV_SCANNER_IMAGE = "agentic-dev-platform-osv-scanner"


def local_digest(image: str, settings) -> str:
    """Return the digest the cluster resolves `image` by.

    A registry load reads the digest the registry holds. Otherwise the cluster shares the image
    store, where an image's ID is the digest of its index.
    """
    from scripts.publish_platform_images import local_image_id, registry_digest

    if settings.k8s_image_load == "registry":
        return registry_digest(image)
    return local_image_id(image)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default="localhost:5001", help="Registry the host pushes to.")
    parser.add_argument(
        "--pull-registry",
        default="host.docker.internal:5001",
        help="The same registry as the gate pods address it.",
    )
    args = parser.parse_args(argv)

    from scripts.build_id import release_version
    from scripts.config import get_settings
    from scripts.docker_api import Docker
    from scripts.env_file import PLATFORM_ENV_FILE, set_values
    from scripts.gate_engine_images import pull_references
    from scripts.image_reuse import reuse, reuse_source
    from scripts.k8s_cluster import (
        REPO_ROOT,
        image_ref,
        load_images,
        local_arch,
        warm_shared_images,
    )
    from scripts.publish_platform_images import (
        AGENT_SERVER,
        BUILDAH,
        OSV_SCANNER,
        RUNTIME_IMAGES,
        SEMGREP,
        TLS_SIDECAR,
        TRIVY,
        build_context,
        build_locally,
        content_hash,
        push_locally,
        registry_digest,
    )

    settings = get_settings()
    arch = local_arch()
    kubelet_specs = {
        **{name: spec for name, spec in RUNTIME_IMAGES.items() if name.startswith("agent-server")},
        AGENT_SERVER.name: AGENT_SERVER,
        TLS_SIDECAR.name: TLS_SIDECAR,
        BUILDER: BUILDAH,
    }
    images = {
        name: image_ref(settings, name, f"{release_version()}-{content_hash(spec, REPO_ROOT)}")
        for name, spec in kubelet_specs.items()
    }
    source = reuse_source(arch, LOG)
    reused = reuse({name: (kubelet_specs[name], image) for name, image in images.items()}, source)
    build_locally(
        [(kubelet_specs[name], image, {}) for name, image in images.items() if name not in reused],
        arch,
    )
    load_images(settings, list(images.values()))
    if settings.k8s_image_load == "shared":
        warm_shared_images(settings, list(images.values()))
    pinned = {name: f"{image}@{local_digest(image, settings)}" for name, image in images.items()}

    buildah_specs = {
        **{name: spec for name, spec in RUNTIME_IMAGES.items() if name.startswith("checks-")},
        SEMGREP_IMAGE: SEMGREP,
        TRIVY_IMAGE: TRIVY,
        OSV_SCANNER_IMAGE: OSV_SCANNER,
    }
    version = release_version()
    local = {
        name: f"{args.registry}/{spec.name}:{version}-{content_hash(spec, REPO_ROOT)}-{arch}"
        for name, spec in buildah_specs.items()
    }
    copied = reuse({name: (buildah_specs[name], image) for name, image in local.items()}, source)
    pushed = {}
    with Docker(timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS) as docker:
        for name in copied:
            docker.push(local[name])
            pushed[name] = f"{local[name]}@{registry_digest(local[name])}"
    with build_context(REPO_ROOT) as context:
        pushed |= push_locally(
            {name: (spec, context) for name, spec in buildah_specs.items() if name not in copied},
            args.registry,
            arch,
        )
    pinned.update(pull_references(pushed, args.registry, args.pull_registry))

    builder = pinned.pop(BUILDER)
    agent_server = pinned.pop(AGENT_SERVER.name)
    tls_sidecar = pinned.pop(TLS_SIDECAR.name)
    semgrep = pinned.pop(SEMGREP_IMAGE)
    trivy = pinned.pop(TRIVY_IMAGE)
    osv_scanner = pinned.pop(OSV_SCANNER_IMAGE)
    values = {
        "RUNTIME_IMAGES": json.dumps(pinned, separators=(",", ":")),
        "OPENHANDS_AGENT_SERVER_IMAGE": agent_server,
        "SANDBOX_TLS_SIDECAR_IMAGE": tls_sidecar,
        "GATE_ENGINE_BUILDER_IMAGE": builder,
        "SEMGREP_IMAGE": semgrep,
        "TRIVY_IMAGE": trivy,
        "OSV_SCANNER_IMAGE": osv_scanner,
        "GATE_REGISTRY_TLS_VERIFY": "true",
    }
    set_values(values)
    for key, value in values.items():
        print(f"{LOG} wrote {key}={value} to {PLATFORM_ENV_FILE}")
    print(f"{LOG} run inv k8s-reload to roll the workers onto them")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
