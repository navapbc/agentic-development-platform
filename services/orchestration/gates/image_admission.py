"""Admit the images a tenant pod pulls, and hand the pod the rules its own pull enforces.

Before a gate, checks, scanner, or sandbox pod pulls an image, the tenant's worker admits it:

- the image policy must admit the reference, which must carry a digest
- with `scan.gate: inspector`, Amazon Inspector must have scanned the image the pod's platform
  resolves to, and it must carry no active finding at or above `scan.severity` that an
  image_exceptions.yaml does not accept. The broker leaves out of each scan it answers the
  findings the platform's file accepts, and the worker applies its own tenant's file, so the
  worker never reads the platform's.

The worker holds no Inspector access and cannot create a cache repository. It asks the tenant
broker for the scan of each image, which the broker answers only for images the caller's tenant
may run, and asks the broker to pull a cache image ECR does not hold yet into its pull-through
cache.

A refused image fails the pod's step closed. A scan that has not completed, including a cache image
the broker has just pulled into its pull-through cache, raises `ImageScanPendingError`, which the
step retries until the scan completes.

The pod enforces the same allowlist itself through a buildah policy.json that rejects every other
registry, and with signature verification on, it verifies each signed image with notation and the
AWS Signer plugin immediately before the pull.

Where the policy requires build provenance, for catalog images or for a tenant's own images when
the tenant declares their publisher, the worker reads each in-toto statement attached to the
image and keeps those whose fields name the expected publisher. The pod then verifies each kept
statement's signature under a second notation configuration whose trust policy names only the
expected profile, since notation allows a repository in only one trust policy per configuration,
and the pull goes ahead when one verifies.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import platform
import shlex
import time
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from adapters.interfaces.security_scanner import ScannerUnavailableError
from temporalio.exceptions import ApplicationError

from services.integration.credentials import ConfigError
from services.integration.image_policy import (
    CACHE,
    CATALOG,
    DIGEST_PATTERN,
    GITHUB_HOSTED,
    INSPECTOR,
    TENANT,
    AdmittedImage,
    FindingException,
    ImagePolicy,
    accepted,
    admit,
    admits_mirror,
    load_policy,
)
from services.integration.image_resolution import ECR_HOST, OCI_MANIFEST, recorded
from services.tenant_broker import PORT as BROKER_PORT
from services.tenant_broker.client import BrokerRefused, TenantBrokerClient, token_file
from services.tenant_broker.images import ABSENT, SCANNED

log = logging.getLogger(__name__)

_ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
_LISTED_FINDINGS = 10
_SCAN_POLL_SECONDS = 30
NOTATION_CONFIG_DIR = "/root/.config/notation"
TRUST_POLICY_FILE = "trustpolicy.json"
SIGNER_TRUST_STORE = "signingAuthority:aws-signer-ts"
POLICY_DIR = "/etc/containers"
POLICY_FILE = "policy.json"
VERIFIER_SERVICE_ACCOUNT = "image-verifier"
PROVENANCE_CONFIG_HOME = "/root/.config/provenance"
BROKER_SERVICE = "tenant-broker"
BROKER_CREDENTIAL_FILE = "/var/run/secrets/tenant-broker/token"
# Outside the exit codes semgrep (0 to 13), trivy, and the scan script's own codes use.
VERIFY_FAILED_EXIT = 124
VERIFY_REFUSED = "image-verify-refused:"
VERIFY_UNAVAILABLE_EXIT = 125
VERIFY_UNAVAILABLE = "image-verify-unavailable:"
MAX_PROVENANCE_CANDIDATES = 10
PROVENANCE_REQUEST_SECONDS = 10.0
PROVENANCE_BUDGET_SECONDS = 60.0
FIRST_PROVENANCE_RELEASE = "v0.3.0"
MAX_CACHED_STATEMENTS = 512
_STATEMENTS: dict[tuple[str, str], dict[str, Any]] = {}


IMAGE_REFUSED = "ImageRefused"


class ImageRefusedError(ApplicationError):
    """The image policy or the image's scan refuses the image, which no retry changes."""

    def __init__(self, message: str) -> None:
        super().__init__(message, type=IMAGE_REFUSED, non_retryable=True)


