"""Kubernetes reads, deletes, scaling, restarts, rollout waits, and Jobs over the API.

Every call goes through the official client to the path of its kind and returns the server's JSON
unchanged, as `kubectl -o json` prints it. A manifest apply and a kustomize render stay with
kubectl, whose client-side apply owns the fields of every platform object.
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"
POLL_SECONDS = 2.0
NOT_FOUND = 404


@dataclass(frozen=True)
class Kind:
    group_version: str
    plural: str
    namespaced: bool = True

    def path(self, namespace: str = "", name: str = "") -> str:
        base = "/api/v1" if self.group_version == "v1" else f"/apis/{self.group_version}"
        scope = f"/namespaces/{namespace}" if self.namespaced and namespace else ""
        return f"{base}{scope}/{self.plural}{f'/{name}' if name else ''}"


KINDS = {
    "pod": Kind("v1", "pods"),
    "secret": Kind("v1", "secrets"),
    "configmap": Kind("v1", "configmaps"),
    "service": Kind("v1", "services"),
    "serviceaccount": Kind("v1", "serviceaccounts"),
    "persistentvolumeclaim": Kind("v1", "persistentvolumeclaims"),
    "persistentvolume": Kind("v1", "persistentvolumes", namespaced=False),
    "namespace": Kind("v1", "namespaces", namespaced=False),
    "node": Kind("v1", "nodes", namespaced=False),
    "deployment": Kind("apps/v1", "deployments"),
    "job": Kind("batch/v1", "jobs"),
    "cronjob": Kind("batch/v1", "cronjobs"),
    "ingress": Kind("networking.k8s.io/v1", "ingresses"),
    "networkpolicy": Kind("networking.k8s.io/v1", "networkpolicies"),
    "clusternetworkpolicy": Kind(
        "networking.k8s.aws/v1alpha1", "clusternetworkpolicies", namespaced=False
    ),
    "secretproviderclass": Kind("secrets-store.csi.x-k8s.io/v1", "secretproviderclasses"),
    "event": Kind("v1", "events"),
}


ALIASES = {
    **{resource.plural: name for name, resource in KINDS.items()},
    "pvc": "persistentvolumeclaim",
    "pv": "persistentvolume",
    "events": "event",
    "clusternetworkpolicies.networking.k8s.aws": "clusternetworkpolicy",
}


class KubeError(RuntimeError):
    """The API server refused a request, or a wait ran out."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def kind(name: str) -> Kind:
    key = name.lower()
    resource = KINDS.get(ALIASES.get(key, key))
    if resource is None:
        raise KubeError(f"no API path is known for the kind {name}")
    return resource


def deployment_rollout(deployment: Mapping[str, Any]) -> tuple[bool, str]:
    """Return whether a Deployment finished its rollout, and why not, by kubectl's rules."""
    metadata, spec = deployment.get("metadata") or {}, deployment.get("spec") or {}
    status = deployment.get("status") or {}
    name = metadata.get("name", "")
    if metadata.get("generation", 0) > status.get("observedGeneration", 0):
        return False, f"waiting for deployment {name} spec update to be observed"
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Progressing" and (
            condition.get("reason") == "ProgressDeadlineExceeded"
        ):
            raise KubeError(f"deployment {name} exceeded its progress deadline")
    wanted = spec.get("replicas", 1)
    updated = status.get("updatedReplicas", 0)
    if updated < wanted:
        return False, f"{updated} of {wanted} updated replicas are available"
    if status.get("replicas", 0) > updated:
        return False, f"{status.get('replicas', 0) - updated} old replicas are pending termination"
    if status.get("availableReplicas", 0) < updated:
        return (
            False,
            f"{status.get('availableReplicas', 0)} of {updated} updated replicas are available",
        )
    return True, f"deployment {name} successfully rolled out"


