"""Read the artifacts an OCI 1.1 registry holds for an image, its provenance and signatures.

The worker's image admission reads the in-toto artifacts to check an image's provenance, the
release workflow's `scripts/provenance.py` pushes them, and a workstation reload reads the
Notation signatures of the images it reuses, so all three share this module.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from urllib.parse import urljoin

import httpx

from services.integration.image_resolution import OCI_INDEX, OCI_MANIFEST

IN_TOTO = "application/vnd.in-toto+json"
NOTATION_SIGNATURE = "application/vnd.cncf.notary.signature"
JWS_ENVELOPE = "application/jose+json"
SIGNING_PROFILE_VERSION = "com.amazonaws.signer.signingProfileVersion"


class ProvenanceError(Exception):
    """The provenance statement cannot be built or the registry refused it."""


def split_reference(reference: str) -> tuple[str, str, str]:
    """Return the registry host, repository, and digest of a host/repository[:tag]@digest."""
    name, _, digest = reference.partition("@")
    host, _, repository = name.partition("/")
    last = repository.rsplit("/", 1)[-1]
    if ":" in last:
        repository = repository[: -len(last)] + last.split(":", 1)[0]
    return host, repository, digest


def checked(response: httpx.Response, action: str) -> httpx.Response:
    """Return the response, or raise ProvenanceError naming the action the registry refused."""
    if response.is_error:
        raise ProvenanceError(
            f"the registry refused {action}: {response.status_code} {response.text}"
        )
    return response


def referrers(
    image: str, token: str, client: httpx.Client, artifact_type: str = IN_TOTO
) -> list[dict[str, Any]]:
    """Return the descriptor of every artifact of artifact_type whose subject is `image`.

    Every page of the Referrers API is read, and descriptors of other artifact types are dropped
    because a registry may ignore the artifactType filter.
    """
    host, repository, digest = split_reference(image)
    headers = {"Authorization": f"Basic {token}", "Accept": OCI_INDEX}
    url: str | None = f"https://{host}/v2/{repository}/referrers/{digest}"
    params: dict[str, str] | None = {"artifactType": artifact_type}
    found: list[dict[str, Any]] = []
    while url:
        page = checked(client.get(url, params=params, headers=headers), f"the referrers of {image}")
        found += [
            descriptor
            for descriptor in page.json().get("manifests") or []
            if descriptor.get("artifactType") == artifact_type
        ]
        following = page.links.get("next", {}).get("url")
        url = urljoin(url, following) if following else None
        params = None
    return found


def _segment(encoded: str) -> dict[str, Any]:
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def signed_by(image: str, profile: str, token: str, client: httpx.Client) -> bool:
    """Return whether a Notation signature of the AWS Signer profile targets `image`.

    It reads each signature envelope's protected header and payload, after checking the envelope
    bytes against their digest, but checks neither the signature nor its certificate chain, which
    `notation verify` does. It therefore tells a reader who trusts every principal that may push to
    the repository whether a signing run signed the image.
    """
    host, repository, digest = split_reference(image)
    base = f"https://{host}/v2/{repository}"
    headers = {"Authorization": f"Basic {token}"}
    for descriptor in referrers(image, token, client, NOTATION_SIGNATURE):
        artifact = str(descriptor.get("digest") or "")
        manifest = checked(
            client.get(f"{base}/manifests/{artifact}", headers={**headers, "Accept": OCI_MANIFEST}),
            f"the signature {artifact} of {image}",
        )
        for layer in manifest.json().get("layers") or []:
            if layer.get("mediaType") != JWS_ENVELOPE:
                continue
            blob = checked(
                client.get(f"{base}/blobs/{layer['digest']}", headers=headers),
                f"the signature envelope of {artifact}",
            )
            if f"sha256:{hashlib.sha256(blob.content).hexdigest()}" != layer["digest"]:
                continue
            try:
                envelope = blob.json()
                header = _segment(envelope["protected"])
                payload = _segment(envelope["payload"])
            except KeyError, TypeError, ValueError:
                continue
            target = (payload.get("targetArtifact") or {}).get("digest")
            if target == digest and str(header.get(SIGNING_PROFILE_VERSION, "")).startswith(
                f"{profile}/"
            ):
                return True
    return False
