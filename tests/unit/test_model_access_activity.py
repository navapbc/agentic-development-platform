"""Tests for the activity that deletes a run's LiteLLM key through the tenant broker."""

from __future__ import annotations

import json

import httpx
from services.orchestration.temporal_activities.model_access import (
    DeleteRunModelKeyRequest,
    delete_run_model_key,
)
from services.tenant_broker import client as broker_client
from services.tenant_broker.client import TenantBrokerClient
from temporalio.testing import ActivityEnvironment


def _broker(monkeypatch, handle) -> None:
    monkeypatch.setattr(
        broker_client,
        "pod_client",
        lambda: TenantBrokerClient(
            "https://tenant-broker.test", lambda: "t", transport=httpx.MockTransport(handle)
        ),
    )


async def test_the_run_key_is_revoked_through_the_tenant_broker(monkeypatch):
    requests: list[tuple[str, dict]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"deleted": True})

    _broker(monkeypatch, handle)

    result = await ActivityEnvironment().run(
        delete_run_model_key, DeleteRunModelKeyRequest(execution_id="exec-1")
    )

    assert result.deleted is True
    assert requests == [("/v1/run-key-revocations", {"execution_id": "exec-1"})]


async def test_a_broker_that_cannot_revoke_is_reported_without_failing(monkeypatch):
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502, json={"error": "litellm_unavailable", "reason": "LiteLLM did not serve it"}
        )

    _broker(monkeypatch, handle)

    result = await ActivityEnvironment().run(
        delete_run_model_key, DeleteRunModelKeyRequest(execution_id="exec-1")
    )

    assert result.deleted is False
    assert "litellm_unavailable" in result.error
