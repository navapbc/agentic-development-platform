"""Monotonic per-task sequence gate: discard stale or out-of-order side effects."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Protocol

from database.engine import shared_platform_engine
from database.models.schema import audit_events, sequence_gate
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

ADMITTED = "admitted"
DISCARDED = "discarded"
STALE_REVIEW_DISCARDED = "STALE_REVIEW_DISCARDED"


@dataclass(frozen=True)
class SequencedAction:
    task_id: str
    execution_id: str
    sequence: int
    idempotency_key: str = ""
    operation: str = ""
    reentrant: bool = False
    tenant: str = ""


def _admissible(action: SequencedAction, current: int) -> bool:
    """A retry of the same execution already holds ``current``, so re-admitting it
    cannot let a superseded execution overwrite a newer one. Anything strictly
    behind ``current`` has been superseded and stays discarded."""
    if action.sequence > current:
        return True
    return action.reentrant and action.sequence == current


@dataclass(frozen=True)
class SequenceDecision:
    outcome: str
    task_id: str
    sequence: int
    current_sequence: int
    receipt: str | None


class SequenceGate(Protocol):
    async def admit(self, action: SequencedAction) -> SequenceDecision: ...


def _receipt_event_id(action: SequencedAction) -> str:
    key = (
        f"stale_discard:{action.task_id}:{action.execution_id}:"
        f"{action.sequence}:{action.idempotency_key}"
    )
    return hashlib.sha256(key.encode()).hexdigest()


def _receipt_values(action: SequencedAction, current: int) -> dict[str, Any]:
    return {
        "event_id": _receipt_event_id(action),
        "tenant": action.tenant,
        "task_id": action.task_id,
        "execution_id": action.execution_id,
        "event_type": "side_effect_discarded",
        "decision": STALE_REVIEW_DISCARDED,
        "reason": f"sequence {action.sequence} not ahead of current {current}",
        "correlation_ids": {
            "sequence": action.sequence,
            "current_sequence": current,
            "idempotency_key": action.idempotency_key,
            "operation": action.operation,
        },
    }


class PostgresSequenceGate:
    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine

    def _get_engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = shared_platform_engine()
        return self._engine

    async def admit(self, action: SequencedAction) -> SequenceDecision:
        engine = self._get_engine()
        async with engine.begin() as conn:
            row = (
                await conn.execute(
                    select(sequence_gate.c.current_sequence)
                    .where(
                        sequence_gate.c.tenant == action.tenant,
                        sequence_gate.c.task_id == action.task_id,
                    )
                    .with_for_update()
                )
            ).first()
            current = row.current_sequence if row is not None else 0
            if _admissible(action, current):
                await conn.execute(
                    insert(sequence_gate)
                    .values(
                        tenant=action.tenant,
                        task_id=action.task_id,
                        current_sequence=action.sequence,
                    )
                    .on_conflict_do_update(
                        index_elements=[sequence_gate.c.tenant, sequence_gate.c.task_id],
                        set_={"current_sequence": action.sequence},
                    )
                )
                return SequenceDecision(
                    ADMITTED, action.task_id, action.sequence, action.sequence, None
                )
            await conn.execute(
                insert(audit_events)
                .values(**_receipt_values(action, current))
                .on_conflict_do_nothing(index_elements=[audit_events.c.event_id])
            )
        return SequenceDecision(
            DISCARDED, action.task_id, action.sequence, current, STALE_REVIEW_DISCARDED
        )

    async def reset(self, task_id: str, *, tenant: str) -> None:
        engine = self._get_engine()
        async with engine.begin() as conn:
            await conn.execute(
                delete(sequence_gate).where(
                    sequence_gate.c.tenant == tenant, sequence_gate.c.task_id == task_id
                )
            )


class InMemorySequenceGate:
    def __init__(self) -> None:
        self._current: dict[tuple[str, str], int] = {}
        self.receipts: list[SequenceDecision] = []

    async def admit(self, action: SequencedAction) -> SequenceDecision:
        scope = (action.tenant, action.task_id)
        current = self._current.get(scope, 0)
        if _admissible(action, current):
            self._current[scope] = action.sequence
            return SequenceDecision(
                ADMITTED, action.task_id, action.sequence, action.sequence, None
            )
        decision = SequenceDecision(
            DISCARDED, action.task_id, action.sequence, current, STALE_REVIEW_DISCARDED
        )
        self.receipts.append(decision)
        return decision

    async def reset(self, task_id: str, *, tenant: str) -> None:
        self._current.pop((tenant, task_id), None)
