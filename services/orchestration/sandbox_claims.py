"""SandboxClaims, the only way the platform's workers start a sandbox or builder pod.

The agent-sandbox controller turns each claim into a pod from the admin-written SandboxTemplate
behind the claimed warm pool, so a worker names a template and passes environment variables and
labels, and never writes a pod spec, execs into a pod, or deletes one. The template writer keeps
one template and one warm pool of zero replicas per image a tenant's runs may use.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from services.operator_remedy import with_remedy

GROUP = "extensions.agents.x-k8s.io"
VERSION = "v1beta1"
CLAIMS = "sandboxclaims"
TEMPLATES = "sandboxtemplates"
WARM_POOLS = "sandboxwarmpools"
FINISHED = "Finished"
READY = "Ready"
POD_SUCCEEDED = "PodSucceeded"
TEMPLATE_WAIT_SECONDS = 180.0
DELETE_WAIT_SECONDS = 120.0
WRITER_DEPLOYMENT = "deployment/sandbox-template-writer"
WRITER_NAMESPACE = "agentic-dev-platform"


class MissingTemplateError(RuntimeError):
    """No warm pool carries the pod a claim needs."""


def describe_missing_template(namespace: str, name: str, waited: float) -> str:
    return with_remedy(
        f"No sandbox template {name} exists in {namespace} after {int(waited)}s, so the pod it "
        "describes cannot be claimed.",
        f"Run `kubectl logs -n {WRITER_NAMESPACE} {WRITER_DEPLOYMENT}` to read why the template "
        "writer has not published it, then rerun the stage.",
    )


@dataclass(frozen=True)
class ClaimState:
    ready: bool = False
    finished: bool = False
    reason: str = ""
    message: str = ""
    pod_ips: tuple[str, ...] = ()
    service_fqdn: str = ""

    @property
    def succeeded(self) -> bool:
        return self.finished and self.reason == POD_SUCCEEDED


def state_of(claim: Mapping[str, Any]) -> ClaimState:
    status = claim.get("status") or {}
    conditions = {c.get("type"): c for c in status.get("conditions") or []}
    finished = conditions.get(FINISHED) or {}
    ready = conditions.get(READY) or {}
    return ClaimState(
        ready=ready.get("status") == "True",
        finished=finished.get("status") == "True",
        reason=finished.get("reason") or ready.get("reason") or "",
        message=finished.get("message") or ready.get("message") or "",
        pod_ips=tuple((status.get("sandbox") or {}).get("podIPs") or ()),
        service_fqdn=(status.get("sandbox") or {}).get("serviceFQDN") or "",
    )


@dataclass(frozen=True)
class ClaimRequest:
    name: str
    namespace: str
    warm_pool: str
    env: Mapping[str, str] = field(default_factory=dict)
    container_env: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    ttl_seconds_after_finished: int | None = None
    shutdown_time: datetime | None = None

    def manifest(self) -> dict[str, Any]:
        lifecycle: dict[str, Any] = {"shutdownPolicy": "Delete"}
        if self.ttl_seconds_after_finished is not None:
            lifecycle["ttlSecondsAfterFinished"] = self.ttl_seconds_after_finished
        if self.shutdown_time is not None:
            lifecycle["shutdownTime"] = self.shutdown_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        spec: dict[str, Any] = {"warmPoolRef": {"name": self.warm_pool}, "lifecycle": lifecycle}
        env = [{"name": key, "value": value} for key, value in self.env.items()]
        env += [
            {"name": key, "value": value, "containerName": container}
            for container, values in self.container_env.items()
            for key, value in values.items()
        ]
        if env:
            spec["env"] = env
        return {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "SandboxClaim",
            "metadata": {
                "name": self.name,
                "namespace": self.namespace,
                "labels": dict(self.labels),
            },
            "spec": spec,
        }


@dataclass(frozen=True)
class ListedClaim:
    name: str
    namespace: str
    labels: Mapping[str, str]
    uid: str
    warm_pool: str = ""


def _api_client(in_cluster: bool) -> Any:
    from kubernetes import client, config

    if in_cluster:
        config.load_incluster_config()
    else:
        config.load_kube_config()
    return client.ApiClient()


class SandboxClaims:
    """SandboxClaim create, read, list, and delete over the Kubernetes API."""

    def __init__(self, *, in_cluster: bool = True, api_client: Any = None) -> None:
        self._in_cluster = in_cluster
        self._api_client = api_client

    def _client(self) -> Any:
        if self._api_client is None:
            self._api_client = _api_client(self._in_cluster)
        return self._api_client

    def _custom(self) -> Any:
        from kubernetes import client

        return client.CustomObjectsApi(self._client())

    def _core(self) -> Any:
        from kubernetes import client

        return client.CoreV1Api(self._client())

    async def create(self, request: ClaimRequest) -> None:
        """Create the claim, replacing one an earlier attempt of the same job left behind."""
        from kubernetes.client.exceptions import ApiException

        custom = self._custom()
        create = custom.create_namespaced_custom_object
        args = (GROUP, VERSION, request.namespace, CLAIMS, request.manifest())
        try:
            await asyncio.to_thread(create, *args)
        except ApiException as exc:
            if exc.status != 409:
                raise
            await self.delete(request.namespace, request.name, wait=True)
            await asyncio.to_thread(create, *args)

    async def get(self, namespace: str, name: str) -> ClaimState | None:
        from kubernetes.client.exceptions import ApiException

        try:
            claim = await asyncio.to_thread(
                self._custom().get_namespaced_custom_object, GROUP, VERSION, namespace, CLAIMS, name
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return state_of(claim)

    async def delete(
        self,
        namespace: str,
        name: str,
        *,
        uid: str = "",
        wait: bool = False,
        timeout: float = DELETE_WAIT_SECONDS,
    ) -> bool:
        """Delete the claim and, through the controller, its pod.

        Return False when the claim is gone, or when a uid is given and the name now holds another
        claim, which a retry of the same job creates under the same name.
        """
        from kubernetes import client
        from kubernetes.client.exceptions import ApiException

        options = client.V1DeleteOptions(
            propagation_policy="Foreground",
            preconditions=client.V1Preconditions(uid=uid) if uid else None,
        )
        try:
            await asyncio.to_thread(
                self._custom().delete_namespaced_custom_object,
                GROUP,
                VERSION,
                namespace,
                CLAIMS,
                name,
                body=options,
            )
        except ApiException as exc:
            if exc.status in (404, 409):
                return False
            raise
        loop = asyncio.get_running_loop()
        started = loop.time()
        while wait and await self.get(namespace, name) is not None:
            if loop.time() - started >= timeout:
                raise TimeoutError(
                    f"sandbox claim {namespace}/{name} still present after {timeout}s"
                )
            await asyncio.sleep(1.0)
        return True

    async def list(self, namespace: str, label_selector: str = "") -> list[ListedClaim]:
        listing = await asyncio.to_thread(
            self._custom().list_namespaced_custom_object,
            GROUP,
            VERSION,
            namespace,
            CLAIMS,
            label_selector=label_selector,
        )
        return [
            ListedClaim(
                name=item["metadata"]["name"],
                namespace=namespace,
                labels=item["metadata"].get("labels") or {},
                uid=item["metadata"].get("uid", ""),
                warm_pool=((item.get("spec") or {}).get("warmPoolRef") or {}).get("name", ""),
            )
            for item in listing.get("items", [])
        ]

    async def pool_exists(self, namespace: str, name: str) -> bool:
        from kubernetes.client.exceptions import ApiException

        try:
            await asyncio.to_thread(
                self._custom().get_namespaced_custom_object,
                GROUP,
                VERSION,
                namespace,
                WARM_POOLS,
                name,
            )
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def wait_for_pool(
        self,
        namespace: str,
        name: str,
        *,
        timeout: float = TEMPLATE_WAIT_SECONDS,
        poll: float = 5.0,
    ) -> None:
        """Wait for the writer to publish the warm pool, which follows a publish within a minute."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        while not await self.pool_exists(namespace, name):
            waited = loop.time() - started
            if waited >= timeout:
                raise MissingTemplateError(describe_missing_template(namespace, name, waited))
            await asyncio.sleep(poll)

    async def pod_status(self, namespace: str, name: str) -> Mapping[str, Any] | None:
        """Return the status of the claim's pod, which carries the claim's name, if it exists."""
        from kubernetes.client.exceptions import ApiException

        try:
            pod = await asyncio.to_thread(self._core().read_namespaced_pod, name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return self._client().sanitize_for_serialization(pod).get("status") or {}