class ImageScanPendingError(ScannerUnavailableError):
    """The image has no completed scan yet, so the step retries until it has one."""


class ProvenanceUnavailableError(ScannerUnavailableError):
    """The registry could not serve an image's provenance, so the step retries."""


class ImageVerifyUnavailableError(ScannerUnavailableError):
    """A pod could not check an image's signature or provenance, so the step retries."""


@dataclass(frozen=True)
class ProvenanceCandidates:
    """The statements naming an image's expected publisher, and the profile that signs them."""

    image: AdmittedImage
    artifacts: tuple[str, ...]
    profile: str

    @property
    def references(self) -> list[str]:
        return [f"{self.image.resolved.name}@{artifact}" for artifact in self.artifacts]


@dataclass(frozen=True)
class Admission:
    """The images a pod may pull, and what its pull must verify."""

    images: tuple[AdmittedImage, ...]
    policy: ImagePolicy
    tenant: str
    mirrors: Mapping[str, str] = field(default_factory=dict)
    provenance: tuple[ProvenanceCandidates, ...] = ()

    def signed(self) -> list[tuple[AdmittedImage, str]]:
        """Return each image whose signature the pod verifies, with its signing profile."""
        if not self.policy.signatures.verification:
            return []
        signed = []
        for image in self.images:
            if image.kind not in (CATALOG, TENANT):
                continue
            profile = self.policy.signatures.profile_for(image.kind, self.tenant)
            if not profile:
                raise ImageRefusedError(
                    f"signature verification is on, and image_policy.yaml names no signing "
                    f"profile for {image.kind} image {image.requested}"
                )
            signed.append((image, profile))
        return signed


def _tenant_mirrors() -> tuple[str, Mapping[str, str]]:
    from scripts.config import get_settings

    from services.orchestration.gates import registry_mirrors

    settings = get_settings()
    config = registry_mirrors.current()
    return settings.tenant, dict(config.mirrors) if config else {}


def tenant_exceptions(policy: ImagePolicy) -> tuple[FindingException, ...]:
    """Return the run tenant's own image exceptions, each in scope, or none when its file is
    unusable, so every finding that file would have accepted blocks."""
    from scripts.config import get_settings

    from services.integration.image_exceptions import read_tenant

    settings = get_settings()
    try:
        return read_tenant(settings, policy)
    except Exception as exc:  # noqa: BLE001
        log.error(
            "the image exceptions of tenant %s are ignored, so they accept nothing: %s",
            settings.tenant,
            exc,
        )
        return ()


async def admit_images(images: Iterable[str]) -> Admission:
    """Admit every image or raise ImageRefusedError, or ImageScanPendingError for a pending scan."""
    tenant, mirrors = _tenant_mirrors()
    try:
        policy = load_policy()
        exceptions = tenant_exceptions(policy)
        admitted = tuple(
            admit(image, policy, tenant, mirrors, digest_required=True)
            for image in dict.fromkeys(images)
        )
    except ConfigError as exc:
        raise ImageRefusedError(str(exc)) from exc
    if policy.scan_gate == INSPECTOR:
        deadline = asyncio.get_running_loop().time() + scan_wait_budget()
        for image in admitted:
            await _await_clean_scan(image, policy, exceptions, deadline)
    else:
        await _fill_caches(admitted)
    found = []
    for image in admitted:
        candidates = await asyncio.to_thread(provenance_for, image, policy, tenant)
        if candidates is not None:
            found.append(candidates)
    return Admission(
        images=admitted, policy=policy, tenant=tenant, mirrors=mirrors, provenance=tuple(found)
    )


@dataclass(frozen=True)
class _Identity:
    """The publisher a statement must name, with each ref a glob pattern."""

    repository: str
    repository_id: str
    builder_workflow: str
    builder_ref: str
    caller_workflow: str
    caller_ref: str
    runner: str


