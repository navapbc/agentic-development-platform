"""The coordination service answers each caller for the tenant its workload identity names."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from services.coordination import (
    InMemorySequenceGate,
    InMemorySideEffectLedger,
    InMemoryWorkClaimStore,
    SideEffectRef,
    WorkUnit,
    claim_id_for,
)
from services.coordination.auth import SERVICE_ACCOUNT_AUDIENCE, CallerIdentity
from services.coordination.service import build_handler
from services.identity.kubernetes import POD_UID_EXTRA
from services.orchestration.coordination_client import CoordinationClient

TOKENS = {
    "adp-worker": "system:serviceaccount:tenant-adp:activity-worker",
    "beta-worker": "system:serviceaccount:tenant-beta:activity-worker",
    "beta-gateway": "system:serviceaccount:tenant-beta:mcp-gateway",
    "beta-review": "system:serviceaccount:tenant-beta-review:review-worker",
    "platform-webhook": "system:serviceaccount:agentic-dev-platform:inbound-webhook",
}


def _review(token: str) -> Mapping[str, Any]:
    username = TOKENS.get(token)
    if username is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "audiences": [SERVICE_ACCOUNT_AUDIENCE],
        "user": {"username": username, "extra": {POD_UID_EXTRA: ["pod-uid"]}},
    }


@dataclass
class _Coordination:
    url: str
    claims: InMemoryWorkClaimStore

    def client(self, token: str) -> CoordinationClient:
        return CoordinationClient(self.url, token=lambda: token)

    def post(self, path: str, body: Mapping[str, Any], token: str | None) -> httpx.Response:
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        return httpx.post(f"{self.url}{path}", json=dict(body), headers=headers)


@pytest.fixture
def coordination() -> Iterator[_Coordination]:
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    claims = InMemoryWorkClaimStore()
    handler = build_handler(
        InMemorySideEffectLedger(),
        InMemorySequenceGate(),
        claims,
        loop,
        identity=CallerIdentity(review=_review, tenants=lambda: {"adp", "beta"}),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield _Coordination(f"http://{host}:{port}", claims)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)


def test_a_claim_from_beta_naming_adp_is_recorded_for_beta(coordination: _Coordination):
    body = {
        "task_id": "ADEV-1",
        "work_unit": "unit-1",
        "execution_id": "exec-beta",
        "agent_id": "agent",
        "file_impact": ["src/app.py"],
        "tenant": "adp",
    }

    answer = coordination.post("/claims/try", body, "beta-worker")

    assert answer.status_code == 200
    assert answer.json()["claim_id"] == claim_id_for("ADEV-1", "unit-1", "beta")

    async def covering(tenant: str) -> list[WorkUnit]:
        return await coordination.claims.active_claims_covering(
            "src/app.py", task_id="ADEV-2", work_unit="other", tenant=tenant, repo=""
        )

    assert [claim.tenant for claim in asyncio.run(covering("beta"))] == ["beta"]
    assert asyncio.run(covering("adp")) == []


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(None, id="no-token"),
        pytest.param("forged", id="unauthenticated-token"),
        pytest.param("beta-review", id="review-worker"),
        pytest.param("platform-webhook", id="platform-workload"),
    ],
)
def test_a_request_without_a_token_the_service_admits_is_refused(
    coordination: _Coordination, token: str | None
):
    body = {"task_id": "T-1", "execution_id": "e-1", "operation": "op", "target": "t"}

    answer = coordination.post("/idempotency/reserve", body, token)

    assert answer.status_code == 401


def test_claims_covering_answers_only_the_callers_claims(coordination: _Coordination):
    async def scenario() -> tuple[list[WorkUnit], list[WorkUnit]]:
        for token, execution in (("adp-worker", "exec-adp"), ("beta-gateway", "exec-beta")):
            await coordination.client(token).try_claim(
                WorkUnit("ADEV-1", "unit-1", execution, "agent", file_impact=("src/",))
            )
        beta = await coordination.client("beta-worker").active_claims_covering(
            "src/app.py", task_id="ADEV-1", work_unit="unit-2", repo=""
        )
        adp = await coordination.client("adp-worker").active_claims_covering(
            "src/app.py", task_id="ADEV-1", work_unit="unit-2", repo=""
        )
        return beta, adp

    beta, adp = asyncio.run(scenario())

    assert [(claim.tenant, claim.execution_id) for claim in beta] == [("beta", "exec-beta")]
    assert [(claim.tenant, claim.execution_id) for claim in adp] == [("adp", "exec-adp")]


def test_a_side_effect_adp_recorded_is_not_a_replay_for_beta(coordination: _Coordination):
    ref = SideEffectRef("ADEV-1", "exec-1", "github_open_pr", "org/repo")

    async def scenario() -> tuple[bool, bool, object]:
        adp = coordination.client("adp-worker")
        await adp.reserve_side_effect(ref)
        await adp.record_side_effect(ref, {"number": 7})
        adp_again = await adp.reserve_side_effect(ref)
        beta = await coordination.client("beta-worker").reserve_side_effect(
            SideEffectRef("ADEV-1", "exec-1", "github_open_pr", "org/repo", tenant="adp")
        )
        return adp_again.replayed, beta.replayed, beta.result

    adp_replayed, beta_replayed, beta_result = asyncio.run(scenario())

    assert adp_replayed is True
    assert (beta_replayed, beta_result) == (False, None)


def test_a_claim_owner_is_looked_up_in_its_tenants_temporal_namespace(monkeypatch):
    from services.coordination import service
    from temporalio.client import WorkflowExecutionStatus

    namespaces: list[tuple[str, str]] = []

    class _Client:
        def __init__(self, namespace: str) -> None:
            self._namespace = namespace

        def get_workflow_handle(self, workflow_id: str) -> Any:
            namespaces.append((self._namespace, workflow_id))

            async def describe() -> Any:
                return type("Description", (), {"status": WorkflowExecutionStatus.RUNNING})()

            return type("Handle", (), {"describe": staticmethod(describe)})()

    async def connect(host: str, settings: Any, *, namespace: str | None = None) -> _Client:
        return _Client(str(namespace))

    monkeypatch.setattr("services.temporal_client.connect", connect)
    active = service._temporal_owner_active()

    async def scenario() -> list[bool]:
        return [await active("beta", "wf-beta"), await active("adp", "wf-adp")]

    assert asyncio.run(scenario()) == [True, True]
    assert namespaces == [("tenant-beta", "wf-beta"), ("tenant-adp", "wf-adp")]
