"""The images a tenant pod may run, and the findings the platform accepts in them.

`config/local/image_policy.yaml` belongs to the platform and is never part of a tenant's
bundle. In AWS the composition root generates it. It names the repositories each kind of image
may come from:

- `catalog`, the platform's own repositories, signed with `signatures.platform_profile`
- `tenant_prefix`, the tenant's ECR prefix, where `{tenant}` stands for the tenant's name, signed
  with the tenant's profile in `signatures.tenant_profiles`. In a platform process that reads the
  tenant registry, the profile a tenant's record names under `resources.signing_profile` replaces
  the one the file names for that tenant.
- `caches`, the pull-through cache prefixes, which carry no signature
- `registries`, any other prefix the deployment admits, such as a workstation registry

`platform_registries` names the registry hosts whose repositories only those entries admit. A
mirror the tenant's registries.yaml names is admitted too, unless it points into one of those
hosts outside the entries, so a tenant cannot reach another tenant's prefix through a mirror.

An entry ending in `/` admits every repository under it, and any other entry admits exactly that
repository.

`preset` names one of PRESETS, which sets every image dimension: the reference form, the
signature requirement, the provenance requirement, the scan gate, and the low-churn image source.
The policy may override a trust dimension only in the stricter direction, and may set the
low-churn source either way. Without a preset, every image reference must carry an `@sha256:`
digest and each dimension keeps the value the file writes. `provenance.catalog_publisher` names
the release workflow and signing profile catalog provenance must come from.

A tenant's bundle may hold `image_policy_tenant.yaml`, which tightens the trust dimensions for
that tenant and may declare the publisher of the tenant's own images. It may not set the preset,
the low-churn source, or the catalog publisher, and a looser dimension refuses the file.

An image_exceptions.yaml lists scan findings accepted for one image digest each, with a reason,
the day the entry was written, and an expiry at most EXCEPTION_WINDOW_DAYS after that day. Two
levels exist, and each accepts findings only within its owner's scope:

- the platform file, for the images the platform publishes or defines, the `catalog` entries and
  every repository under a `platform_registries` host outside the tenant prefix. Its entries also
  name the requester and the approver.
- a tenant's file, one more file of the tenant's bundle, for the images under the tenant's prefix
  or under a mirror of the tenant's own registries.yaml outside the platform's scope

`services.integration.image_exceptions` reads and writes both files.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any

from scripts.tenant_registry import SIGNING_PROFILE_RESOURCE

from services.integration.credentials import (
    ConfigError,
    config_version,
    current_config_version,
    env_config_path,
    load_env_config,
    require_current_config,
)

POLICY = "image_policy"
TENANT_POLICY = "image_policy_tenant"
EXCEPTIONS = "image_exceptions"
CATALOG = "catalog"
TENANT = "tenant"
CACHE = "cache"
REGISTRY = "registry"
INSPECTOR = "inspector"
OFF = "off"
SCAN_GATES = (INSPECTOR, OFF)
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
UNSCORED = "UNTRIAGED"
DOCKER_HUB = "docker.io"
PLATFORM_SCOPE = "platform"
TENANT_SCOPE = "tenant"
EXCEPTION_SCOPES = (PLATFORM_SCOPE, TENANT_SCOPE)
EXCEPTION_WINDOW_DAYS = 30
TAG = "tag"
DIGEST = "digest"
REFERENCE_FORMS = (TAG, DIGEST)
PUBLISHED_OR_LOCAL = "published-or-local"
LOCAL = "local"
PUBLISHED = "published"
LOW_CHURN_SOURCES = (PUBLISHED_OR_LOCAL, LOCAL, PUBLISHED)
PLATFORM_DEVELOPMENT = "platform-development"
CLIENT_DEVELOPMENT = "client-development"
STAGING = "staging"
PRODUCTION = "production"
GITHUB_HOSTED = "github-hosted"
SELF_HOSTED = "self-hosted"
RUNNERS = (GITHUB_HOSTED, SELF_HOSTED)
PLATFORM_REPOSITORY = "navapbc/agentic-development-platform"
PLATFORM_REPOSITORY_ID = "1339837798"
SIGNING_WORKFLOW = ".github/workflows/sign-provenance.yml"
RELEASE_REFS = "refs/tags/v*"


@dataclass(frozen=True)
class Preset:
    references: str
    verification: bool
    provenance: bool
    scan_gate: str
    low_churn: str


PRESETS: dict[str, Preset] = {
    PLATFORM_DEVELOPMENT: Preset(TAG, False, False, OFF, PUBLISHED_OR_LOCAL),
    CLIENT_DEVELOPMENT: Preset(TAG, False, False, OFF, LOCAL),
    STAGING: Preset(TAG, True, False, INSPECTOR, PUBLISHED),
    PRODUCTION: Preset(DIGEST, True, True, INSPECTOR, PUBLISHED),
}
DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass(frozen=True)
class ImageReference:
    registry: str
    repository: str
    tag: str = ""
    digest: str = ""

    @property
    def name(self) -> str:
        return f"{self.registry}/{self.repository}"

    def __str__(self) -> str:
        tag = f":{self.tag}" if self.tag else ""
        digest = f"@{self.digest}" if self.digest else ""
        return f"{self.name}{tag}{digest}"


def parse_reference(text: str) -> ImageReference:
    """Parse an image reference, naming Docker Hub and its library the way the pull does."""
    reference = text.strip()
    if not reference or any(character.isspace() for character in reference):
        raise ConfigError(f"{text!r} is not an image reference")
    remainder, _, digest = reference.partition("@")
    if digest and not DIGEST_PATTERN.match(digest):
        raise ConfigError(f"{text!r} carries a digest that is not sha256:<64 hex digits>")
    first, slash, rest = remainder.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = DOCKER_HUB, remainder
    tag = ""
    if ":" in path.rsplit("/", 1)[-1]:
        path, tag = path.rsplit(":", 1)
    if registry == DOCKER_HUB and "/" not in path:
        path = f"library/{path}"
    if not path:
        raise ConfigError(f"{text!r} names no repository")
    return ImageReference(registry=registry, repository=path, tag=tag, digest=digest)


@dataclass(frozen=True)
class SignaturePolicy:
    verification: bool = False
    platform_profile: str = ""
    tenant_profiles: Mapping[str, str] = field(default_factory=dict)

    def profile_for(self, kind: str, tenant: str) -> str:
        if kind == CATALOG:
            return self.platform_profile
        if kind == TENANT:
            return self.tenant_profiles.get(tenant, "")
        return ""


@dataclass(frozen=True)
class CatalogPublisher:
    """The release workflow and signing profile a deployment trusts for catalog provenance."""

    repository: str = PLATFORM_REPOSITORY
    repository_id: str = PLATFORM_REPOSITORY_ID
    workflow: str = SIGNING_WORKFLOW
    ref: str = RELEASE_REFS
    runner: str = GITHUB_HOSTED
    profile_arn: str = ""


@dataclass(frozen=True)
class TenantPublisher:
    """The workflow a tenant declares its own images' provenance must name."""

    repository: str
    workflow: str = ""
    ref: str = ""
    reusable_workflow: str = f"{PLATFORM_REPOSITORY}/{SIGNING_WORKFLOW}"
    reusable_ref: str = RELEASE_REFS