def _identity(
    image: AdmittedImage, policy: ImagePolicy, tenant: str
) -> tuple[_Identity, str] | None:
    """Return the publisher the image's provenance must name and the profile that signs it."""
    if image.kind == CATALOG and policy.provenance.required:
        publisher = policy.provenance.catalog_publisher
        identity = _Identity(
            repository=publisher.repository,
            repository_id=publisher.repository_id,
            builder_workflow=f"{publisher.repository}/{publisher.workflow}",
            builder_ref=publisher.ref,
            caller_workflow="",
            caller_ref=publisher.ref,
            runner=publisher.runner,
        )
        return identity, publisher.profile_arn
    declared = policy.provenance.tenant_publisher
    if image.kind == TENANT and declared is not None:
        identity = _Identity(
            repository=declared.repository,
            repository_id="",
            builder_workflow=declared.reusable_workflow,
            builder_ref=declared.reusable_ref,
            caller_workflow=(
                f"{declared.repository}/{declared.workflow}" if declared.workflow else ""
            ),
            caller_ref=declared.ref,
            runner=GITHUB_HOSTED,
        )
        return identity, policy.signatures.profile_for(TENANT, tenant)
    return None


def _registry_client() -> httpx.Client:
    return httpx.Client(timeout=PROVENANCE_REQUEST_SECONDS, follow_redirects=True)


def _registry_token(registry: str) -> str:
    from services.orchestration.gates.registry_auth import ecr_token

    match = ECR_HOST.match(registry)
    return ecr_token(match["account"], match["region"]) if match else ""


class StatementDigestError(ValueError):
    """The bytes a registry served for a statement do not hash to the digest that names them."""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _statement(client: httpx.Client, image: AdmittedImage, artifact: str, token: str) -> dict:
    """Return the in-toto statement an artifact holds, read once per image and artifact.

    Raises StatementDigestError when the manifest or the statement bytes do not hash to the
    digests that name them, since notation in the pod verifies only the artifact digest.
    """
    key = (image.resolved.digest, artifact)
    if key not in _STATEMENTS:
        base = f"https://{image.resolved.registry}/v2/{image.resolved.repository}"
        headers = {"Authorization": f"Basic {token}"} if token else {}
        manifest = client.get(
            f"{base}/manifests/{artifact}", headers={**headers, "Accept": OCI_MANIFEST}
        )
        manifest.raise_for_status()
        if _sha256(manifest.content) != artifact:
            raise StatementDigestError(f"the manifest of {artifact} does not match its digest")
        layer = manifest.json()["layers"][0]["digest"]
        blob = client.get(f"{base}/blobs/{layer}", headers=headers)
        blob.raise_for_status()
        if _sha256(blob.content) != layer:
            raise StatementDigestError(
                f"the statement {layer} of {artifact} does not match its digest"
            )
        while len(_STATEMENTS) >= MAX_CACHED_STATEMENTS:
            del _STATEMENTS[next(iter(_STATEMENTS))]
        _STATEMENTS[key] = blob.json()
    return _STATEMENTS[key]


def _ref(reference: str) -> tuple[str, str]:
    """Split owner/repo/path@ref, or a git URI ending in @ref, into its name and ref."""
    name, _, ref = reference.rpartition("@")
    return name, ref


