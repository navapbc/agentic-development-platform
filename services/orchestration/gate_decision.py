"""Send an approve, reject, or redo decision to the gate park a ticket's run waits on.

The decision is the keyed update a Slack click sends, under the same per-park update ID, so the
first decision on a park stands whichever path sends it. An approve and a redo are first measured
against the release, as a click is, so the CLI cannot approve what Slack refuses.
"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, Protocol

from database.engine import create_platform_engine
from database.models.schema import executions
from scripts.config import Settings, get_settings, to_host_hostport, to_host_url
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from services.orchestration.execution_tenant import tenant_executions
from services.orchestration.suspension import SuspendReason
from services.orchestration.temporal_workflows.suspendable import REPAIR_STAGE

_GATE_DECISION_SIGNAL = "submit_gate_decision"
_GATE_DECISION_UPDATE = "apply_gate_decision"
_AWAITING_HUMAN = "AWAITING_HUMAN"
_PLAN_GATE = "plan"
_RPC_TIMEOUT = timedelta(seconds=10)


class GateVerdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    REDO = "redo"


@dataclass(frozen=True)
class GateOutcome:
    workflow_id: str
    applied: bool
    message: str


@dataclass(frozen=True)
class GateDecisionResult:
    issue_key: str
    gate: str
    verdict: GateVerdict
    outcomes: tuple[GateOutcome, ...]

    @property
    def resumed(self) -> bool:
        return any(outcome.applied for outcome in self.outcomes)

    @property
    def message(self) -> str:
        if not self.outcomes:
            return f"{self.issue_key} has no workflow parked at a human gate, nothing to resume"
        return "\n".join(f"{o.workflow_id}: {o.message}" for o in self.outcomes)


class GateDecisionStore(Protocol):
    async def parked_workflows(self, issue_key: str) -> list[tuple[str, str]]:
        """Return each parked run of the issue as (workflow ID, execution ID)."""
        ...


class GateDecider(Protocol):
    async def decide(
        self, workflow_id: str, execution_id: str, *, gate: str, verdict: GateVerdict, actor: str
    ) -> GateOutcome: ...


async def resume_gate(
    issue_key: str,
    *,
    gate: str,
    verdict: GateVerdict,
    actor: str,
    store: GateDecisionStore,
    decider: GateDecider,
) -> GateDecisionResult:
    outcomes: Sequence[GateOutcome] = [
        await decider.decide(workflow_id, execution_id, gate=gate, verdict=verdict, actor=actor)
        for workflow_id, execution_id in await store.parked_workflows(issue_key)
    ]
    return GateDecisionResult(issue_key, gate=gate, verdict=verdict, outcomes=tuple(outcomes))


class PostgresGateDecisionStore:
    """Find the parked workflows of one tenant, so a decision never reaches another tenant's run
    on the same issue in the shared Temporal namespace."""

    def __init__(self, engine: AsyncEngine, *, tenant: str) -> None:
        self._engine = engine
        self._tenant = tenant

    async def parked_workflows(self, issue_key: str) -> list[tuple[str, str]]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(executions.c.workflow_id, executions.c.execution_id)
                    .where(executions.c.task_id == issue_key)
                    .where(tenant_executions(self._tenant))
                    .where(executions.c.state == _AWAITING_HUMAN)
                    .where(executions.c.workflow_id.is_not(None))
                    .distinct()
                )
            ).all()
        return [(row.workflow_id, row.execution_id) for row in rows]


class TemporalGateDecider:
    def __init__(self, settings: Settings, client: Any, *, actor_type: str) -> None:
        self._settings = settings
        self._client = client
        self._actor_type = actor_type

    async def decide(
        self, workflow_id: str, execution_id: str, *, gate: str, verdict: GateVerdict, actor: str
    ) -> GateOutcome:
        from temporalio.client import WorkflowUpdateFailedError
        from temporalio.service import RPCError, RPCStatusCode

        from services.integration.slack.dispatcher import update_id
        from services.orchestration.redo import (
            REDO_DECISION_UPDATE,
            RedoRoute,
            release_check,
        )
        from services.orchestration.suspension import SUSPENSION_STATE_QUERY, park_gates
        from services.orchestration.temporal_workflows.draft_pull_request import (
            ParkDecisionOutcome,
        )
        from services.orchestration.worker_versioning import repin_if_replayable

        with contextlib.suppress(Exception):
            await repin_if_replayable(self._client, self._settings, workflow_id)
        handle = self._client.get_workflow_handle(workflow_id)
        try:
            state = await handle.query(SUSPENSION_STATE_QUERY, rpc_timeout=_RPC_TIMEOUT) or {}
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return GateOutcome(workflow_id, False, "the run has ended")
            raise
        park_key = str(state.get("park_key") or "")
        if (
            state.get("reason") != SuspendReason.AWAITING_HUMAN.value
            or state.get("stage") == REPAIR_STAGE
        ):
            return GateOutcome(workflow_id, False, "the run is not parked at a gate")
        requested = {name.strip() for name in gate.split(",")} - {""}
        if park_key and not (requested and requested <= set(park_gates(park_key))):
            waiting = ", ".join(park_gates(park_key))
            return GateOutcome(
                workflow_id, False, f"the run waits on the {waiting} gate, not {gate}"
            )
        if not park_key and verdict is GateVerdict.APPROVE:
            if not (gate == _PLAN_GATE == state.get("stage")):
                return GateOutcome(
                    workflow_id,
                    False,
                    "the run parked before parks recorded their gate, so only a plan park, which "
                    "its stage names, can be approved here. Approve it from its Slack post, or "
                    "reject it",
                )
            checked = await release_check(self._client, self._settings, workflow_id, execution_id)
            if refusal := checked.approve_refusal():
                return GateOutcome(workflow_id, False, refusal)
        if not park_key:
            if verdict is GateVerdict.REDO:
                return GateOutcome(workflow_id, False, "the run's park predates Redo")
            await handle.signal(
                _GATE_DECISION_SIGNAL, args=[gate, verdict is GateVerdict.APPROVE, actor]
            )
            return GateOutcome(workflow_id, True, f"sent the {verdict} decision")
        if verdict is not GateVerdict.REJECT:
            checked = await release_check(self._client, self._settings, workflow_id, execution_id)
            if verdict is GateVerdict.APPROVE and (refusal := checked.approve_refusal()):
                return GateOutcome(workflow_id, False, refusal)
            if verdict is GateVerdict.REDO:
                route = checked.redo_route()
                if route is RedoRoute.CURRENT:
                    return GateOutcome(
                        workflow_id, False, "the run is on the current version, nothing to redo"
                    )
                if route is RedoRoute.RESTART:
                    return await self._restart(workflow_id, execution_id, actor, park_key)
        if verdict is GateVerdict.REDO:
            update, args = REDO_DECISION_UPDATE, [park_key, actor, self._actor_type, ""]
        else:
            update = _GATE_DECISION_UPDATE
            args = [park_key, verdict is GateVerdict.APPROVE, actor, self._actor_type, ""]
        try:
            outcome = await handle.execute_update(
                update,
                args=args,
                id=update_id(self._settings.tenant.strip(), park_key),
                result_type=ParkDecisionOutcome,
            )
        except WorkflowUpdateFailedError as exc:
            return GateOutcome(workflow_id, False, f"the run refused the decision: {exc}")
        if not outcome.applied:
            return GateOutcome(
                workflow_id, False, f"already decided, {outcome.decision} by {outcome.actor}"
            )
        return GateOutcome(workflow_id, True, f"{outcome.decision} on park {park_key}")

    async def _restart(
        self, workflow_id: str, execution_id: str, actor: str, park_key: str
    ) -> GateOutcome:
        from services.orchestration.intake_retry import PostgresIntakeRetryStore
        from services.orchestration.intake_runtime import PostgresExecutionSeeder
        from services.orchestration.task_restart import park_waits, restart_from_plan

        engine = create_platform_engine(to_host_url(self._settings.database_url))
        try:
            result = await restart_from_plan(
                self._client,
                self._settings,
                execution_id=execution_id,
                workflow_id=workflow_id,
                actor=actor,
                store=PostgresIntakeRetryStore(engine, tenant=self._settings.tenant),
                seeder=PostgresExecutionSeeder(),
                park_key=park_key,
                waiting=lambda execution, park: park_waits(execution, park, engine),
            )
        finally:
            await engine.dispose()
        return GateOutcome(workflow_id, result.restarted, result.message)


async def run_gate_decision(
    issue_key: str,
    *,
    gate: str,
    verdict: GateVerdict,
    actor: str = "operator",
    settings: Any = None,
) -> GateDecisionResult:
    from services import temporal_client
    from services.operator_remedy import OPERATOR_ACTOR_TYPE

    resolved = settings or get_settings()
    engine = create_platform_engine(to_host_url(resolved.database_url))
    client = await temporal_client.connect(to_host_hostport(resolved.temporal_host), resolved)
    try:
        return await resume_gate(
            issue_key,
            gate=gate,
            verdict=verdict,
            actor=actor,
            store=PostgresGateDecisionStore(engine, tenant=resolved.tenant.strip()),
            decider=TemporalGateDecider(resolved, client, actor_type=OPERATOR_ACTOR_TYPE),
        )
    finally:
        await engine.dispose()