@dataclass(frozen=True)
class ProvenancePolicy:
    required: bool = False
    catalog_publisher: CatalogPublisher = field(default_factory=CatalogPublisher)
    tenant_publisher: TenantPublisher | None = None


@dataclass(frozen=True)
class ImagePolicy:
    catalog: tuple[str, ...] = ()
    tenant_prefix: str = ""
    caches: tuple[str, ...] = ()
    registries: tuple[str, ...] = ()
    platform_registries: tuple[str, ...] = ()
    scan_gate: str = OFF
    severity: str = "HIGH"
    signatures: SignaturePolicy = field(default_factory=SignaturePolicy)
    preset: str = ""
    references: str = DIGEST
    low_churn_source: str = LOCAL
    provenance: ProvenancePolicy = field(default_factory=ProvenancePolicy)

    def entries(self, tenant: str) -> list[tuple[str, str]]:
        """Return each admitting entry with its kind, the tenant's prefix expanded."""
        entries = [(entry, CATALOG) for entry in self.catalog]
        if self.tenant_prefix and tenant:
            entries.append((self.tenant_prefix.replace("{tenant}", tenant), TENANT))
        entries += [(entry, CACHE) for entry in self.caches]
        entries += [(entry, REGISTRY) for entry in self.registries]
        return entries

    def blocking(self) -> tuple[str, ...]:
        """Return the severities at and above the one that blocks an image, and the unscored one.

        Inspector reports a vulnerability no source has scored as UNTRIAGED, which blocks until
        it is scored below the threshold or an exception accepts it.
        """
        return (*SEVERITIES[SEVERITIES.index(self.severity) :], UNSCORED)


def _matches(name: str, entry: str) -> bool:
    return name.startswith(entry) if entry.endswith("/") else name == entry


