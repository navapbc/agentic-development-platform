"""Sign images and artifacts with notation and the AWS Signer plugin inside the builder image.

The builder image carries notation and the plugin, so the host needs neither. A signature counts
as present only when it comes from the profile signing now, so a second profile can sign an
image another profile already signed. The publish error type, the platforms, and the catalog
come from `scripts.publish_platform_images`, which imports this module.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path

from services import process
from services.integration.oci_referrers import SIGNING_PROFILE_VERSION

from scripts.docker_api import Completed, Docker, DockerError, Mount, ecr_auth

SIGNER_PLUGIN = "com.amazonaws.signer.notation.plugin"
# The status docker run exits with when the daemon cannot start the container.
DAEMON_REFUSED = 125


class Signer:
    """Sign catalog images with notation and the AWS Signer plugin inside the builder image."""

    # `run` is accepted and unused because scripts.publish_jumphost_image passes it positionally.
    def __init__(self, session, ecr, registry: str, profile_arn: str, arch: str, run=None) -> None:
        self.session = session
        self.ecr = ecr
        self.registry = registry
        self.profile_arn = profile_arn
        self.arch = arch

    def _notation(self, builder: str, workdir: Path, *args: str) -> Completed:
        from scripts.publish_platform_images import PLATFORMS

        credentials = self.session.get_credentials().get_frozen_credentials()
        environment = {
            "AWS_ACCESS_KEY_ID": credentials.access_key,
            "AWS_SECRET_ACCESS_KEY": credentials.secret_key,
            "AWS_SESSION_TOKEN": credentials.token or "",
            "AWS_REGION": self.session.region_name,
            "AWS_USE_FIPS_ENDPOINT": "false",
            "DOCKER_CONFIG": "/auth",
        }
        platform = PLATFORMS[self.arch]
        try:
            with Docker(timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS) as docker:
                if docker.image(builder) is None:
                    docker.pull(builder, platform, ecr_auth(self.ecr, builder.split("/", 1)[0]))
                return docker.run(
                    builder,
                    args,
                    entrypoint=["notation"],
                    env=environment,
                    mounts=[Mount(str(workdir / "auth"), "/auth", read_only=True)],
                    platform=platform,
                    pull=False,
                )
        except DockerError as exc:
            return Completed(DAEMON_REFUSED, "", str(exc))

    @contextmanager
    def _workdir(self) -> Iterator[Path]:
        """Yield a directory holding the registry credentials notation reads."""
        from services.orchestration.gates.registry_auth import ecr_token
        from services.orchestration.gates.registry_mirrors import auth_document

        account, region = self.registry.split(".", 1)[0], self.session.region_name
        with tempfile.TemporaryDirectory(prefix="notation-") as directory:
            workdir = Path(directory)
            (workdir / "auth").mkdir(mode=0o700)
            config = workdir / "auth" / "config.json"
            config.write_text(auth_document({self.registry: ecr_token(account, region)}))
            config.chmod(0o644)
            yield workdir

    def _carries_signature(self, builder: str, workdir: Path, reference: str) -> bool:
        from scripts.publish_platform_images import PublishError

        inspected = self._notation(builder, workdir, "inspect", "--output", "json", reference)
        if inspected.exit_code != 0:
            raise PublishError(f"notation could not inspect {reference}: {inspected.stderr}")
        signatures = json.loads(inspected.stdout).get("Signatures") or []
        return any(
            (signature.get("signedAttributes") or {})
            .get(SIGNING_PROFILE_VERSION, "")
            .startswith(f"{self.profile_arn}/")
            for signature in signatures
        )

    def signed(self, reference: str, builder: str) -> bool:
        """Return whether the reference carries a notation signature from the signing profile."""
        with self._workdir() as workdir:
            return self._carries_signature(builder, workdir, reference)

    def sign(
        self, references: list[str], builder: str, catalog: Collection[str] | None = None
    ) -> list[str]:
        """Sign each catalog reference the profile has not signed, returning those it signed.

        A reference is an image or an artifact digest reference in a catalog repository, and
        catalog defaults to the platform's SIGNED_IMAGES.
        """
        from scripts.publish_platform_images import LOG, SIGNED_IMAGES, image_name

        catalog = SIGNED_IMAGES if catalog is None else catalog
        signed = []
        with self._workdir() as workdir:
            for reference in references:
                if image_name(reference) not in catalog:
                    continue
                if self._carries_signature(builder, workdir, reference):
                    print(f"{LOG} {reference} is already signed")
                    continue
                print(f"{LOG} signing {reference}")
                result = self._notation(
                    builder,
                    workdir,
                    "sign",
                    # By default notation also pushes a sha256-<digest> referrers tag, which an
                    # IMMUTABLE repository refuses to replace when a second signature is added.
                    "--force-referrers-tag=false",
                    "--plugin",
                    SIGNER_PLUGIN,
                    "--id",
                    self.profile_arn,
                    reference,
                )
                if result.exit_code != 0:
                    from scripts.publish_platform_images import PublishError

                    raise PublishError(f"notation could not sign {reference}: {result.stderr}")
                signed.append(reference)
        return signed


def signing_profile(explicit: str) -> str:
    """Return the profile to sign with, from the flag, IMAGE_SIGNING_PROFILE_ARN, or the root."""
    from scripts.temporal_certs import COMPOSITION_ROOT

    if explicit or os.environ.get("IMAGE_SIGNING_PROFILE_ARN"):
        return explicit or os.environ["IMAGE_SIGNING_PROFILE_ARN"]
    try:
        result = process.run(
            [
                "terraform",
                f"-chdir={COMPOSITION_ROOT}",
                "output",
                "-json",
                "image_signing_profile_arn",
            ],
            timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return ""
    if result.returncode != 0:
        return ""
    return json.loads(result.stdout or "null") or ""
