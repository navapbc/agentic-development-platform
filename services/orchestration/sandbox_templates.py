"""SandboxTemplates and warm pools, one per distinct pod a worker may claim.

A claim names a warm pool and cannot change the pod its template describes, so each pod spec a
worker needs is published as one template with a warm pool of zero replicas. Both are named by a
hash of the pod spec. The worker computes the name from the manifest it builds, and the template
writer from the same builder and settings, so a claim reaches exactly the pod the worker would
have created, and a pod spec no template carries has no pool to claim.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from services.orchestration.sandbox_claims import GROUP, TEMPLATES, VERSION, WARM_POOLS, _api_client

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
WRITER = "sandbox-template-writer"
MANAGED_SELECTOR = f"{MANAGED_BY_LABEL}={WRITER}"
HASH_LENGTH = 16


@dataclass(frozen=True)
class PodTemplate:
    """A pod spec and labels a claim can start, named by their hash.

    With ``service``, the controller gives each claimed sandbox a headless Service named after the
    claim, and the claim reports ready only once that Service exists.
    """

    prefix: str
    body: Mapping[str, Any]
    service: bool = False

    @property
    def name(self) -> str:
        hashed = {**self.body, "service": True} if self.service else self.body
        canonical = json.dumps(hashed, sort_keys=True, separators=(",", ":"))
        return f"{self.prefix}-{hashlib.sha256(canonical.encode()).hexdigest()[:HASH_LENGTH]}"

    def template(self, namespace: str) -> dict[str, Any]:
        return {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "SandboxTemplate",
            "metadata": {"name": self.name, "namespace": namespace, "labels": _managed()},
            "spec": {
                "podTemplate": deepcopy(dict(self.body)),
                "networkPolicyManagement": "Unmanaged",
                "envVarsInjectionPolicy": "Allowed",
                **({"service": True} if self.service else {}),
            },
        }

    def warm_pool(self, namespace: str) -> dict[str, Any]:
        return warm_pool(self.name, namespace)


def warm_pool(name: str, namespace: str) -> dict[str, Any]:
    """Return the zero-replica warm pool of the template the name names."""
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "SandboxWarmPool",
        "metadata": {"name": name, "namespace": namespace, "labels": _managed()},
        "spec": {"replicas": 0, "sandboxTemplateRef": {"name": name}},
    }


def _managed() -> dict[str, str]:
    return {MANAGED_BY_LABEL: WRITER, "app.kubernetes.io/part-of": "agentic-dev-platform"}


def pod_template(prefix: str, manifest: Mapping[str, Any], *, service: bool = False) -> PodTemplate:
    """Return the template of a pod manifest, which keeps its labels and spec and drops its name."""
    labels = dict(manifest.get("metadata", {}).get("labels") or {})
    body = {"metadata": {"labels": labels}, "spec": deepcopy(manifest["spec"])}
    return PodTemplate(prefix, body, service=service)


class SandboxTemplates:
    """Template and warm pool writes over the Kubernetes API, which only the writer holds."""

    def __init__(self, *, in_cluster: bool = True, api_client: Any = None) -> None:
        self._in_cluster = in_cluster
        self._api_client = api_client

    def _custom(self) -> Any:
        from kubernetes import client

        if self._api_client is None:
            self._api_client = _api_client(self._in_cluster)
        return client.CustomObjectsApi(self._api_client)

    async def apply(self, namespace: str, template: PodTemplate) -> None:
        """Create the template and its pool, leaving existing ones, which the name pins, as is."""
        await self._create(namespace, TEMPLATES, template.template(namespace))
        await self._create(namespace, WARM_POOLS, template.warm_pool(namespace))

    async def _create(self, namespace: str, plural: str, body: dict[str, Any]) -> None:
        from kubernetes.client.exceptions import ApiException

        try:
            await asyncio.to_thread(
                self._custom().create_namespaced_custom_object,
                GROUP,
                VERSION,
                namespace,
                plural,
                body,
            )
        except ApiException as exc:
            if exc.status != 409:
                raise

    async def names(self, namespace: str) -> set[str]:
        """Return the names of the writer's templates in the namespace."""
        listing = await asyncio.to_thread(
            self._custom().list_namespaced_custom_object,
            GROUP,
            VERSION,
            namespace,
            TEMPLATES,
            label_selector=MANAGED_SELECTOR,
        )
        return {item["metadata"]["name"] for item in listing.get("items", [])}

    async def scale_to_zero(self, namespace: str) -> list[str]:
        """Return the writer's warm pools in the namespace that held replicas, now at zero.

        The writer's role may create and delete warm pools but not patch them, so a pool is
        scaled by replacing it with one of zero replicas.
        """
        listing = await asyncio.to_thread(
            self._custom().list_namespaced_custom_object,
            GROUP,
            VERSION,
            namespace,
            WARM_POOLS,
            label_selector=MANAGED_SELECTOR,
        )
        scaled = sorted(
            item["metadata"]["name"]
            for item in listing.get("items", [])
            if (item.get("spec") or {}).get("replicas")
        )
        for name in scaled:
            await self._delete(namespace, WARM_POOLS, name)
            await self._create(namespace, WARM_POOLS, warm_pool(name, namespace))
        return scaled

    async def delete(self, namespace: str, name: str) -> None:
        for plural in (WARM_POOLS, TEMPLATES):
            await self._delete(namespace, plural, name)

    async def _delete(self, namespace: str, plural: str, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        try:
            await asyncio.to_thread(
                self._custom().delete_namespaced_custom_object,
                GROUP,
                VERSION,
                namespace,
                plural,
                name,
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