def _strings(raw: Any, key: str) -> tuple[str, ...]:
    values = raw.get(key) or []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ConfigError(f"image_policy.yaml {key} must be a list of strings")
    return tuple(value.strip() for value in values if value.strip())


_TRUST_DIMENSIONS = (
    ("references", "reference form", "references"),
    ("verification", "signature requirement", "signatures.verification"),
    ("provenance", "provenance requirement", "provenance.required"),
    ("scan_gate", "scan gate", "scan.gate"),
)
_STRICTNESS: dict[str, tuple[Any, ...]] = {
    "references": (TAG, DIGEST),
    "verification": (False, True),
    "provenance": (False, True),
    "scan_gate": (OFF, INSPECTOR),
}
_DECLARATION_KEYS = ("repository", "workflow", "ref", "reusable_workflow", "reusable_ref")


def _mapping(raw: Mapping[str, Any], key: str, source: str) -> Mapping[str, Any]:
    value = raw.get(key) or {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{source} {key} must be a mapping")
    return value


def _written_trust(raw: Mapping[str, Any], source: str) -> dict[str, Any]:
    """Return the trust dimensions the file writes, each checked against its allowed values."""
    written: dict[str, Any] = {}
    if "references" in raw:
        form = str(raw["references"])
        if form not in REFERENCE_FORMS:
            raise ConfigError(f"{source} references must be one of {', '.join(REFERENCE_FORMS)}")
        written["references"] = form
    signed = _mapping(raw, "signatures", source)
    if "verification" in signed:
        written["verification"] = bool(signed["verification"])
    provenance = _mapping(raw, "provenance", source)
    if "required" in provenance:
        written["provenance"] = bool(provenance["required"])
    scan = _mapping(raw, "scan", source)
    if "gate" in scan:
        gate = str(scan["gate"] or OFF)
        if gate not in SCAN_GATES:
            raise ConfigError(f"{source} scan.gate must be one of {', '.join(SCAN_GATES)}")
        written["scan_gate"] = gate
    return written


def _tightened(
    floor: Mapping[str, Any], written: Mapping[str, Any], source: str, against: str
) -> dict[str, Any]:
    """Return floor with each written dimension applied, refusing one looser than the floor."""
    effective = dict(floor)
    for dimension, label, key in _TRUST_DIMENSIONS:
        if dimension not in written:
            continue
        order = _STRICTNESS[dimension]
        if order.index(written[dimension]) < order.index(floor[dimension]):
            raise ConfigError(f"{source} sets the {label} ({key}) looser than {against}")
        effective[dimension] = written[dimension]
    return effective


def _catalog_publisher(provenance: Mapping[str, Any]) -> CatalogPublisher:
    entry = provenance.get("catalog_publisher") or {}
    if not isinstance(entry, Mapping):
        raise ConfigError("image_policy.yaml provenance.catalog_publisher must be a mapping")
    default = CatalogPublisher()
    repository = str(entry.get("repository") or default.repository).strip()
    inherited = {
        name: getattr(default, name) for name in ("workflow", "ref", "runner", "profile_arn")
    }
    inherited["repository_id"] = default.repository_id if repository == default.repository else ""
    publisher = CatalogPublisher(
        repository=repository,
        **{name: str(entry.get(name) or value).strip() for name, value in inherited.items()},
    )
    if publisher.runner not in RUNNERS:
        raise ConfigError(
            "image_policy.yaml provenance.catalog_publisher.runner must be one of "
            f"{', '.join(RUNNERS)}"
        )
    return publisher


def _signature_policy(signed: Mapping[str, Any], verification: bool) -> SignaturePolicy:
    tenant_profiles = signed.get("tenant_profiles") or {}
    if not isinstance(tenant_profiles, dict):
        raise ConfigError("image_policy.yaml signatures.tenant_profiles maps each tenant to an ARN")
    signatures = SignaturePolicy(
        verification=verification,
        platform_profile=str(signed.get("platform_profile") or ""),
        tenant_profiles={str(k): str(v) for k, v in tenant_profiles.items()},
    )
    if signatures.verification and not signatures.platform_profile:
        raise ConfigError("image_policy.yaml signatures.verification needs platform_profile")
    return signatures


def parse_policy(raw: Mapping[str, Any]) -> ImagePolicy:
    source = "image_policy.yaml"
    scan = _mapping(raw, "scan", source)
    severity = str(scan.get("severity") or "HIGH").upper()
    if severity not in SEVERITIES:
        raise ConfigError(f"image_policy.yaml scan.severity must be one of {', '.join(SEVERITIES)}")
    preset_name = str(raw.get("preset") or "").strip()
    if preset_name and preset_name not in PRESETS:
        raise ConfigError(f"image_policy.yaml preset must be one of {', '.join(PRESETS)}")
    written = _written_trust(raw, source)
    if preset_name:
        preset = PRESETS[preset_name]
        floor = {
            "references": preset.references,
            "verification": preset.verification,
            "provenance": preset.provenance,
            "scan_gate": preset.scan_gate,
        }
        trust = _tightened(floor, written, source, f"the {preset_name} preset")
        default_source = preset.low_churn
    else:
        trust = {
            "references": DIGEST,
            "verification": False,
            "provenance": False,
            "scan_gate": OFF,
            **written,
        }
        default_source = LOCAL
    low_churn = str(_mapping(raw, "sources", source).get("low_churn") or default_source)
    if low_churn not in LOW_CHURN_SOURCES:
        raise ConfigError(
            f"image_policy.yaml sources.low_churn must be one of {', '.join(LOW_CHURN_SOURCES)}"
        )
    catalog_publisher = _catalog_publisher(_mapping(raw, "provenance", source))
    if trust["provenance"] and not catalog_publisher.profile_arn:
        raise ConfigError(
            "image_policy.yaml provenance.required needs provenance.catalog_publisher.profile_arn"
        )
    tenant_prefix = str(raw.get("tenant_prefix") or "").strip()
    if tenant_prefix and ("{tenant}" not in tenant_prefix or not tenant_prefix.endswith("/")):
        raise ConfigError("image_policy.yaml tenant_prefix must contain {tenant} and end with /")
    return ImagePolicy(
        catalog=_strings(raw, "catalog"),
        tenant_prefix=tenant_prefix,
        caches=_strings(raw, "caches"),
        registries=_strings(raw, "registries"),
        platform_registries=_strings(raw, "platform_registries"),
        scan_gate=trust["scan_gate"],
        severity=severity,
        signatures=_signature_policy(_mapping(raw, "signatures", source), trust["verification"]),
        preset=preset_name,
        references=trust["references"],
        low_churn_source=low_churn,
        provenance=ProvenancePolicy(
            required=trust["provenance"],
            catalog_publisher=catalog_publisher,
        ),
    )


def _tenant_publisher(provenance: Mapping[str, Any], source: str) -> TenantPublisher | None:
    """Return the publisher of the tenant's own images, or None when it requires no provenance.

    provenance.required governs the catalog images alone, and provenance.tenant_images governs
    the tenant's own images, so a tenant sets each independently.
    """
    misplaced = [key for key in _DECLARATION_KEYS if key in provenance]
    if misplaced:
        raise ConfigError(
            f"{source} sets provenance.{misplaced[0]}, which belongs under provenance.tenant_images"
        )
    images = _mapping(provenance, "tenant_images", f"{source} provenance")
    declared = {key: str(images.get(key) or "").strip() for key in _DECLARATION_KEYS}
    if not images.get("required"):
        if any(declared.values()):
            raise ConfigError(
                f"{source} declares a publisher in provenance.tenant_images without "
                "provenance.tenant_images.required: true, so the declaration would check nothing"
            )
        return None
    if not declared["repository"]:
        raise ConfigError(
            f"{source} provenance.tenant_images needs repository, the repository the tenant's "
            "provenance names"
        )
    default = TenantPublisher(repository=declared["repository"])
    return TenantPublisher(
        repository=declared["repository"],
        workflow=declared["workflow"],
        ref=declared["ref"],
        reusable_workflow=declared["reusable_workflow"] or default.reusable_workflow,
        reusable_ref=declared["reusable_ref"] or default.reusable_ref,
    )


def tighten_for_tenant(
    policy: ImagePolicy, raw: Mapping[str, Any], source: str = f"{TENANT_POLICY}.yaml"
) -> ImagePolicy:
    """Return the policy a tenant's image_policy_tenant.yaml tightens, or raise ConfigError.

    The file may tighten the trust dimensions and declare the publisher of the tenant's own
    images. It may not set the deployment's preset, low-churn source, or catalog publisher.
    """
    expected = current_config_version(TENANT_POLICY)
    if config_version(raw) != expected:
        raise ConfigError(f"{source} config_version must be {expected}")
    provenance = _mapping(raw, "provenance", source)
    deployment_only = (
        ("preset", "preset" in raw),
        ("sources.low_churn", "low_churn" in _mapping(raw, "sources", source)),
        ("provenance.catalog_publisher", "catalog_publisher" in provenance),
    )
    for key, present in deployment_only:
        if present:
            raise ConfigError(
                f"{source} may not set {key}, which only the deployment's image_policy.yaml sets"
            )
    floor = {
        "references": policy.references,
        "verification": policy.signatures.verification,
        "provenance": policy.provenance.required,
        "scan_gate": policy.scan_gate,
    }
    trust = _tightened(floor, _written_trust(raw, source), source, "the deployment's image policy")
    if trust["verification"] and not policy.signatures.platform_profile:
        raise ConfigError("image_policy.yaml signatures.verification needs platform_profile")
    return replace(
        policy,
        references=trust["references"],
        scan_gate=trust["scan_gate"],
        signatures=replace(policy.signatures, verification=trust["verification"]),
        provenance=replace(
            policy.provenance,
            required=trust["provenance"],
            tenant_publisher=_tenant_publisher(provenance, source),
        ),
    )


def _tenant_policy_path() -> Path | None:
    from services.integration.tenant_config import tenant_bundle_dir

    directory = tenant_bundle_dir()
    if directory is None:
        return None
    path = directory / f"{TENANT_POLICY}.yaml"
    return path if path.is_file() else None


_record_profiles_lock = threading.Lock()
_record_profiles_source: tuple[Any, Any] | None = None


def with_tenant_profiles(policy: ImagePolicy, profiles: Mapping[str, str]) -> ImagePolicy:
    """Return the policy with each tenant's signing profile replaced by the one the map names."""
    if not profiles:
        return policy
    tenant_profiles = {**policy.signatures.tenant_profiles, **profiles}
    return replace(policy, signatures=replace(policy.signatures, tenant_profiles=tenant_profiles))


def record_signing_profiles() -> dict[str, str]:
    """Return the signing profile each tenant registry record names.

    A tenant's own worker reads no registry, so it gets only its own profile, which the deploy
    renders from the tenant's record into its environment.
    """
    from scripts.config import get_settings

    from services.integration.registry_tenants import RegistryTenants, reads_registry

    global _record_profiles_source
    settings = get_settings()
    if not reads_registry(settings):
        if settings.tenant and settings.tenant_signing_profile:
            return {settings.tenant: settings.tenant_signing_profile}
        return {}
    with _record_profiles_lock:
        if _record_profiles_source is None or _record_profiles_source[0] is not settings:
            _record_profiles_source = (settings, RegistryTenants(settings, ()))
        tenants = _record_profiles_source[1]
    return {
        record.name: str(record.resources[SIGNING_PROFILE_RESOURCE])
        for record in tenants.records()
        if record.resources.get(SIGNING_PROFILE_RESOURCE)
    }


def load_policy(root: Path | None = None) -> ImagePolicy:
    """Load the platform's image policy, which every deployment has.

    Without an explicit root, the signing profiles of the tenant registry records replace the
    file's, and the tenant bundle's image_policy_tenant.yaml tightens it.
    """
    path = env_config_path(POLICY, root=root)
    if not path.exists():
        raise ConfigError(
            f"{path} is required. It names the registries a tenant pod may pull from. Copy "
            "image_policy.yaml.example to create it."
        )
    require_current_config(POLICY, root=root)
    policy = parse_policy(load_env_config(POLICY, root=root))
    if root is not None:
        return policy
    policy = with_tenant_profiles(policy, record_signing_profiles())
    tenant_path = _tenant_policy_path()
    if tenant_path is None:
        return policy
    raw = load_env_config(TENANT_POLICY, directory=tenant_path.parent)
    return tighten_for_tenant(policy, raw, source=str(tenant_path))


@dataclass(frozen=True)
class FindingException:
    """Accepts the listed findings, all from one cause, in one image digest until it expires."""

    image: str
    findings: tuple[str, ...]
    reason: str
    expires: date
    created: date | None = None
    requester: str = ""
    approver: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.findings, str):
            object.__setattr__(self, "findings", (self.findings,))

    def describe(self) -> str:
        return f"{', '.join(self.findings)} in {self.image}"

    def without(self, findings: Iterable[str]) -> FindingException | None:
        """Return the entry without the given findings, or None when it keeps none."""
        dropped = set(findings)
        kept = tuple(finding for finding in self.findings if finding not in dropped)
        return replace(self, findings=kept) if kept else None

    def to_entry(self) -> dict[str, Any]:
        listed: dict[str, Any] = (
            {"finding": self.findings[0]}
            if len(self.findings) == 1
            else {"findings": list(self.findings)}
        )
        entry: dict[str, Any] = {
            "image": self.image,
            **listed,
            "reason": self.reason,
            "created": self.created,
            "expires": self.expires,
            "requester": self.requester,
            "approver": self.approver,
        }
        return {key: value for key, value in entry.items() if value}