def _mismatch(document: Mapping[str, Any], image: AdmittedImage, expected: _Identity) -> str:
    """Return the first field of the statement that does not name the expected publisher."""
    from urllib.parse import urlparse

    subject = ((document.get("subject") or [{}])[0].get("digest") or {}).get("sha256", "")
    if f"sha256:{subject}" != image.resolved.digest:
        return f"the subject field names sha256:{subject}, not the image digest"
    definition = (document.get("predicate") or {}).get("buildDefinition") or {}
    workflow = (definition.get("externalParameters") or {}).get("workflow") or {}
    github = (definition.get("internalParameters") or {}).get("github") or {}
    repository = urlparse(str(workflow.get("repository") or "")).path.strip("/")
    if repository != expected.repository:
        return f"the repository field names {repository}, not {expected.repository}"
    repository_id = str(github.get("repository_id") or "")
    if expected.repository_id and repository_id != expected.repository_id:
        return f"the repository_id field names {repository_id}, not {expected.repository_id}"
    builder, builder_ref = _ref(str(github.get("job_workflow_ref") or ""))
    if builder != expected.builder_workflow:
        return f"the workflow field names {builder}, not {expected.builder_workflow}"
    if not fnmatch.fnmatchcase(builder_ref, expected.builder_ref):
        return f"the ref field names builder ref {builder_ref}, outside {expected.builder_ref}"
    dependencies = definition.get("resolvedDependencies") or [{}]
    _, source_ref = _ref(str(dependencies[0].get("uri") or ""))
    caller, caller_ref = _ref(str(github.get("workflow_ref") or ""))
    if expected.caller_workflow and caller != expected.caller_workflow:
        return f"the workflow field names caller workflow {caller}, not {expected.caller_workflow}"
    if expected.caller_ref:
        for label, ref in (("", source_ref), ("caller ref ", caller_ref)):
            if not fnmatch.fnmatchcase(ref, expected.caller_ref):
                return f"the ref field names {label}{ref}, outside {expected.caller_ref}"
    runner = str(github.get("runner_environment") or "")
    if runner != expected.runner:
        return f"the runner field names {runner}, not {expected.runner}"
    return ""


def provenance_for(
    image: AdmittedImage, policy: ImagePolicy, tenant: str
) -> ProvenanceCandidates | None:
    """Return the image's statements that name its expected publisher, when it needs provenance.

    Raises ImageRefusedError when no statement names the publisher, and
    ProvenanceUnavailableError when the registry cannot serve them.
    """
    from services.integration.oci_referrers import NOTATION_SIGNATURE, ProvenanceError, referrers

    expected = _identity(image, policy, tenant)
    if expected is None:
        return None
    identity, profile = expected
    resolved = f"{image.resolved.name}@{image.resolved.digest}"
    deadline = time.monotonic() + PROVENANCE_BUDGET_SECONDS
    try:
        token = _registry_token(image.resolved.registry)
        with _registry_client() as client:
            descriptors = referrers(resolved, token, client)
            matched, mismatches = [], []
            for descriptor in descriptors:
                artifact = str(descriptor["digest"])
                if not DIGEST_PATTERN.match(artifact):
                    continue
                if time.monotonic() > deadline:
                    raise ProvenanceUnavailableError(
                        f"the registry did not serve the provenance of {image.requested} within "
                        f"{PROVENANCE_BUDGET_SECONDS:.0f} seconds"
                    )
                try:
                    document = _statement(client, image, artifact, token)
                except StatementDigestError as exc:
                    mismatches.append(str(exc))
                    continue
                mismatch = _mismatch(document, image, identity)
                if mismatch:
                    mismatches.append(mismatch)
                    continue
                statement = f"{image.resolved.name}@{artifact}"
                if not referrers(statement, token, client, NOTATION_SIGNATURE):
                    mismatches.append(f"the statement {artifact} carries no signature")
                    continue
                matched.append(artifact)
                if len(matched) > MAX_PROVENANCE_CANDIDATES:
                    break
    except (ProvenanceError, httpx.HTTPError) as exc:
        raise ProvenanceUnavailableError(
            f"the registry could not serve the provenance of {image.requested}: {exc}"
        ) from exc
    if len(matched) > MAX_PROVENANCE_CANDIDATES:
        raise ImageRefusedError(
            f"more than {MAX_PROVENANCE_CANDIDATES} signed build provenance statements of the "
            f"image {image.requested} name its expected publisher, where a release attaches one, "
            "so the image's repository may be flooded with statements and the image is refused "
            "until the extra statements are removed"
        )
    if matched:
        return ProvenanceCandidates(image=image, artifacts=tuple(matched), profile=profile)
    if mismatches:
        raise ImageRefusedError(
            f"no build provenance statement of the image {image.requested} names its expected "
            f"publisher: {mismatches[0]}"
        )
    release = (
        f" {FIRST_PROVENANCE_RELEASE} is the first release whose catalog images carry it."
        if image.kind == CATALOG
        else ""
    )
    raise ImageRefusedError(
        f"the image {image.requested} carries no build provenance, and provenance is required "
        f"for its {image.kind} image under the image policy.{release}"
    )


