from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from kubernetes.client.exceptions import ApiException
from scripts import kube_api
from scripts.kube_api import Kube, KubeError, deployment_rollout
from urllib3.exceptions import MaxRetryError


class _ApiClient:
    """Answers each call from the queue of responses, an object, an exception, or None."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def call_api(self, path, method, **_):
        self.calls.append((method, path))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        body = b"" if response is None else json.dumps(response).encode()
        return SimpleNamespace(data=body)


def _not_found() -> ApiException:
    error = ApiException(status=404, reason="Not Found")
    error.body = json.dumps({"message": 'pods "gone" not found'})
    return error


def _deployment(**status: int) -> dict[str, Any]:
    return {
        "metadata": {"name": "web", "generation": 2},
        "spec": {"replicas": 2},
        "status": {"observedGeneration": 2, **status},
    }


@pytest.mark.parametrize(
    ("deployment", "detail"),
    [
        (
            {**_deployment(), "status": {"observedGeneration": 1}},
            "waiting for deployment web spec update to be observed",
        ),
        (_deployment(updatedReplicas=1), "1 of 2 updated replicas are available"),
        (
            _deployment(updatedReplicas=2, replicas=3),
            "1 old replicas are pending termination",
        ),
        (
            _deployment(updatedReplicas=2, replicas=2, availableReplicas=1),
            "1 of 2 updated replicas are available",
        ),
    ],
)
def test_a_rollout_waits_by_the_rules_kubectl_rollout_status_follows(deployment, detail) -> None:
    assert deployment_rollout(deployment) == (False, detail)


def test_a_rollout_with_every_updated_replica_available_is_done() -> None:
    done = _deployment(updatedReplicas=2, replicas=2, availableReplicas=2)

    assert deployment_rollout(done) == (True, "deployment web successfully rolled out")


def test_a_rollout_past_its_progress_deadline_fails() -> None:
    stuck = _deployment(updatedReplicas=1)
    stuck["status"]["conditions"] = [{"type": "Progressing", "reason": "ProgressDeadlineExceeded"}]

    with pytest.raises(KubeError, match="exceeded its progress deadline"):
        deployment_rollout(stuck)


def test_a_missing_object_reads_as_none_and_its_delete_as_false() -> None:
    kube = Kube(_ApiClient(_not_found(), _not_found()))

    assert kube.get("pod", "gone", "ns") is None
    assert kube.delete("pod", "gone", "ns") is False


def test_a_refused_request_carries_the_server_message_and_status() -> None:
    refused = ApiException(status=403, reason="Forbidden")
    refused.body = json.dumps({"message": "secrets is forbidden"})

    with pytest.raises(KubeError, match="secrets is forbidden") as error:
        Kube(_ApiClient(refused)).get("secret", "s", "ns")

    assert error.value.status == 403


def test_an_unreachable_server_raises_a_kube_error() -> None:
    unreachable = MaxRetryError(
        cast(Any, None), "/api/v1/nodes", ConnectionRefusedError("connection refused")
    )

    with pytest.raises(KubeError, match="GET /api/v1/nodes"):
        Kube(_ApiClient(unreachable)).list("node")


def test_a_missing_context_raises_a_kube_error(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config"
    config.write_text("apiVersion: v1\nkind: Config\ncontexts: []\nclusters: []\nusers: []\n")
    monkeypatch.setenv("KUBECONFIG", str(config))

    with pytest.raises(KubeError, match="kubeconfig"):
        Kube.from_kubeconfig("absent")


def test_a_delete_with_a_wait_returns_once_the_object_is_gone(monkeypatch) -> None:
    monkeypatch.setattr(kube_api.time, "sleep", lambda seconds: None)
    api = _ApiClient(None, {"metadata": {}}, _not_found())

    assert Kube(api).delete("job", "run", "ns", wait=30) is True
    assert [method for method, _ in api.calls] == ["DELETE", "GET", "GET"]


def test_a_delete_with_a_wait_raises_when_the_object_outlives_it(monkeypatch) -> None:
    monkeypatch.setattr(kube_api.time, "sleep", lambda seconds: None)
    clock = iter([0.0, 10.0, 31.0])
    api = _ApiClient(None, {"metadata": {}}, {"metadata": {}})

    with pytest.raises(KubeError, match="still exists after 30s"):
        Kube(api, clock=lambda: next(clock)).delete("job", "run", "ns", wait=30)


@pytest.mark.parametrize(
    ("kind", "namespace", "name", "path"),
    [
        ("deployments", "ns", "web", "/apis/apps/v1/namespaces/ns/deployments/web"),
        ("pvc", "ns", "", "/api/v1/namespaces/ns/persistentvolumeclaims"),
        ("namespace", "ignored", "sbx", "/api/v1/namespaces/sbx"),
        ("cronjob", "", "", "/apis/batch/v1/cronjobs"),
    ],
)
def test_each_kind_resolves_to_its_api_path(kind, namespace, name, path) -> None:
    assert kube_api.kind(kind).path(namespace, name) == path


def test_a_token_client_sends_a_fresh_bearer_token_on_each_request() -> None:
    import base64

    tokens = iter(["first", "second"])
    kube = Kube.with_token(
        "https://cluster.example", base64.b64encode(b"ca").decode(), lambda: next(tokens)
    )
    configuration = kube._api.configuration

    assert configuration.auth_settings()["BearerToken"]["value"] == "Bearer second"