def _required_fields(scope: str) -> tuple[str, ...]:
    common = ("image", "reason", "created", "expires")
    return (*common, "requester", "approver") if scope == PLATFORM_SCOPE else common


def _date(value: Any, context: str, key: str) -> date:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ConfigError(f"{context} {key} must be a YYYY-MM-DD date") from exc


def exception_dates(entry: Mapping[str, Any], context: str) -> tuple[date, date]:
    """Return an exception's created and expires dates, refusing an expiry outside the window."""
    created = _date(entry["created"], context, "created")
    expires = _date(entry["expires"], context, "expires")
    if expires < created:
        raise ConfigError(f"{context} expires on {expires}, before it was created on {created}")
    if (expires - created).days > EXCEPTION_WINDOW_DAYS:
        raise ConfigError(
            f"{context} expires on {expires}, more than {EXCEPTION_WINDOW_DAYS} days after it "
            f"was created on {created}"
        )
    return created, expires


def parse_exception(
    entry: Any, *, scope: str = PLATFORM_SCOPE, context: str = "image_exceptions.yaml entry"
) -> FindingException:
    """Parse one entry, which needs every field its scope requires and a bounded expiry."""
    if scope not in EXCEPTION_SCOPES:
        raise ConfigError(f"the exception scope must be one of {', '.join(EXCEPTION_SCOPES)}")
    if not isinstance(entry, Mapping):
        raise ConfigError(f"{context} must be a mapping")
    missing = [key for key in _required_fields(scope) if not str(entry.get(key) or "").strip()]
    if missing:
        raise ConfigError(f"{context} needs {', '.join(missing)}")
    findings = _findings(entry, context)
    image = parse_reference(str(entry["image"]))
    if not image.digest:
        raise ConfigError(f"{context} image must carry an @sha256: digest")
    created, expires = exception_dates(entry, context)
    return FindingException(
        image=f"{image.name}@{image.digest}",
        findings=findings,
        reason=str(entry["reason"]).strip(),
        expires=expires,
        created=created,
        requester=str(entry.get("requester") or "").strip(),
        approver=str(entry.get("approver") or "").strip(),
    )