def provenance_required(policy: ImagePolicy) -> bool:
    """Return whether any image under the policy needs a build provenance statement."""
    return policy.provenance.required or policy.provenance.tenant_publisher is not None


def scan_wait_budget() -> float:
    """Return how long the pod's images may wait for pending scans, all of them together.

    The wait is IMAGE_SCAN_WAIT_SECONDS, capped at half the time the activity has left, so the
    step that pulls the images still has time to run, and a scan that stays pending fails the
    step with its reason before the activity times out.
    """
    from scripts.config import get_settings
    from temporalio import activity

    from services.orchestration.activity_heartbeat import activity_seconds_left

    budget = float(get_settings().image_scan_wait_seconds)
    if activity.in_activity():
        remaining = activity_seconds_left(activity.info())
        if remaining is not None:
            budget = min(budget, max(0.0, remaining / 2))
    return budget


async def _await_clean_scan(
    image: AdmittedImage,
    policy: ImagePolicy,
    exceptions: Sequence[FindingException],
    deadline: float,
) -> None:
    """Wait until the deadline for a pending scan, heartbeating while it waits."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            await require_clean_scan(image, policy, exceptions)
            return
        except ImageScanPendingError as exc:
            if loop.time() >= deadline:
                raise
            _heartbeat(str(exc))
            await asyncio.sleep(_SCAN_POLL_SECONDS)


def _heartbeat(detail: str) -> None:
    from temporalio import activity

    if activity.in_activity():
        activity.heartbeat(detail)


def node_arch() -> str:
    """Return the architecture a pod runs on, which the cluster's nodes share with the worker."""
    machine = platform.machine().lower()
    return _ARCHES.get(machine, machine)


def tenant_broker() -> TenantBrokerClient:
    """Return the client of the tenant broker in the platform namespace, which the worker calls
    with the projected token its Deployment mounts at BROKER_CREDENTIAL_FILE."""
    from scripts.config import get_settings

    host = f"{BROKER_SERVICE}.{get_settings().k8s_namespace}.svc.cluster.local"
    return TenantBrokerClient(f"https://{host}:{BROKER_PORT}", token_file(BROKER_CREDENTIAL_FILE))


async def _broker_call[T](image: AdmittedImage, call: Awaitable[T]) -> T:
    try:
        return await call
    except BrokerRefused as exc:
        if 400 <= exc.status < 500:
            raise ImageRefusedError(
                f"the tenant broker refused the image {image.requested}: {exc.reason}"
            ) from None
        raise ScannerUnavailableError(
            f"the tenant broker could not answer for the image {image.requested}: {exc}"
        ) from None


async def _fill_caches(images: Iterable[AdmittedImage]) -> None:
    """Ask the broker to pull each ECR cache image into its pull-through cache, since a tenant
    pod's pull cannot create a cache repository."""
    cached = [
        image
        for image in images
        if image.kind == CACHE and ECR_HOST.match(image.resolved.registry) is not None
    ]
    if not cached:
        return
    broker = tenant_broker()
    for image in cached:
        reference = f"{image.resolved.name}@{image.resolved.digest}"
        await _broker_call(image, broker.fill_cache(reference))


