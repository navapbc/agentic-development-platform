"""Async HTTP client of the coordination service's idempotency, sequencing, and claim RPC.

A tenant pod presents the projected service account token its Deployment mounts for the
coordination audience at the path COORDINATION_TOKEN_FILE names. The kubelet rotates the file, so
it is read for every request. The service takes the tenant from that token, so no request names
one. The service's certificate is verified with the platform image's trust store, which holds the
platform CA. COORDINATION_URL overrides the service's in-cluster address.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

import httpx
from scripts.config import Settings, get_settings

from services.coordination import PORT, SERVICE
from services.coordination.auth import CREDENTIAL_FILE_SETTING, CoordinationAuthError
from services.coordination.claims import ClaimOutcome, Schedule, WorkUnit
from services.coordination.idempotency import SideEffectOutcome, SideEffectRef
from services.coordination.sequencing import SequencedAction, SequenceDecision
from services.http_front_door import bearer_header

Effect = Callable[[], Any] | Callable[[], Awaitable[Any]]


async def _resolve(effect: Effect) -> Any:
    result = effect()
    if inspect.isawaitable(result):
        return await result
    return result


def coordination_url(settings: Settings) -> str:
    """The service's address, its Service in the platform namespace unless COORDINATION_URL names
    another."""
    configured = settings.coordination_url.strip()
    return configured or f"https://{SERVICE}.{settings.k8s_namespace}.svc.cluster.local:{PORT}"


def projected_token() -> Callable[[], str]:
    path = os.environ.get(CREDENTIAL_FILE_SETTING, "").strip()
    if not path:
        raise CoordinationAuthError(
            f"the coordination client has no {CREDENTIAL_FILE_SETTING}. Only a tenant's activity "
            "worker and MCP gateway call the coordination service, with the projected service "
            "account token their Deployment mounts for the coordination audience."
        )

    def read() -> str:
        return Path(path).read_text(encoding="utf-8").strip()

    return read


class CoordinationClient:
    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = 30.0,
        token: Callable[[], str] | None = None,
    ) -> None:
        self._base_url = base_url or coordination_url(get_settings())
        self._token = token or projected_token()
        self._timeout = timeout

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            token = self._token()
        except OSError as exc:
            raise CoordinationAuthError(
                f"the coordination token could not be read: {type(exc).__name__}"
            ) from exc
        async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
            resp = await client.post(path, json=body, headers=bearer_header(token))
            if resp.status_code == httpx.codes.UNAUTHORIZED:
                raise CoordinationAuthError(
                    f"the coordination service refused the token on {path}. It admits only the "
                    "activity worker and MCP gateway of an active tenant."
                )
            resp.raise_for_status()
            return resp.json()

    async def reserve_side_effect(self, ref: SideEffectRef) -> SideEffectOutcome:
        data = await self._post("/idempotency/reserve", _ref_body(ref))
        return SideEffectOutcome(**data)

    async def record_side_effect(self, ref: SideEffectRef, result: Any) -> SideEffectOutcome:
        data = await self._post("/idempotency/record", {**_ref_body(ref), "result": result})
        return SideEffectOutcome(**data)

    async def run_once(self, ref: SideEffectRef, effect: Effect) -> SideEffectOutcome:
        reserved = await self.reserve_side_effect(ref)
        if reserved.replayed:
            return reserved
        result = await _resolve(effect)
        return await self.record_side_effect(ref, result)

    async def admit_sequence(self, action: SequencedAction) -> SequenceDecision:
        data = await self._post(
            "/sequence/admit",
            {
                "task_id": action.task_id,
                "execution_id": action.execution_id,
                "sequence": action.sequence,
                "idempotency_key": action.idempotency_key,
                "operation": action.operation,
                "reentrant": action.reentrant,
            },
        )
        return SequenceDecision(**data)

    async def try_claim(self, unit: WorkUnit) -> ClaimOutcome:
        data = await self._post("/claims/try", _work_unit_body(unit))
        return ClaimOutcome(**data)

    async def active_claims_covering(
        self, path: str, *, task_id: str, work_unit: str, repo: str
    ) -> list[WorkUnit]:
        data = await self._post(
            "/claims/covering",
            {"path": path, "task_id": task_id, "work_unit": work_unit, "repo": repo},
        )
        return [_work_unit(claim) for claim in data["claims"]]

    async def next_batch(self, units: Iterable[WorkUnit]) -> Schedule:
        data = await self._post(
            "/claims/next_batch",
            {"units": [_work_unit_body(u) for u in units]},
        )
        return Schedule(
            admitted=tuple(_work_unit(u) for u in data["admitted"]),
            deferred=tuple(_work_unit(u) for u in data["deferred"]),
        )


class CoordinationLedger:
    """The side effect ledger the coordination service keeps for the caller's tenant."""

    def __init__(self, client: CoordinationClient) -> None:
        self._client = client

    async def reserve(self, ref: SideEffectRef) -> SideEffectOutcome:
        return await self._client.reserve_side_effect(ref)

    async def record(self, ref: SideEffectRef, result: Any) -> SideEffectOutcome:
        return await self._client.record_side_effect(ref, result)

    async def run_once(self, ref: SideEffectRef, effect: Effect) -> SideEffectOutcome:
        return await self._client.run_once(ref, effect)


class CoordinationSequenceGate:
    """The sequence gate the coordination service keeps for the caller's tenant."""

    def __init__(self, client: CoordinationClient) -> None:
        self._client = client

    async def admit(self, action: SequencedAction) -> SequenceDecision:
        return await self._client.admit_sequence(action)


def _ref_body(ref: SideEffectRef) -> dict[str, Any]:
    return {
        "task_id": ref.task_id,
        "execution_id": ref.execution_id,
        "operation": ref.operation,
        "target": ref.target,
    }


def _work_unit_body(unit: WorkUnit) -> dict[str, Any]:
    return {
        "task_id": unit.task_id,
        "work_unit": unit.work_unit,
        "execution_id": unit.execution_id,
        "agent_id": unit.agent_id,
        "file_impact": list(unit.file_impact),
        "workflow_id": unit.workflow_id,
        "repo": unit.repo,
    }


def _work_unit(data: dict[str, Any]) -> WorkUnit:
    payload = dict(data)
    payload["file_impact"] = tuple(payload.get("file_impact") or ())
    return WorkUnit(**payload)