def _findings(entry: Mapping[str, Any], context: str) -> tuple[str, ...]:
    """Return the entry's finding IDs, from `finding` for one or `findings` for several."""
    if "finding" in entry and "findings" in entry:
        raise ConfigError(f"{context} names both finding and findings")
    raw = entry.get("findings", entry.get("finding"))
    listed = raw if isinstance(raw, list) else [raw]
    findings = tuple(str(item or "").strip() for item in listed)
    if not findings or not all(findings):
        raise ConfigError(f"{context} needs findings, a list of finding IDs")
    if len(set(findings)) != len(findings):
        raise ConfigError(f"{context} lists a finding more than once")
    return findings


def parse_exceptions(
    raw: Mapping[str, Any], *, scope: str = PLATFORM_SCOPE, source: str = "image_exceptions.yaml"
) -> tuple[FindingException, ...]:
    """Parse an image_exceptions.yaml of either scope, checking its version and every entry.

    The scanner, the pull gate, the review, and every writer share this parser. It checks the
    fields only, and `require_scope` checks which images the entries may name.
    """
    expected = current_config_version(EXCEPTIONS)
    if config_version(raw) != expected:
        raise ConfigError(f"{source} config_version must be {expected}")
    entries = raw.get("exceptions") or []
    if not isinstance(entries, list):
        raise ConfigError(f"{source} exceptions must be a list")
    parsed: list[FindingException] = []
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        context = f"{source} exceptions[{index}]"
        exception = parse_exception(entry, scope=scope, context=context)
        for finding in exception.findings:
            key = (exception.image, finding)
            if key in seen:
                raise ConfigError(f"{context} accepts {finding} in {exception.image} a second time")
            seen.add(key)
        parsed.append(exception)
    return tuple(parsed)


