"""Build the hardened Amazon Linux 2023 base and scan images against the CIS benchmark.

docker/al2023/base.Dockerfile applies the CIS Amazon Linux 2023 Level 2 Server remediation to the
pinned minimal image. The base is built into the local image store once per content hash of its
inputs, after its own scan passes, and every Dockerfile that starts FROM ${AL2023_IMAGE:?...}
receives it as that build argument. Those Dockerfiles declare the argument with no default and
expand it with the required form, so a build without the base fails at its first FROM with the
argument's name, and BuildKit's InvalidDefaultArgInFrom check finds no empty base name. The base
writes the pinned release to dnf's releasever variable, so every dnf call in an image built on it
resolves packages from that release.

docker/go-components.Dockerfile builds the third-party Go commands once, on the base, into an image
of static binaries tagged by the Go pins alone, so a base change reuses it. Every Dockerfile that
names ${GO_COMPONENTS_IMAGE:?...} receives it as that build argument and copies the commands it
needs.

A scan mounts the image's root file system into the OpenSCAP stage of the same Dockerfile, so the
scanner never enters the image, and writes the ARF results, the HTML report, the per-rule results,
and the blocking rules to the evidence directory. It also checks the PATH in the image's
configuration, which the benchmark's root_path_no_dot rule cannot read offline.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from services import process

from scripts.build_id import release_version
from scripts.docker_api import Docker, DockerError, ecr_auth
from scripts.publish_temporal_images import (
    BUILD_TIMEOUT_SECONDS,
    GO_COMPONENTS_FILES,
    HARDENED_BASE_FILES,
    PLATFORMS,
    ImageSpec,
    _pushed_digest,
    base_root,
    build_command,
    content_hash,
    names_build_arg,
)

BASE_ARG = "AL2023_IMAGE"
BASE_DOCKERFILE, *_inputs = HARDENED_BASE_FILES
BASE_INPUTS = tuple(_inputs)
BASE = ImageSpec("al2023-base", BASE_DOCKERFILE, BASE_INPUTS, target="base")
SCANNER = ImageSpec("al2023-openscap", BASE_DOCKERFILE, BASE_INPUTS, target="openscap")
GO_COMPONENTS_ARG = "GO_COMPONENTS_IMAGE"
GO_BUILDER_ARG = "GO_BUILDER_IMAGE"
GO_COMPONENTS = ImageSpec("go-components", GO_COMPONENTS_FILES[0], GO_COMPONENTS_FILES[1:])
SHARED = (BASE, SCANNER, GO_COMPONENTS)
LOCAL_PREFIX = "agentic-dev-platform-"
LOG = "[al2023-base]"


def uses_base(dockerfile: str) -> bool:
    return names_build_arg(dockerfile, BASE_ARG)


def uses_go_components(dockerfile: str) -> bool:
    return names_build_arg(dockerfile, GO_COMPONENTS_ARG)


def path_problems(path: str) -> list[str]:
    """Return why a PATH value holds an empty or relative entry, the root_path_no_dot rule."""
    return [
        f"PATH entry {entry!r} is {'empty' if not entry else 'relative'}"
        for entry in path.split(":")
        if not entry.startswith("/")
    ]


class Base:
    """The hardened base and the OpenSCAP scanner of one build context and architecture."""

    def __init__(
        self, arch: str, run=None, evidence: Path | None = None, record_base: bool = True
    ) -> None:
        self.arch = arch
        self.run = run or process.run
        self.evidence = evidence
        self.record_base = record_base
        self._base: str | None = None
        self._go_components: str | None = None

    def _local(self, spec: ImageSpec, context: Path) -> str:
        tag = f"{release_version()}-{content_hash(spec, context)}-{self.arch}"
        return f"{LOCAL_PREFIX}{spec.name}:{tag}"

    def _present(self, image: str) -> bool:
        with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
            return docker.image(image) is not None

    def _load(
        self, spec: ImageSpec, context: Path, build_args: dict[str, str] | None = None
    ) -> str:
        image = self._local(spec, context)
        if not self._present(image):
            print(f"{LOG} building {image} for {PLATFORMS[self.arch]}")
            self.run(
                build_command(spec, context, image, self.arch, build_args, output="--load"),
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )
        return image

    def reference(self, context: Path) -> str:
        """Return the local base image, scanning and building it first when it is absent.

        With an evidence directory the scan runs every time, from the build cache when nothing
        changed, so each publish records the base's results.
        """
        context = base_root(context)
        if self._base is None:
            image = self._local(BASE, context)
            if (self.evidence is not None and self.record_base) or not self._present(image):
                self._verify(context)
            self._base = self._load(BASE, context)
        return self._base

    def go_components(self, context: Path) -> str:
        """Return the local Go components image, building it on the base when it is absent."""
        context = base_root(context)
        if self._go_components is None:
            image = self._local(GO_COMPONENTS, context)
            arguments = None if self._present(image) else {GO_BUILDER_ARG: self.reference(context)}
            self._go_components = self._load(GO_COMPONENTS, context, arguments)
        return self._go_components

    def _evidence_dir(self, name: str) -> Path | None:
        if self.evidence is None:
            return None
        directory = self.evidence / name
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _verify(self, context: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="al2023-base-evidence-") as directory:
            destination = self._evidence_dir(BASE.name) or Path(directory)
            print(f"{LOG} scanning the base against the CIS benchmark")
            self.run(
                [
                    "docker",
                    "buildx",
                    "build",
                    "--platform",
                    PLATFORMS[self.arch],
                    "--provenance=false",
                    "--file",
                    str(context / BASE_DOCKERFILE),
                    "--target",
                    "evidence",
                    "--output",
                    f"type=local,dest={destination}",
                    str(context),
                ],
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )

    def _shared(self, spec: ImageSpec, context: Path, registry: str, name_prefix: str) -> str:
        local = self._local(spec, context)
        return f"{registry}/{name_prefix}/{spec.name}:{local.split(':', 1)[1]}"

    def share(self, context: Path, ecr, registry: str, name_prefix: str) -> None:
        """Build, scan, and push the base, the scanner, and the Go components for parallel jobs.

        Each is a build tool rather than a platform image, so each is tagged with the content
        hash of its own inputs, and a tag the repository already holds is not pushed again.
        """
        context = base_root(context)
        self.reference(context)
        self._load(SCANNER, context)
        self.go_components(context)
        for spec in SHARED:
            shared = self._shared(spec, context, registry, name_prefix)
            repository, tag = shared.removeprefix(f"{registry}/").split(":", 1)
            if _pushed_digest(ecr, repository, tag):
                print(f"{LOG} {shared} is already pushed")
                continue
            with Docker(timeout=BUILD_TIMEOUT_SECONDS) as docker:
                docker.tag(self._local(spec, context), shared)
                print(f"{LOG} pushing {shared}")
                docker.push(shared, auth=ecr_auth(ecr, registry))

    def shared_references(self, context: Path, ecr, registry: str, name_prefix: str) -> list[str]:
        """Return the digest reference of each shared image `share` pushed, when pushed."""
        context = base_root(context)
        references = []
        for spec in SHARED:
            shared = self._shared(spec, context, registry, name_prefix)
            repository, tag = shared.removeprefix(f"{registry}/").split(":", 1)
            digest = _pushed_digest(ecr, repository, tag)
            if digest:
                references.append(f"{shared}@{digest}")
        return references

    def seed(self, context: Path, ecr, registry: str, name_prefix: str) -> None:
        """Pull the shared images another job pushed, under the local names a build uses."""
        context = base_root(context)
        auth = ecr_auth(ecr, registry)
        with Docker(timeout=BUILD_TIMEOUT_SECONDS) as docker:
            for spec in SHARED:
                shared = self._shared(spec, context, registry, name_prefix)
                docker.pull(shared, PLATFORMS[self.arch], auth)
                docker.tag(shared, self._local(spec, context))

    def build_args(self, context: Path, dockerfile: str) -> dict[str, str]:
        """Return the base and Go components build arguments the Dockerfile names."""
        arguments = {BASE_ARG: self.reference(context)} if uses_base(dockerfile) else {}
        if uses_go_components(dockerfile):
            arguments[GO_COMPONENTS_ARG] = self.go_components(context)
        return arguments

    def scan(self, context: Path, image: str, name: str) -> list[str]:
        """Scan a local image against the CIS benchmark, returning the blocking problems."""
        scanner = self._load(SCANNER, base_root(context))
        destination = self._evidence_dir(name)
        with tempfile.TemporaryDirectory(prefix="cis-scan-") as directory:
            output = destination or Path(directory) / "evidence"
            dockerfile = Path(directory) / "Dockerfile"
            dockerfile.write_text(
                f"FROM {scanner} AS scan\n"
                f"RUN --mount=from={image},target=/target,readwrite "
                "cis-scan /target /evidence || true\n"
                "FROM scratch\n"
                "COPY --from=scan /evidence /\n",
                encoding="utf-8",
            )
            self.run(
                [
                    "docker",
                    "buildx",
                    "build",
                    "--platform",
                    PLATFORMS[self.arch],
                    "--provenance=false",
                    "--file",
                    str(dockerfile),
                    "--output",
                    f"type=local,dest={output}",
                    directory,
                ],
                timeout=BUILD_TIMEOUT_SECONDS,
                check=True,
            )
            results = output / "results.tsv"
            if not results.is_file() or not results.read_text(encoding="utf-8").strip():
                return [f"{image}: the CIS scan reported no rule results"]
            blocking = [
                f"{image}: CIS rule {line.replace(chr(9), ' ')}"
                for line in (output / "blocking.tsv").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return blocking + [f"{image}: {problem}" for problem in self._path_problems(image)]

    def _path_problems(self, image: str) -> list[str]:
        with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as docker:
            inspected = docker.image(image)
        if inspected is None:
            raise DockerError(f"the local image store holds no {image}", 404)
        environment = (inspected.get("Config") or {}).get("Env") or []
        variables = dict(entry.split("=", 1) for entry in environment if "=" in entry)
        return path_problems(variables["PATH"]) if "PATH" in variables else []