class Kube:
    """One cluster's API, through a client the caller configured."""

    def __init__(self, api_client: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._api = api_client
        self._clock = clock

    @classmethod
    def from_kubeconfig(cls, context: str = "") -> Kube:
        from kubernetes import config

        try:
            return cls(config.new_client_from_config(context=context or None))
        except config.ConfigException as exc:
            raise KubeError(f"kubeconfig: {exc}") from exc

    @classmethod
    def with_token(cls, server: str, certificate_authority: str, token: Callable[[], str]) -> Kube:
        """Return a client that calls `token` for a fresh bearer token before each expires."""
        import base64

        from kubernetes import client

        ca = Path(tempfile.mkdtemp(prefix="kube-ca-")) / "ca.crt"
        ca.write_bytes(base64.b64decode(certificate_authority))
        configuration: Any = client.Configuration()
        configuration.host = server
        configuration.ssl_ca_cert = str(ca)

        def refresh(config: Any) -> None:
            config.api_key["authorization"] = token()

        # The client sends the key, and calls the refresh hook, only once api_key holds it.
        configuration.api_key["authorization"] = token()
        configuration.api_key_prefix["authorization"] = "Bearer"
        configuration.refresh_api_key_hook = refresh
        return cls(client.ApiClient(configuration))

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Any = None,
        content_type: str = "application/json",
        raw: bool = False,
    ) -> Any:
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        try:
            response = self._api.call_api(
                path,
                method,
                query_params=list((query or {}).items()),
                header_params={"Content-Type": content_type, "Accept": "application/json"},
                body=body,
                auth_settings=["BearerToken"],
                _preload_content=False,
                _return_http_data_only=True,
            )
        except ApiException as exc:
            try:
                message = json.loads(exc.body or "{}").get("message") or exc.reason
            except ValueError:
                message = exc.body or exc.reason
            raise KubeError(f"{method} {path}: {message}", exc.status or 0) from exc
        except HTTPError as exc:
            raise KubeError(f"{method} {path}: {exc}") from exc
        text = (response.data or b"").decode("utf-8", "replace")
        if raw:
            return text
        return json.loads(text) if text else None

    def get(self, kind_name: str, name: str, namespace: str = "") -> dict[str, Any] | None:
        """Return the object, or None when it does not exist, as `--ignore-not-found` does."""
        try:
            return self.request("GET", kind(kind_name).path(namespace, name))
        except KubeError as exc:
            if exc.status == NOT_FOUND:
                return None
            raise

    def list(
        self, kind_name: str, namespace: str = "", *, selector: str = ""
    ) -> list[dict[str, Any]]:
        """List the kind in one namespace, or in every namespace without one."""
        query = {"labelSelector": selector} if selector else None
        return self.request("GET", kind(kind_name).path(namespace), query=query)["items"]

    def create(self, document: Mapping[str, Any], namespace: str = "") -> dict[str, Any]:
        resource = kind(document["kind"])
        target = namespace or (document.get("metadata") or {}).get("namespace", "")
        return self.request("POST", resource.path(target), body=dict(document))

    def delete(
        self,
        kind_name: str,
        name: str,
        namespace: str = "",
        *,
        wait: float = 0.0,
    ) -> bool:
        """Delete the object in the background, as kubectl does. Return False when it was gone.

        With `wait`, return once the object is gone, or raise after that many seconds.
        """
        path = kind(kind_name).path(namespace, name)
        try:
            self.request("DELETE", path, body={"propagationPolicy": "Background"})
        except KubeError as exc:
            if exc.status == NOT_FOUND:
                return False
            raise
        deadline = self._clock() + wait
        while wait and self.get(kind_name, name, namespace) is not None:
            if self._clock() >= deadline:
                raise KubeError(f"{kind_name} {namespace}/{name} still exists after {wait:.0f}s")
            time.sleep(POLL_SECONDS)
        return True

    def patch(
        self, kind_name: str, name: str, namespace: str, patch: Mapping[str, Any], *, sub: str = ""
    ) -> Any:
        path = kind(kind_name).path(namespace, name) + (f"/{sub}" if sub else "")
        return self.request(
            "PATCH", path, body=dict(patch), content_type="application/merge-patch+json"
        )

    def scale(self, kind_name: str, name: str, namespace: str, replicas: int) -> None:
        self.patch(kind_name, name, namespace, {"spec": {"replicas": replicas}}, sub="scale")

    def restart(self, name: str, namespace: str, *, now: datetime | None = None) -> None:
        """Restart a Deployment's pods, as `kubectl rollout restart` does."""
        stamp = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
        patch = {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: stamp}}}}}
        self.patch("deployment", name, namespace, patch)

    def wait_rollout(self, name: str, namespace: str, timeout: float) -> str:
        """Wait for a Deployment's rollout to finish, as `kubectl rollout status` does."""
        deadline = self._clock() + timeout
        while True:
            deployment = self.get("deployment", name, namespace)
            if deployment is None:
                raise KubeError(f"deployment {namespace}/{name} does not exist", NOT_FOUND)
            done, detail = deployment_rollout(deployment)
            if done:
                return detail
            if self._clock() >= deadline:
                raise KubeError(
                    f"deployment {namespace}/{name} did not roll out within {timeout:.0f}s: "
                    f"{detail}"
                )
            time.sleep(POLL_SECONDS)

    def logs(
        self, pod: str, namespace: str, *, container: str = "", tail: int | None = None
    ) -> str:
        query = {}
        if container:
            query["container"] = container
        if tail is not None:
            query["tailLines"] = str(tail)
        return self.request("GET", kind("pod").path(namespace, pod) + "/log", query=query, raw=True)