def require_new_entry(exception: FindingException, today: date) -> None:
    """Refuse an entry being written unless it was created today and expires within the window."""
    if exception.created != today:
        raise ConfigError(f"a new exception must be created on {today}, the day it is written")
    if exception.expires < today:
        raise ConfigError(f"the exception for {exception.describe()} expires before {today}")


def _under(name: str, prefix: str) -> bool:
    stem = prefix.rstrip("/")
    return name == stem or name.startswith(f"{stem}/")


def _any_tenant_prefix(policy: ImagePolicy) -> re.Pattern[str] | None:
    if not policy.tenant_prefix:
        return None
    head, _, tail = policy.tenant_prefix.partition("{tenant}")
    return re.compile(f"^{re.escape(head)}[^/]+{re.escape(tail)}")


def in_platform_scope(name: str, policy: ImagePolicy) -> bool:
    """Return whether the platform file may accept findings in the repository `name`."""
    if any(_matches(name, entry) for entry in policy.catalog):
        return True
    if name.split("/", 1)[0] not in policy.platform_registries:
        return False
    tenant_prefix = _any_tenant_prefix(policy)
    return tenant_prefix is None or tenant_prefix.match(name) is None


def in_tenant_scope(
    name: str, policy: ImagePolicy, tenant: str, mirrors: Mapping[str, str] | None = None
) -> bool:
    """Return whether a tenant's file may accept findings in the repository `name`.

    `mirrors` are the tenant's own registries.yaml mirrors. A mirror into a platform registry
    host widens nothing, so a tenant reaches only its own prefix inside the platform's hosts.
    """
    if in_platform_scope(name, policy):
        return False
    own_prefix = policy.tenant_prefix.replace("{tenant}", tenant) if tenant else ""
    if own_prefix and _matches(name, own_prefix):
        return True
    for upstream, location in (mirrors or {}).items():
        if location.split("/", 1)[0] in policy.platform_registries:
            continue
        if _under(name, upstream) or _under(name, location):
            return True
    return False


