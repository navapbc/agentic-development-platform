"""Build, attach, and list the in-toto SLSA provenance statement of an image in ECR.

The statement's subject is the single-architecture image manifest digest a pod pulls, and its
predicate records the GitHub Actions identity from the OIDC token the signing role was assumed
with, so the statement names what the role's IAM trust checked. The statement is pushed as an
OCI 1.1 artifact whose `subject` is the image, by digest and with no tag, through the OCI
distribution API and an ECR authorization token. The artifact digest is then signed with
notation, as `scripts.image_signing.Signer` does for images.

Run as a module, it attaches a statement to each image `--images` lists and signs each statement
with the signing profile, for the sign-provenance workflow after it assumed the signing role with
the token in `--token-file`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from services.integration.image_resolution import DOCKER_MANIFEST, OCI_MANIFEST
from services.integration.oci_referrers import (
    IN_TOTO,
    ProvenanceError,
    checked,
    split_reference,
)

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
SLSA_PROVENANCE = "https://slsa.dev/provenance/v1"
GITHUB_WORKFLOW_BUILD = "https://actions.github.io/buildtypes/workflow/v1"
OCI_EMPTY = "application/vnd.oci.empty.v1+json"
EMPTY_CONFIG = b"{}"
REQUIRED_CLAIMS = (
    "job_workflow_ref",
    "workflow_ref",
    "repository",
    "repository_id",
    "ref",
    "sha",
    "runner_environment",
)
_MANIFEST_TYPES = (OCI_MANIFEST, DOCKER_MANIFEST)
_TIMEOUT_SECONDS = 60


def token_claims(token: str) -> dict[str, Any]:
    """Return the payload claims of a JWT.

    The signature is not checked, because STS validated the token when the role was assumed with it.
    """
    payload = token.strip().split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def statement(image: str, claims: Mapping[str, Any], server_url: str) -> dict[str, Any]:
    """Return the in-toto statement for `image` built from the GitHub OIDC token `claims`.

    `server_url` is the GitHub server the workflow ran on, such as `https://github.com` or a
    GitHub Enterprise host, since the token names repositories and workflows without it.
    """
    missing = [claim for claim in REQUIRED_CLAIMS if not claims.get(claim)]
    if missing:
        raise ProvenanceError(f"the OIDC token carries no {', '.join(missing)} claim")
    host, repository, digest = split_reference(image)
    server = server_url.rstrip("/")
    caller_workflow, _, caller_ref = str(claims["workflow_ref"]).partition("@")
    workflow_path = caller_workflow.removeprefix(f"{claims['repository']}/")
    source = f"{server}/{claims['repository']}"
    return {
        "_type": STATEMENT_TYPE,
        "subject": [
            {"name": f"{host}/{repository}", "digest": {"sha256": digest.removeprefix("sha256:")}}
        ],
        "predicateType": SLSA_PROVENANCE,
        "predicate": {
            "buildDefinition": {
                "buildType": GITHUB_WORKFLOW_BUILD,
                "externalParameters": {
                    "workflow": {"ref": caller_ref, "repository": source, "path": workflow_path}
                },
                "internalParameters": {
                    "github": {
                        "repository_id": str(claims["repository_id"]),
                        "runner_environment": claims["runner_environment"],
                        "workflow_ref": claims["workflow_ref"],
                        "job_workflow_ref": claims["job_workflow_ref"],
                    }
                },
                "resolvedDependencies": [
                    {
                        "uri": f"git+{source}@{claims['ref']}",
                        "digest": {"gitCommit": claims["sha"]},
                    }
                ],
            },
            "runDetails": {"builder": {"id": f"{server}/{claims['job_workflow_ref']}"}},
        },
    }


def _canonical(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _upload(
    client: httpx.Client, base: str, headers: dict[str, str], data: bytes, media_type: str
) -> dict[str, Any]:
    digest = _digest(data)
    started = checked(
        client.post(f"{base}/blobs/uploads/", headers=headers), f"an upload of {digest}"
    )
    location = urljoin(f"{base}/", started.headers["Location"])
    checked(
        client.put(
            location,
            params={"digest": digest},
            content=data,
            headers={**headers, "Content-Type": "application/octet-stream"},
        ),
        f"the blob {digest}",
    )
    return {"mediaType": media_type, "digest": digest, "size": len(data)}


def attach(image: str, document: Mapping[str, Any], token: str, client: httpx.Client) -> str:
    """Push `document` as an artifact whose subject is `image`, returning its digest reference.

    `token` is the base64 ECR authorization token for the image's registry.
    """
    host, repository, digest = split_reference(image)
    base = f"https://{host}/v2/{repository}"
    headers = {"Authorization": f"Basic {token}"}
    subject = checked(
        client.get(
            f"{base}/manifests/{digest}",
            headers={**headers, "Accept": ", ".join(_MANIFEST_TYPES)},
        ),
        f"a read of {image}",
    )
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "artifactType": IN_TOTO,
        "config": _upload(client, base, headers, EMPTY_CONFIG, OCI_EMPTY),
        "layers": [_upload(client, base, headers, _canonical(document), IN_TOTO)],
        "subject": {
            "mediaType": subject.headers["Content-Type"].split(";", 1)[0],
            "digest": digest,
            "size": len(subject.content),
        },
    }
    body = _canonical(manifest)
    artifact = _digest(body)
    checked(
        client.put(
            f"{base}/manifests/{artifact}",
            content=body,
            headers={**headers, "Content-Type": OCI_MANIFEST},
        ),
        f"the provenance artifact {artifact}",
    )
    return f"{host}/{repository}@{artifact}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--token-file", type=Path, required=True, help="The OIDC token the role was assumed with."
    )
    parser.add_argument(
        "--images",
        required=True,
        help="JSON array of the image references, as registry/repository:tag@digest, to attest.",
    )
    parser.add_argument("--signing-profile", required=True, help="AWS Signer profile ARN.")
    parser.add_argument("--region", required=True, help="Region of the registry and the profile.")
    parser.add_argument("--arch", default="arm64", help="Architecture of the builder image.")
    parser.add_argument(
        "--builder",
        default="",
        help="Image that runs notation. Defaults to the buildah image among --images.",
    )
    parser.add_argument(
        "--server-url",
        default=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
        help="The GitHub server the workflow ran on. Defaults to GITHUB_SERVER_URL.",
    )
    args = parser.parse_args(argv)

    import boto3
    from services.orchestration.gates.registry_auth import ecr_token

    from scripts.image_signing import Signer
    from scripts.publish_platform_images import BUILDAH, PublishError, image_name
    from scripts.publish_temporal_images import _docker_login

    images = json.loads(args.images)
    if not images:
        print("[provenance] the calling run pushed no image, so no provenance is signed")
        return 1
    builder = args.builder or next((i for i in images if image_name(i) == BUILDAH.name), "")
    if not builder:
        print("[provenance] --images holds no buildah image, so pass --builder")
        return 1
    claims = token_claims(args.token_file.read_text(encoding="utf-8"))
    session = boto3.Session(region_name=args.region)
    ecr = session.client("ecr")
    registries = sorted({split_reference(image)[0] for image in images})
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, follow_redirects=True) as client:
            for registry in registries:
                token = ecr_token(registry.split(".", 1)[0], args.region)
                artifacts = []
                for image in (i for i in images if split_reference(i)[0] == registry):
                    artifacts.append(
                        attach(image, statement(image, claims, args.server_url), token, client)
                    )
                    print(f"[provenance] attached {artifacts[-1]} to {image}")
                _docker_login(ecr, registry)
                catalog = {image_name(artifact) for artifact in artifacts}
                Signer(session, ecr, registry, args.signing_profile, args.arch).sign(
                    artifacts, builder, catalog
                )
    except (ProvenanceError, PublishError) as exc:
        print(f"[provenance] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
