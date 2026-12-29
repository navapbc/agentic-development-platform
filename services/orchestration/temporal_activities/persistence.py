"""Temporal activities that persist execution state and audit events."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, cast

from database.engine import shared_platform_engine
from database.models.schema import audit_events, executions, usage_metrics
from observability import record_stage_cost, record_stage_latency
from scripts.config import get_settings
from sqlalchemy import String, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity


def _get_engine() -> AsyncEngine:
    return shared_platform_engine()


@dataclass
class ExecutionState:
    execution_id: str
    task_id: str
    state: str
    workflow_id: str | None = None
    repository: str | None = None
    repository_sha: str | None = None
    policy_bundle_version: str | None = None
    resolved_models: dict[str, Any] = field(default_factory=dict)


def execution_state_upsert(payload: ExecutionState) -> Any:
    """Build the execution upsert, refreshing updated_at on conflict.

    The column's onupdate default fires only for UPDATE statements, not for the
    set_ mapping of ON CONFLICT DO UPDATE, so updated_at has to be named here or
    it stays frozen at insert time and the orphan reconciler reads every long run
    as stale.
    """
    stmt = insert(executions).values(
        execution_id=payload.execution_id,
        task_id=payload.task_id,
        workflow_id=payload.workflow_id,
        state=payload.state,
        repository=payload.repository,
        tenant=get_settings().tenant,
        repository_sha=payload.repository_sha,
        policy_bundle_version=payload.policy_bundle_version,
        resolved_models=payload.resolved_models or None,
    )
    return stmt.on_conflict_do_update(
        index_elements=[executions.c.execution_id],
        set_={
            "state": payload.state,
            "workflow_id": payload.workflow_id,
            "resolved_models": payload.resolved_models or None,
            "updated_at": func.now(),
        },
    )


@activity.defn
async def persist_execution_state(payload: ExecutionState) -> str:
    stmt = execution_state_upsert(payload)
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.execute(stmt)
    return payload.execution_id


async def execution_tenant(execution_id: str, engine: AsyncEngine | None = None) -> str:
    """Return the tenant the execution record names, or an empty string without one."""
    resolved = engine or _get_engine()
    async with resolved.connect() as conn:
        tenant = (
            await conn.execute(
                select(executions.c.tenant).where(executions.c.execution_id == execution_id)
            )
        ).scalar_one_or_none()
    return str(tenant or "")


PARK_KEY = "park_key"


@dataclass
class AuditEvent:
    event_id: str
    task_id: str
    execution_id: str
    event_type: str
    stage: str | None = None
    prev_state: str | None = None
    new_state: str | None = None
    model_id: str | None = None
    reason: str | None = None
    remedy: str | None = None
    alert_channels: list[str] = field(default_factory=list)
    workflow_id: str | None = None
    decision: str | None = None
    prompt_version: str | None = None
    artifact_hashes: dict[str, Any] = field(default_factory=dict)
    actor_type: str | None = None
    actor_id: str | None = None
    correlation_ids: dict[str, Any] = field(default_factory=dict)
    """A human decision for a keyed park names it as ``park_key``, which also writes a decision
    evidence record."""
    tenant: str = ""
    """The tenant the event belongs to, or empty for the tenant this process serves."""


def _width(column_type: object) -> int | None:
    return cast(String, column_type).length


def _fitted(event: AuditEvent) -> AuditEvent:
    """Name the event's tenant, and cut the identifiers a caller builds from a Slack user or a
    tenant to their column widths."""
    return replace(
        event,
        tenant=event.tenant or get_settings().tenant,
        execution_id=event.execution_id[: _width(audit_events.c.execution_id.type)],
        actor_id=event.actor_id[: _width(audit_events.c.actor_id.type)] if event.actor_id else None,
    )


@activity.defn
async def record_audit_event(event: AuditEvent) -> str:
    """Write the event's object, then its row with the object's location.

    A tenant's role may insert an audit row but never update one, so the row is written last.
    """
    from services.review.evidence import persist_audit_object

    event = _fitted(event)
    location = await persist_audit_object(_audit_event_body(event))
    stmt = (
        insert(audit_events)
        .values(
            event_id=event.event_id,
            task_id=event.task_id,
            execution_id=event.execution_id,
            event_type=event.event_type,
            stage=event.stage,
            prev_state=event.prev_state,
            new_state=event.new_state,
            model_id=event.model_id,
            reason=event.reason,
            remedy=event.remedy,
            alert_channels=event.alert_channels or None,
            workflow_id=event.workflow_id,
            decision=event.decision,
            prompt_version=event.prompt_version,
            artifact_hashes=event.artifact_hashes or None,
            actor_type=event.actor_type,
            actor_id=event.actor_id,
            correlation_ids=event.correlation_ids or None,
            tenant=event.tenant,
            location=location,
        )
        .on_conflict_do_nothing(index_elements=[audit_events.c.event_id])
    )
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.execute(stmt)
    if event.correlation_ids.get(PARK_KEY):
        await _persist_decision_evidence(event)
    return event.event_id


async def _persist_decision_evidence(event: AuditEvent) -> None:
    from services.review.classification import CLASSIFICATION_AUDIT
    from services.review.evidence import DECISION_COMPONENT, persist_artifact_evidence

    body = {
        "park_key": event.correlation_ids[PARK_KEY],
        "stage": event.stage,
        "decision": event.decision,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
    }
    await persist_artifact_evidence(
        execution_id=event.execution_id,
        source_component=DECISION_COMPONENT,
        body=body,
        classification=CLASSIFICATION_AUDIT,
        metadata={"task_id": event.task_id, "event_id": event.event_id, **body},
    )


def _audit_event_body(event: AuditEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "task_id": event.task_id,
        "execution_id": event.execution_id,
        "event_type": event.event_type,
        "stage": event.stage,
        "prev_state": event.prev_state,
        "new_state": event.new_state,
        "model_id": event.model_id,
        "reason": event.reason,
        "remedy": event.remedy,
        "alert_channels": event.alert_channels or [],
        "workflow_id": event.workflow_id,
        "decision": event.decision,
        "prompt_version": event.prompt_version,
        "artifact_hashes": event.artifact_hashes or {},
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
        "correlation_ids": event.correlation_ids or {},
        "tenant": event.tenant,
    }


@dataclass
class UsageMetrics:
    execution_id: str
    task_id: str
    stage: str
    workflow_id: str | None = None
    model_id: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0
    elapsed_seconds: float = 0.0


@activity.defn
async def record_usage_metrics(payload: UsageMetrics) -> str:
    stmt = insert(usage_metrics).values(
        execution_id=payload.execution_id,
        stage=payload.stage,
        task_id=payload.task_id,
        workflow_id=payload.workflow_id,
        model_id=payload.model_id,
        prompt_tokens=payload.prompt_tokens,
        completion_tokens=payload.completion_tokens,
        cache_read_tokens=payload.cache_read_tokens,
        cache_write_tokens=payload.cache_write_tokens,
        total_tokens=payload.total_tokens,
        llm_calls=payload.llm_calls,
        tool_calls=payload.tool_calls,
        cost_usd=payload.cost_usd,
        elapsed_seconds=payload.elapsed_seconds,
        tenant=get_settings().tenant,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[usage_metrics.c.execution_id, usage_metrics.c.stage],
        set_={
            "task_id": payload.task_id,
            "workflow_id": payload.workflow_id,
            "model_id": payload.model_id,
            "prompt_tokens": payload.prompt_tokens,
            "completion_tokens": payload.completion_tokens,
            "cache_read_tokens": payload.cache_read_tokens,
            "cache_write_tokens": payload.cache_write_tokens,
            "total_tokens": payload.total_tokens,
            "llm_calls": payload.llm_calls,
            "tool_calls": payload.tool_calls,
            "cost_usd": payload.cost_usd,
            "elapsed_seconds": payload.elapsed_seconds,
        },
    )
    engine = _get_engine()
    async with engine.begin() as conn:
        await conn.execute(stmt)
    record_stage_cost(payload.stage, payload.model_id, payload.cost_usd)
    record_stage_latency(payload.stage, payload.elapsed_seconds)
    return payload.execution_id