def require_scope(
    exceptions: Iterable[FindingException],
    scope: str,
    policy: ImagePolicy,
    *,
    tenant: str = "",
    mirrors: Mapping[str, str] | None = None,
    source: str = "image_exceptions.yaml",
) -> None:
    """Refuse the first entry that names an image outside the scope of the file's owner."""
    for index, exception in enumerate(exceptions):
        name = exception.image.partition("@")[0]
        if scope == PLATFORM_SCOPE:
            if in_platform_scope(name, policy):
                continue
            hosts = ", ".join(policy.platform_registries) or "no host"
            raise ConfigError(
                f"{source} exceptions[{index}] accepts {exception.describe()}, outside the "
                f"platform's scope. The platform file accepts findings only in the catalog and "
                f"in repositories under {hosts} outside the tenant prefix."
            )
        if in_tenant_scope(name, policy, tenant, mirrors):
            continue
        prefix = policy.tenant_prefix.replace("{tenant}", tenant) or "(none)"
        raise ConfigError(
            f"{source} exceptions[{index}] accepts {exception.describe()}, outside the scope of "
            f"tenant {tenant or '(none)'}. A tenant file accepts findings only in images under "
            f"{prefix} or under a mirror of the tenant's own registries.yaml outside the "
            "platform's registries."
        )


def load_exceptions() -> tuple[FindingException, ...]:
    """Return the entries the pull gate honours, the platform's and the run tenant's.

    Each file's entries are limited to its scope. A missing or unusable file contributes no
    entry, so every finding it would have accepted blocks.
    """
    from services.integration.image_exceptions import gate_exceptions

    return gate_exceptions()


def accepted(
    exceptions: Iterable[FindingException], image: ImageReference, finding: str, today: date
) -> FindingException | None:
    """Return the unexpired exception that accepts the finding in the image, if any."""
    key = f"{image.name}@{image.digest}"
    for exception in exceptions:
        if exception.image == key and finding in exception.findings and exception.expires >= today:
            return exception
    return None


@dataclass(frozen=True)
class AdmittedImage:
    """An image the policy admits, with the reference the pull resolves to and its kind."""

    requested: ImageReference
    resolved: ImageReference
    kind: str


def _mirrored(reference: ImageReference, mirrors: Mapping[str, str]) -> ImageReference:
    """Return the reference a registries.conf mirror sends the pull to, or the reference itself."""
    name = reference.name
    for upstream in sorted(mirrors, key=len, reverse=True):
        prefix = upstream.rstrip("/")
        if name == prefix or name.startswith(f"{prefix}/"):
            location = mirrors[upstream].rstrip("/") + name[len(prefix) :]
            registry, _, repository = location.partition("/")
            return ImageReference(registry, repository, reference.tag, reference.digest)
    return reference


def admits_mirror(location: str, policy: ImagePolicy, tenant: str) -> bool:
    """Return whether a registries.yaml mirror location may serve pulls under the policy."""
    name = location.rstrip("/")
    for entry, _ in policy.entries(tenant):
        if (entry.endswith("/") and f"{name}/".startswith(entry)) or name == entry.rstrip("/"):
            return True
    return name.split("/", 1)[0] not in policy.platform_registries