async def require_clean_scan(
    image: AdmittedImage,
    policy: ImagePolicy,
    exceptions: Sequence[FindingException],
    *,
    broker: TenantBrokerClient | None = None,
    today: Any = None,
    arch: str = "",
) -> None:
    """Refuse the image unless the tenant broker reports an Inspector scan of it that found
    nothing the policy blocks. The broker answers without the findings the platform's exceptions
    accept, and ``exceptions`` holds the tenant's own."""
    resolved = image.resolved
    if ECR_HOST.match(resolved.registry) is None:
        raise ImageRefusedError(
            f"the image {image.requested} resolves to {resolved.name}, outside ECR, so Amazon "
            "Inspector cannot scan it and the scan gate refuses it"
        )
    broker = broker or tenant_broker()
    reference = f"{resolved.name}@{resolved.digest}"
    target = arch or node_arch()
    scan = await _broker_call(
        image, broker.image_scan(reference, target, requested=str(image.requested))
    )
    if scan.state == ABSENT:
        if image.kind != CACHE:
            raise ImageRefusedError(f"the image {image.requested} is not in ECR at {reference}")
        await _broker_call(image, broker.fill_cache(reference))
        raise ImageScanPendingError(
            f"{image.requested} was pulled into the pull-through cache, and Amazon Inspector has "
            "not scanned it yet. The step retries until the scan completes."
        )
    if scan.state != SCANNED:
        raise ImageScanPendingError(
            f"Amazon Inspector has not completed a scan of {image.requested} for linux/"
            f"{target} ({scan.reason or 'no scan recorded'}). The step retries until the scan "
            "completes."
        )
    blocking = set(policy.blocking())
    findings = {finding.id for finding in scan.findings if finding.severity in blocking}
    day = today or datetime.now(UTC).date()
    open_findings = sorted(
        finding
        for finding in findings
        if accepted(exceptions, image.requested, finding, day) is None
        and accepted(exceptions, image.resolved, finding, day) is None
    )
    if open_findings:
        listed = ", ".join(open_findings[:_LISTED_FINDINGS])
        more = len(open_findings) - _LISTED_FINDINGS
        rest = f" and {more} more" if more > 0 else ""
        raise ImageRefusedError(
            f"the image {image.requested} carries {len(open_findings)} active finding(s) at "
            f"{policy.severity} or above or not yet scored: {listed}{rest}. Rebuild it on a "
            "patched base, or accept "
            "each finding in image_exceptions.yaml with a reason and an expiry."
        )


def containers_policy(admission: Admission) -> str:
    """Return the buildah policy.json that admits only the policy's registries.

    The policy rejects every registry reference by default and accepts each admitted repository,
    so a Dockerfile FROM line or a pull the script did not plan is refused by the pull itself.
    The pod's own image store stays readable, because a built image is used from it.
    """
    scopes: dict[str, list[dict[str, str]]] = {}
    accept = [{"type": "insecureAcceptAnything"}]
    for entry, _ in admission.policy.entries(admission.tenant):
        scopes[entry.rstrip("/")] = accept
    # A FROM line names the upstream, and registries.conf sends the pull to its mirror, so an
    # upstream whose mirror the policy admits is admitted under its own name.
    for upstream, location in admission.mirrors.items():
        if admits_mirror(location, admission.policy, admission.tenant):
            scopes[upstream.rstrip("/")] = accept
            scopes[location.rstrip("/")] = accept
    for image in admission.images:
        scopes[image.requested.name] = accept
        scopes[image.resolved.name] = accept
    return json.dumps(
        {
            "default": [{"type": "reject"}],
            "transports": {
                "docker": dict(sorted(scopes.items())),
                "containers-storage": {"": accept},
                "dir": {"": accept},
                "oci": {"": accept},
            },
        },
        indent=2,
    )


def trust_policy(admission: Admission) -> str:
    """Return the notation trust policy that ties each signed repository to its signing profile."""
    policies = []
    for image, profile in admission.signed():
        policies.append(
            {
                "name": f"{image.kind}-{len(policies)}",
                "registryScopes": [image.resolved.name],
                "signatureVerification": {"level": "strict"},
                "trustStores": [SIGNER_TRUST_STORE],
                "trustedIdentities": [profile],
            }
        )
    return json.dumps({"version": "1.0", "trustPolicies": policies}, indent=2)


