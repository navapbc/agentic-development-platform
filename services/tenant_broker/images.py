"""Image scan status and pull-through cache fills for the images a tenant's pods pull.

The broker admits an image reference under the platform's image policy for the caller's tenant
alone, so a tenant reads the scan of its own images, the catalog, and the caches, and never an
image under another tenant's prefix. The reference must carry a digest and name an ECR
repository, because Amazon Inspector scans only ECR.

A scan answers scanned with every active finding the platform's image_exceptions.yaml does not
accept, pending while Inspector has not completed a scan of the image for the node architecture,
or absent while ECR does not hold the image. The broker alone reads the platform exceptions, and
matches them against the scanned reference and, when its digest is the same, the reference the
caller's pod requested before a mirror rewrote it. The caller applies its severity threshold and
the accepted findings of its own tenant's exceptions.

A fill pulls a cache image's manifest through the registry API with the broker's ECR token,
which makes ECR import it into the pull-through cache.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from botocore.exceptions import ClientError

from services.integration.credentials import ConfigError
from services.integration.image_policy import (
    CACHE,
    AdmittedImage,
    FindingException,
    ImagePolicy,
    ImageReference,
    accepted,
    admit,
    parse_reference,
)
from services.integration.image_resolution import ECR_HOST, INDEX_TYPES, MANIFEST_TYPES

log = logging.getLogger(__name__)

SCANNED = "scanned"
PENDING = "pending"
ABSENT = "absent"
ARCHITECTURES = frozenset({"amd64", "arm64"})
FILL_TIMEOUT_SECONDS = 60.0

AwsClients = Callable[[str], Mapping[str, Any]]


class ImageRefused(Exception):
    def __init__(self, status: int, error: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.error = error
        self.reason = reason


@dataclass(frozen=True, order=True)
class Finding:
    id: str
    severity: str


@dataclass(frozen=True)
class ScanStatus:
    state: str
    digest: str = ""
    reason: str = ""
    findings: tuple[Finding, ...] = field(default=())

    def body(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "digest": self.digest,
            "reason": self.reason,
            "findings": [{"id": item.id, "severity": item.severity} for item in self.findings],
        }


@dataclass(frozen=True)
class _EcrImage:
    image: AdmittedImage
    account: str
    region: str
    partition: str


def load_platform_exceptions() -> tuple[FindingException, ...]:
    """Return the platform's image exceptions, each in scope, or none when the file is missing or
    unusable, so every finding it would have accepted blocks."""
    from scripts.config import get_settings

    from services.integration.image_exceptions import MissingExceptionsError, read_platform
    from services.integration.image_policy import load_policy

    try:
        return read_platform(get_settings(), policy=load_policy())[1]
    except MissingExceptionsError as exc:
        log.warning("%s, so the scan answers accept no platform finding", exc)
    except Exception as exc:  # noqa: BLE001
        log.error("the platform image exceptions are ignored, so they accept nothing: %s", exc)
    return ()


class TenantImages:
    def __init__(
        self,
        *,
        policy: Callable[[], ImagePolicy],
        platform_exceptions: Callable[[], Sequence[FindingException]],
        clients: AwsClients,
        registry_token: Callable[[str, str], str],
        registry: httpx.Client,
    ) -> None:
        self._policy = policy
        self._platform_exceptions = platform_exceptions
        self._clients = clients
        self._registry_token = registry_token
        self._registry = registry

    def scan(self, tenant: str, reference: str, arch: str, requested: str = "") -> ScanStatus:
        target = self._admitted(tenant, reference)
        resolved = target.image.resolved
        clients = self._clients(target.region)
        try:
            response = clients["ecr"].batch_get_image(
                registryId=target.account,
                repositoryName=resolved.repository,
                imageIds=[{"imageDigest": resolved.digest}],
                acceptedMediaTypes=list(MANIFEST_TYPES),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "RepositoryNotFoundException":
                raise
            response = {}
        if not response.get("images"):
            return ScanStatus(ABSENT, resolved.digest, f"ECR holds no image at {resolved.name}")
        found = response["images"][0]
        digest = resolved.digest
        if found.get("imageManifestMediaType") in INDEX_TYPES:
            digest = _platform_digest(json.loads(found["imageManifest"]), arch)
            if not digest:
                raise ImageRefused(
                    404, "no_platform_image", f"{reference} has no linux/{arch} image"
                )
        resource = (
            f"arn:{target.partition}:ecr:{target.region}:{target.account}:repository/"
            f"{resolved.repository}/{digest}"
        )
        inspector = clients["inspector2"]
        by_resource = {"resourceId": [{"comparison": "EQUALS", "value": resource}]}
        covered = inspector.list_coverage(filterCriteria=by_resource).get("coveredResources") or []
        status = (covered[0].get("scanStatus") or {}) if covered else {}
        if status.get("statusCode") != "ACTIVE" or status.get("reason") != "SUCCESSFUL":
            return ScanStatus(PENDING, digest, str(status.get("reason") or "no scan recorded"))
        findings = _active_findings(inspector, by_resource)
        return ScanStatus(SCANNED, digest, findings=self._unaccepted(findings, resolved, requested))

    def _unaccepted(
        self, findings: Sequence[Finding], resolved: ImageReference, requested: str
    ) -> tuple[Finding, ...]:
        exceptions = tuple(self._platform_exceptions())
        if not exceptions:
            return tuple(findings)
        images = [resolved]
        try:
            named = parse_reference(requested) if requested else None
        except ConfigError:
            named = None
        if named is not None and named.digest == resolved.digest:
            images.append(named)
        today = datetime.now(UTC).date()
        return tuple(
            finding
            for finding in findings
            if all(accepted(exceptions, image, finding.id, today) is None for image in images)
        )

    def fill(self, tenant: str, reference: str) -> None:
        target = self._admitted(tenant, reference)
        if target.image.kind != CACHE:
            raise ImageRefused(
                403, "not_a_cache_image", f"{reference} is not under a pull-through cache"
            )
        resolved = target.image.resolved
        token = self._registry_token(target.account, target.region)
        response = self._registry.get(
            f"https://{resolved.registry}/v2/{resolved.repository}/manifests/{resolved.digest}",
            headers={"Authorization": f"Basic {token}", "Accept": ", ".join(MANIFEST_TYPES)},
            timeout=FILL_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        response.raise_for_status()

    def _admitted(self, tenant: str, reference: str) -> _EcrImage:
        policy = self._policy()
        try:
            image = admit(reference, policy, tenant, digest_required=True)
        except ConfigError as exc:
            raise ImageRefused(403, "image_not_admitted", str(exc)) from None
        if _other_tenants_image(image.resolved.name, policy, tenant):
            raise ImageRefused(
                403, "image_not_admitted", f"{reference} is under another tenant's prefix"
            )
        match = ECR_HOST.match(image.resolved.registry)
        if match is None:
            raise ImageRefused(
                400, "image_not_in_ecr", f"{reference} is outside ECR, which Inspector scans"
            )
        region = match["region"]
        partition = (
            "aws-cn" if match["cn"] else "aws-us-gov" if region.startswith("us-gov-") else "aws"
        )
        return _EcrImage(image, match["account"], region, partition)


def _other_tenants_image(name: str, policy: ImagePolicy, tenant: str) -> bool:
    if not policy.tenant_prefix:
        return False
    head, _, tail = policy.tenant_prefix.partition("{tenant}")
    owner = re.match(f"^{re.escape(head)}([^/]+){re.escape(tail)}", name)
    return owner is not None and owner.group(1) != tenant


def _platform_digest(manifest: Mapping[str, Any], arch: str) -> str:
    for entry in manifest.get("manifests") or []:
        target = entry.get("platform") or {}
        if target.get("os") == "linux" and target.get("architecture") == arch:
            return str(entry["digest"])
    return ""


def _active_findings(inspector: Any, by_resource: Mapping[str, Any]) -> tuple[Finding, ...]:
    criteria = {
        **by_resource,
        "findingStatus": [{"comparison": "EQUALS", "value": "ACTIVE"}],
    }
    findings: set[Finding] = set()
    token = None
    while True:
        request: dict[str, Any] = {"filterCriteria": criteria, "maxResults": 100}
        if token:
            request["nextToken"] = token
        page = inspector.list_findings(**request)
        for finding in page.get("findings") or []:
            details = finding.get("packageVulnerabilityDetails") or {}
            identifier = details.get("vulnerabilityId") or finding.get("title") or "unknown"
            findings.add(Finding(str(identifier), str(finding.get("severity") or "UNTRIAGED")))
        token = page.get("nextToken")
        if not token:
            return tuple(sorted(findings))
