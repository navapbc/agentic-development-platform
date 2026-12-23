"""Resolve a run's tagged images to digests when it starts, and read back the digests it recorded.

Where the image policy allows tags, the run's first activity resolves each tagged image the
effective config names and records the digests in the run's manifest, and a Redo records the
digests of the bundle it adopts with its new pin epoch. The worker binds the digests of an
activity's pin epoch, and every path that builds a pod reads its images through `recorded`, so a
run pulls the digests it recorded for its whole life however its tags move.

A tag on an ECR host resolves through the ECR API under the worker's credentials. A tag on any
other registry resolves through the OCI distribution API with an anonymous token over HTTPS, which
the workstation registry serves with a certificate of the local CA.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any

import httpx

from services.integration.image_policy import (
    DIGEST,
    DIGEST_PATTERN,
    DOCKER_HUB,
    ImageReference,
    configured_images,
    load_policy,
    parse_reference,
)

ECR_HOST = re.compile(
    r"^(?P<account>\d{12})\.dkr\.ecr(?:-fips)?\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?P<cn>\.cn)?$"
)
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = (OCI_INDEX, "application/vnd.docker.distribution.manifest.list.v2+json")
MANIFEST_TYPES = (*INDEX_TYPES, OCI_MANIFEST, DOCKER_MANIFEST)
_API_HOSTS = {DOCKER_HUB: "registry-1.docker.io"}
_DEFAULT_TAG = "latest"
_CHALLENGE_FIELD = re.compile(r'(\w+)="([^"]*)"')
# Each attempt of the run's first activity has 30 seconds, and a public registry takes up to three
# requests per tag.
_TIMEOUT_SECONDS = 8.0
# boto3 creates clients from its default session, which is not safe to use from several threads.
_ECR_CLIENT_LOCK = threading.Lock()

_recorded_digests: ContextVar[Mapping[str, str]] = ContextVar(
    "recorded_image_digests", default=MappingProxyType({})
)


class ImageResolutionError(RuntimeError):
    """A tag did not resolve to a digest, which a later attempt may."""


def recorded(reference: str) -> str:
    """Return the digest reference the run recorded for a configured image, or the reference.

    A reference that carries its digest, and any image of a run that recorded no digests, stay as
    configured.
    """
    return _recorded_digests.get().get(reference, reference)


@contextlib.contextmanager
def bound_digests(digests: Mapping[str, str]) -> Iterator[None]:
    token = _recorded_digests.set(MappingProxyType(dict(digests)))
    try:
        yield
    finally:
        _recorded_digests.reset(token)


def run_images(settings: Any) -> list[str]:
    """Return every image reference a run's pods may pull, as the effective config names it."""
    from services.orchestration.gates.engine_source import load_gate_engine_configs

    images = [*configured_images(settings).values(), settings.osv_scanner_image]
    images += [
        engine.image
        for engine in load_gate_engine_configs(settings)
        if engine.enabled and engine.image
    ]
    return list(dict.fromkeys(image for image in images if image))


async def run_image_digests(settings: Any = None) -> dict[str, str]:
    """Resolve each tagged image a run may pull, or none where the policy requires digests."""
    from scripts.config import get_settings

    tagged = [image for image in run_images(settings or get_settings()) if "@" not in image]
    if not tagged or load_policy().references == DIGEST:
        return {}
    return await resolve_digests(tagged)


async def resolve_digests(references: Iterable[str]) -> dict[str, str]:
    """Map each tagged reference to itself pinned to the digest its tag names now."""
    tagged = [reference for reference in dict.fromkeys(references) if "@" not in reference]
    if not tagged:
        return {}
    async with _http_client() as client:
        digests = await asyncio.gather(*(_resolve(reference, client) for reference in tagged))
    return {
        reference: f"{reference}@{digest}"
        for reference, digest in zip(tagged, digests, strict=True)
    }


async def _resolve(text: str, client: httpx.AsyncClient) -> str:
    try:
        reference = parse_reference(text)
        ecr = ECR_HOST.match(reference.registry)
        if ecr is None:
            digest = await _distribution_digest(reference, client)
        else:
            digest = await asyncio.to_thread(_ecr_digest, reference, ecr)
    except Exception as exc:
        raise ImageResolutionError(
            f"could not resolve the tag of the image {text} to a digest: {exc}"
        ) from exc
    if not DIGEST_PATTERN.match(digest):
        raise ImageResolutionError(
            f"the registry of the image {text} answered {digest!r}, which is not a sha256 digest"
        )
    return digest


def _ecr_client(region: str) -> Any:
    import boto3
    from botocore.config import Config

    config = Config(
        connect_timeout=_TIMEOUT_SECONDS,
        read_timeout=_TIMEOUT_SECONDS,
        retries={"max_attempts": 1, "mode": "standard"},
    )
    return boto3.client("ecr", region_name=region, config=config)


def _ecr_digest(reference: ImageReference, ecr: re.Match[str]) -> str:
    tag = reference.tag or _DEFAULT_TAG
    with _ECR_CLIENT_LOCK:
        client = _ecr_client(ecr["region"])
    response = client.describe_images(
        registryId=ecr["account"],
        repositoryName=reference.repository,
        imageIds=[{"imageTag": tag}],
    )
    details = response.get("imageDetails") or []
    if not details:
        raise LookupError(f"ECR holds no image tagged {tag} in {reference.repository}")
    return str(details[0].get("imageDigest") or "")


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=True)


async def _distribution_digest(reference: ImageReference, client: httpx.AsyncClient) -> str:
    host = _API_HOSTS.get(reference.registry, reference.registry)
    url = f"https://{host}/v2/{reference.repository}/manifests/{reference.tag or _DEFAULT_TAG}"
    headers = {"Accept": ", ".join(MANIFEST_TYPES)}
    response = await client.head(url, headers=headers)
    if response.status_code == httpx.codes.UNAUTHORIZED:
        token = await _anonymous_token(client, response, reference)
        response = await client.head(url, headers={**headers, "Authorization": f"Bearer {token}"})
    response.raise_for_status()
    digest = response.headers.get("Docker-Content-Digest", "")
    if not digest:
        raise LookupError(f"{url} answered without a Docker-Content-Digest header")
    return digest


async def _anonymous_token(
    client: httpx.AsyncClient, challenged: httpx.Response, reference: ImageReference
) -> str:
    scheme, _, parameters = challenged.headers.get("WWW-Authenticate", "").partition(" ")
    fields = dict(_CHALLENGE_FIELD.findall(parameters))
    realm = fields.pop("realm", "")
    if scheme.lower() != "bearer" or not realm:
        raise PermissionError(f"{reference.registry} offers no anonymous token for pulls")
    fields.setdefault("scope", f"repository:{reference.repository}:pull")
    response = await client.get(realm, params=fields)
    response.raise_for_status()
    body = response.json()
    return str(body.get("token") or body.get("access_token") or "")
