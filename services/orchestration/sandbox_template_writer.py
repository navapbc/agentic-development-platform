"""Publish the SandboxTemplates and warm pools each tenant's runs claim.

The writer is the only identity that writes templates, and it writes them only into the tenants'
sandbox namespaces, so a worker can start no pod but one the writer described. Each pass reads
every tenant's latest bundle, and for that tenant writes:

- the builder pods the gate, checks, scanner, and image verification jobs run, from the platform
  builder image;
- one agent sandbox pod for each sandbox image the platform settings and the tenant's profiles
  name.

Every image is pinned to the digest its tag names now, the same resolution a run records at its
start, and admitted by the tenant's image policy before its template is written. The scan,
provenance, and signature checks still run before each claim. A template the latest bundles no
longer name is deleted once it has gone unnamed and unclaimed for the retention period, which
covers a worker that keeps an older bundle active because it refused a newer one.

The tenants are those TENANTS lists joined with the tenant registry. Only an active tenant has
templates written. A disabled tenant keeps its templates with every warm pool at zero replicas,
and a removed tenant has every template deleted.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import tempfile
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from services.integration.credentials import ConfigError

log = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0
RETENTION_SECONDS = 7 * 24 * 3600.0
LOG = "[sandbox-template-writer]"


@dataclass(frozen=True)
class TenantTemplates:
    tenant: str
    namespace: str
    templates: tuple[Any, ...]


async def pinned_references(references: Iterable[str]) -> list[str]:
    """Pin each tagged reference to the digest its tag names now, as a run does at its start."""
    from services.integration.image_resolution import resolve_digests

    ordered = list(dict.fromkeys(references))
    resolved = await resolve_digests(ordered)
    return [resolved.get(reference, reference) for reference in ordered]


def sandbox_image_references(settings: Any) -> list[str]:
    """Return the platform sandbox image and each one a repository's profile assigns."""
    from services.integration.repositories import load_repository_registry
    from services.integration.runtime_profiles import load_profiles, resolve_image

    profiles = load_profiles()
    images = [settings.openhands_agent_server_image]
    for repository in load_repository_registry(settings).repositories.values():
        profile = profiles.get(repository.profile) if repository.profile else None
        if profile is None or not profile.sandbox_image:
            continue
        try:
            images.append(resolve_image(profile.sandbox_image, settings))
        except ConfigError as exc:
            log.warning(
                "%s repository %s has no usable sandbox image: %s", LOG, repository.name, exc
            )
    return [image for image in dict.fromkeys(images) if image]


def admitted(images: Iterable[str], tenant: str) -> list[str]:
    """Return the images the tenant's image policy admits as pod images, logging each refusal."""
    from services.integration.image_policy import admit, load_policy
    from services.orchestration.gates import registry_mirrors

    policy = load_policy()
    config = registry_mirrors.current()
    mirrors = dict(config.mirrors) if config else {}
    kept = []
    for image in images:
        try:
            admit(image, policy, tenant, mirrors, digest_required=True)
        except ConfigError as exc:
            log.warning("%s tenant %s: no template for %s: %s", LOG, tenant, image, exc)
            continue
        kept.append(image)
    return kept


def builder_templates(settings: Any, namespace: str, builder_image: str) -> list[Any]:
    """Return the builder pods every job claims, for gates and checks, as either account."""
    from services.orchestration.gates.claim_ops import BUILDER_PREFIX
    from services.orchestration.gates.image_admission import (
        VERIFIER_SERVICE_ACCOUNT,
        pod_service_account,
    )
    from services.orchestration.gates.pod_runner import (
        CHECKS_POD_RESOURCES,
        DEFAULT_POD_RESOURCES,
        build_pod_manifest,
    )
    from services.orchestration.sandbox_templates import pod_template

    accounts = dict.fromkeys([pod_service_account(), VERIFIER_SERVICE_ACCOUNT])
    return [
        pod_template(
            BUILDER_PREFIX,
            build_pod_manifest(
                "template",
                namespace,
                builder_image,
                resources,
                node_pool=settings.sandbox_node_pool,
                service_account=account,
            ),
        )
        for resources in (DEFAULT_POD_RESOURCES, CHECKS_POD_RESOURCES)
        for account in accounts
    ]


def agent_templates(settings: Any, namespace: str, images: Iterable[str]) -> list[Any]:
    from openhands.runtime.provisioner import SandboxSpec, WorkspaceBinding, sandbox_template

    return [
        sandbox_template(
            SandboxSpec(
                execution_id="template",
                image=image,
                runtime_class=settings.openhands_runtime_class,
                namespace=namespace,
                server_port=settings.openhands_server_port,
                workspace=WorkspaceBinding(mount_path=settings.sandbox_workspace_mount_path),
                node_pool=settings.sandbox_node_pool,
                tls_sidecar_image=settings.sandbox_tls_sidecar_image,
            )
        )
        for image in images
    ]