def provenance_trust_policy(admission: Admission) -> str:
    """Return the trust policy that ties each statement's repository to its provenance profile."""
    scopes = {found.image.resolved.name: found.profile for found in admission.provenance}
    policies = [
        {
            "name": f"provenance-{index}",
            "registryScopes": [scope],
            "signatureVerification": {"level": "strict"},
            "trustStores": [SIGNER_TRUST_STORE],
            "trustedIdentities": [profile],
        }
        for index, (scope, profile) in enumerate(sorted(scopes.items()))
    ]
    return json.dumps({"version": "1.0", "trustPolicies": policies}, indent=2)


# The notation --verbose lines that mean the check itself could not run, observed against
# notation v1.3 with the AWS Signer plugin, cover a failed revocation call, DNS and TCP failures,
# and registry 5xx answers. A signature from another profile, or no signature, prints none of them.
VERIFY_FAULT_PATTERN = (
    "GetRevocationStatus call failed|dial tcp|i/o timeout|connection reset|connection refused"
    "|TLS handshake|no such host|status code 5[0-9][0-9]"
)
# The function's output variable carries a name of its own, because a shell function shares its
# caller's variables and the scripts that call it keep their own state in names such as out.
_VERIFY_FUNCTION = (
    "_verify() {\n"
    '  if [ -n "$1" ]; then\n'
    '    verify_output=$(XDG_CONFIG_HOME="$1" notation verify --verbose "$2" 2>&1)\n'
    '  else verify_output=$(notation verify --verbose "$2" 2>&1); fi && return 0\n'
    "  printf '%s\\n' \"$verify_output\" | tail -n 3 >&2\n"
    f"  printf '%s' \"$verify_output\" | grep -Eq '{VERIFY_FAULT_PATTERN}' && return 2\n"
    "  return 1\n"
    "}\n"
)


def _verify_lines(home: str, references: Sequence[str], refused: str, unavailable: str) -> str:
    """Return the step that verifies the first of references that verifies, or exits.

    It exits VERIFY_UNAVAILABLE_EXIT when no reference verified and one could not be checked, and
    VERIFY_FAILED_EXIT otherwise.
    """
    fault = "fault=0; ok=0; " + "".join(
        f"if [ $ok -eq 0 ]; then if _verify {shlex.quote(home)} {shlex.quote(reference)}; "
        "then ok=1; elif [ $? -eq 2 ]; then fault=1; fi; fi; "
        for reference in references
    )
    return (
        f"{fault}if [ $ok -eq 0 ]; then if [ $fault -eq 1 ]; then "
        f"echo {shlex.quote(f'{VERIFY_UNAVAILABLE} {unavailable}')} >&2; "
        f"exit {VERIFY_UNAVAILABLE_EXIT}; fi; "
        f"echo {shlex.quote(f'{VERIFY_REFUSED} {refused}')} >&2; exit {VERIFY_FAILED_EXIT}; fi\n"
    )


def verify_script(admission: Admission) -> str:
    """Return the shell lines that verify each signed image and its provenance before the pull.

    Each provenance statement verifies under the configuration in PROVENANCE_CONFIG_HOME, which
    shares the trust store and the AWS Signer plugin of the default configuration. A refused
    image exits VERIFY_FAILED_EXIT and a check that could not run exits VERIFY_UNAVAILABLE_EXIT,
    each after printing its marker line.
    """
    signed = admission.signed()
    if not signed and not admission.provenance:
        return ""
    lines = [_VERIFY_FUNCTION]
    for image, _ in signed:
        reference = f"{image.resolved.name}@{image.resolved.digest}"
        lines.append(
            _verify_lines(
                "",
                [reference],
                f"the signature of {reference} did not verify",
                f"the signature of {reference} could not be checked",
            )
        )
    if admission.provenance:
        config = f"{PROVENANCE_CONFIG_HOME}/notation"
        lines += [
            f"mkdir -p {config}\n",
            f"ln -sfn {NOTATION_CONFIG_DIR}/truststore {config}/truststore\n",
            f"ln -sfn {NOTATION_CONFIG_DIR}/plugins {config}/plugins\n",
        ]
    for found in admission.provenance:
        lines.append(
            _verify_lines(
                PROVENANCE_CONFIG_HOME,
                found.references,
                f"no build provenance statement of {found.image.requested} verified against "
                f"{found.profile}",
                f"the build provenance of {found.image.requested} could not be checked",
            )
        )
    return "".join(lines)