def admit(
    text: str,
    policy: ImagePolicy,
    tenant: str,
    mirrors: Mapping[str, str] | None = None,
    *,
    digest_required: bool = False,
) -> AdmittedImage:
    """Admit an image reference or raise ConfigError naming why the policy refuses it.

    A tag is admitted where the policy allows tags, unless digest_required, as for a pod image,
    which always names the digest its run resolved.
    """
    reference = parse_reference(text)
    if not reference.digest and digest_required:
        raise ConfigError(
            f"the image {text} carries no @sha256: digest, which every pod image needs, and the "
            "run recorded none for it at start"
        )
    if not reference.digest and policy.references == DIGEST:
        raise ConfigError(
            f"the image {text} carries no @sha256: digest, which the image policy requires"
        )
    resolved = _mirrored(reference, mirrors or {})
    for entry, kind in policy.entries(tenant):
        if _matches(resolved.name, entry):
            return AdmittedImage(reference, resolved, kind)
    if resolved is not reference and resolved.registry not in policy.platform_registries:
        return AdmittedImage(reference, resolved, REGISTRY)
    raise ConfigError(
        f"the image {text} comes from {resolved.name}, which image_policy.yaml does not admit "
        f"for tenant {tenant or '(none)'}"
    )


def configured_images(settings: Any) -> dict[str, str]:
    """Return every image the effective config names, keyed by where it is named."""
    from services.integration.repositories import load_repository_registry
    from services.integration.runtime_profiles import load_profiles, resolve_image
    from services.orchestration.checks.config import load_checks_configs
    from services.orchestration.gates.engine_source import IMAGE, load_gate_engine_configs

    images = {
        "GATE_ENGINE_BUILDER_IMAGE": settings.gate_engine_builder_image,
        "OPENHANDS_AGENT_SERVER_IMAGE": settings.openhands_agent_server_image,
        "SANDBOX_TLS_SIDECAR_IMAGE": settings.sandbox_tls_sidecar_image,
        "SEMGREP_IMAGE": settings.semgrep_image,
        "TRIVY_IMAGE": settings.trivy_image,
    }
    images.update(
        {f"RUNTIME_IMAGES {name}": image for name, image in settings.runtime_images.items()}
    )
    for engine in load_gate_engine_configs(settings):
        if engine.enabled and engine.mode == IMAGE and engine.image:
            images[f"gate engine {engine.name}"] = engine.image
    for repo, config in load_checks_configs().items():
        if config.image:
            images[f"checks of {repo}"] = resolve_image(config.image, settings)
    profiles = load_profiles()
    for repository in load_repository_registry(settings).repositories.values():
        profile = profiles.get(repository.profile) if repository.profile else None
        if profile is None:
            continue
        if profile.sandbox_image:
            images[f"profile {profile.name} sandbox"] = resolve_image(
                profile.sandbox_image, settings
            )
        checks_image = str((profile.checks or {}).get("image") or "")
        if checks_image:
            images[f"profile {profile.name} checks"] = resolve_image(checks_image, settings)
    return {where: image for where, image in images.items() if image}


def image_problems(settings: Any) -> list[str]:
    """Return why the effective config names an image the policy does not admit.

    Under signature verification the builder image, which verifies every other image, must name
    a digest. The tenant's own image_exceptions.yaml must parse and stay within the tenant's
    scope. Where the policy requires catalog provenance, each catalog image named by digest must
    carry a statement naming the catalog publisher. A registry that cannot serve the statements
    raises ProvenanceUnavailableError, which refuses nothing, so the bundle is checked again later.
    """
    from services.integration.image_exceptions import read_tenant
    from services.orchestration.gates import image_admission, registry_mirrors

    try:
        policy = load_policy()
        registries = registry_mirrors.current()
        read_tenant(settings, policy)
    except (ConfigError, registry_mirrors.RegistryConfigError) as exc:
        return [str(exc)]
    mirrors = dict(registries.mirrors) if registries else {}
    problems = []
    builder = settings.gate_engine_builder_image
    if policy.signatures.verification and builder and "@sha256:" not in builder:
        problems.append(
            f"GATE_ENGINE_BUILDER_IMAGE: the builder image {builder} runs notation verify for "
            "every other image, so under signature verification it must name an @sha256: "
            "digest, as inv publish-platform-images writes it"
        )
    for where, image in configured_images(settings).items():
        try:
            admitted = admit(image, policy, settings.tenant, mirrors)
        except ConfigError as exc:
            problems.append(f"{where}: {exc}")
            continue
        if admitted.kind != CATALOG or not admitted.requested.digest:
            continue
        try:
            image_admission.provenance_for(admitted, policy, settings.tenant)
        except image_admission.ImageRefusedError as exc:
            problems.append(f"{where}: {exc}")
    return problems