async def tenant_templates(settings: Any, tenant: str, store_root: Path) -> TenantTemplates:
    """Return the templates the tenant's latest bundle and the platform settings describe."""
    from scripts.tenant_render import sandbox_namespace

    from services.integration.tenant_config import BundleStore, pinned, tenant_source

    source = tenant_source(settings, tenant)
    identity = await asyncio.to_thread(source.latest)
    if not identity.files:
        raise ConfigError(f"{source.location} holds no published bundle of tenant {tenant}")
    store = BundleStore(store_root, tenant)
    path = store.get(identity) or store.put(await asyncio.to_thread(source.fetch, identity))
    namespace = sandbox_namespace(tenant)
    with pinned(path, identity):
        references = sandbox_image_references(settings)
        pinned_images = await pinned_references([settings.gate_engine_builder_image, *references])
        builder_image, sandbox_images = pinned_images[0], pinned_images[1:]
        templates = []
        if admitted([builder_image], tenant):
            templates += builder_templates(settings, namespace, builder_image)
        # Every agent pod serves its agent server through the TLS sidecar, so a tenant whose
        # policy refuses the sidecar image gets no agent template and its runs cannot start one.
        if admitted([settings.sandbox_tls_sidecar_image], tenant):
            templates += agent_templates(settings, namespace, admitted(sandbox_images, tenant))
    return TenantTemplates(tenant=tenant, namespace=namespace, templates=tuple(templates))


@dataclass
class TemplateWriter:
    settings: Any
    templates: Any
    claims: Any
    store_root: Path
    retention_seconds: float = RETENTION_SECONDS
    clock: Any = time.monotonic
    _unused_since: dict[tuple[str, str], float] = field(default_factory=dict)
    _tenants: Any = field(init=False)

    def __post_init__(self) -> None:
        from services.integration.registry_tenants import RegistryTenants
        from services.orchestration.task_queues import tenant_names

        self._tenants = RegistryTenants(self.settings, tenant_names(self.settings))

    async def reconcile(self) -> list[str]:
        """Reconcile every tenant by its state and return the failures.

        An active tenant has its templates written and the expired ones collected, a disabled
        tenant has its warm pools held at zero, and a removed tenant has its templates deleted.
        """
        from scripts.tenant_registry import State

        listed = await asyncio.to_thread(self._tenants.merged)
        removed = await asyncio.to_thread(self._tenants.removed)
        passes = [
            (tenant.name, self._write if tenant.desired_state == State.ACTIVE else self._hold)
            for tenant in listed
        ]
        passes += [(tenant, self._delete_all) for tenant in removed]
        failures = []
        for tenant, reconcile_tenant in passes:
            try:
                await reconcile_tenant(tenant)
            except Exception as exc:  # noqa: BLE001 - one tenant's failure must not stop the others
                log.error("%s tenant %s: %s", LOG, tenant, exc)
                failures.append(f"{tenant}: {exc}")
        return failures

    async def _write(self, tenant: str) -> None:
        await self._apply(await tenant_templates(self.settings, tenant, self.store_root))

    async def _hold(self, tenant: str) -> None:
        from scripts.tenant_render import sandbox_namespace

        namespace = sandbox_namespace(tenant)
        for name in await self.templates.scale_to_zero(namespace):
            log.info(
                "%s scaled the warm pool %s/%s of disabled tenant %s to zero",
                LOG,
                namespace,
                name,
                tenant,
            )

    async def _delete_all(self, tenant: str) -> None:
        from scripts.tenant_render import sandbox_namespace

        namespace = sandbox_namespace(tenant)
        for name in await self.templates.names(namespace):
            await self.templates.delete(namespace, name)
            self._unused_since.pop((namespace, name), None)
            log.info(
                "%s deleted the template %s/%s of removed tenant %s", LOG, namespace, name, tenant
            )

    async def _apply(self, desired: TenantTemplates) -> None:
        namespace = desired.namespace
        names = {template.name for template in desired.templates}
        for template in desired.templates:
            await self.templates.apply(namespace, template)
        claimed = {claim.warm_pool for claim in await self.claims.list(namespace)}
        now = self.clock()
        for name in await self.templates.names(namespace):
            key = (namespace, name)
            if name in names or name in claimed:
                self._unused_since.pop(key, None)
                continue
            since = self._unused_since.setdefault(key, now)
            if now - since >= self.retention_seconds:
                await self.templates.delete(namespace, name)
                self._unused_since.pop(key, None)
                log.info("%s deleted the unused template %s/%s", LOG, namespace, name)


async def run(writer: TemplateWriter, interval: float, *, once: bool = False) -> int:
    while True:
        failures = await writer.reconcile()
        if once:
            return 1 if failures else 0
        await asyncio.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    from scripts.config import get_settings

    from services.orchestration.sandbox_claims import SandboxClaims
    from services.orchestration.sandbox_templates import SandboxTemplates

    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--interval", type=float, default=INTERVAL_SECONDS)
    parser.add_argument("--once", action="store_true", help="Run one pass and exit.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    in_cluster = settings.openhands_in_cluster
    writer = TemplateWriter(
        settings=settings,
        templates=SandboxTemplates(in_cluster=in_cluster),
        claims=SandboxClaims(in_cluster=in_cluster),
        store_root=Path(tempfile.gettempdir()) / "sandbox-template-writer",
    )
    return asyncio.run(run(writer, args.interval, once=args.once))


if __name__ == "__main__":
    raise SystemExit(main())