def verify_refusal(code: int, output: str) -> str:
    """Return the refusal a pod's verify step printed when it exited for it, or an empty string.

    The verify step's exit code alone is ambiguous in a pod that also runs a project's own
    command, so the refusal line it prints decides.
    """
    return _marked(code, output, VERIFY_FAILED_EXIT, VERIFY_REFUSED)


def verify_fault(code: int, output: str) -> str:
    """Return why a pod's verify step could not check an image, or an empty string."""
    return _marked(code, output, VERIFY_UNAVAILABLE_EXIT, VERIFY_UNAVAILABLE)


def raise_for_verify(code: int, output: str) -> None:
    """Raise ImageRefusedError or ImageVerifyUnavailableError when the verify step exited."""
    refusal = verify_refusal(code, output)
    if refusal:
        raise ImageRefusedError(refusal)
    fault = verify_fault(code, output)
    if fault:
        raise ImageVerifyUnavailableError(fault)


def _marked(code: int, output: str, exit_code: int, marker: str) -> str:
    if code != exit_code:
        return ""
    for line in output.splitlines():
        if line.startswith(marker):
            return line.removeprefix(marker).strip()
    return ""


def pod_service_account() -> str:
    """Return the ServiceAccount a pull pod runs as, which carries the verifier's identity.

    The identity may only read a signature's revocation status, so a pod runs as it only while
    the policy verifies a signature or a provenance statement.
    """

    try:
        policy = load_policy()
    except ConfigError:
        return ""
    verifies = policy.signatures.verification or provenance_required(policy)
    return VERIFIER_SERVICE_ACCOUNT if verifies else ""


async def admit_sandbox_image(
    image: str, settings: Any, ops: Any = None, *, execution_id: str = ""
) -> None:
    """Admit the sandbox image the kubelet pulls, and verify its signature in a pod first.

    The kubelet pulls a sandbox pod's image before any of its code runs, so the signature is
    verified by a short-lived pod in the tenant's sandbox namespace, which runs as the verifier
    identity and pulls nothing but the signature. The sandbox pod then pulls the same digest.
    """
    from uuid import uuid4

    from services.orchestration.gates import registry_auth
    from services.orchestration.gates.claim_ops import pod_ops
    from services.orchestration.gates.pod_runner import build_pod_manifest, pod_name_for

    image = recorded(image)
    admission = await admit_images([image])
    if not admission.signed() and not admission.provenance:
        return
    ops = ops or pod_ops(settings)
    namespace = settings.openhands_sandbox_namespace
    pod = pod_name_for("sandbox", uuid4().hex[:12], prefix="image-verify")
    manifest = build_pod_manifest(
        pod,
        namespace,
        recorded(settings.gate_engine_builder_image),
        node_pool=settings.sandbox_node_pool,
        service_account=VERIFIER_SERVICE_ACCOUNT,
    )
    await ops.create(manifest)
    try:
        await ops.wait_ready(pod, namespace)
        setup = await registry_auth.install(ops, pod, namespace, [image], execution_id=execution_id)
        code, _, stderr = await ops.exec_capture(
            pod, namespace, f"set -e\n{setup.before_pull()}{setup.after_pull()}"
        )
        raise_for_verify(code, stderr)
        if code != 0:
            detail = stderr.strip()[-800:]
            raise ImageRefusedError(
                f"the signature of the sandbox image {image} did not verify: {detail}"
            )
    finally:
        await ops.delete(pod, namespace)
