"""Deterministic side-effect idempotency: persist-before-effect, check-then-act."""

from __future__ import annotations

import hashlib
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from database.engine import shared_platform_engine
from database.models.schema import side_effects
from scripts.config import get_settings
from sqlalchemy import Interval, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

_COMPLETED = "completed"
_PENDING = "pending"
# A reservation older than this, still pending, belongs to a holder that crashed, so run_once may
# take it over and run the effect again.
CLAIM_LEASE_SECONDS = 300
_INTAKE_START = "intake_start"
_UNIT_SEPARATOR = "\x1f"
_TENANT_MARK = "@"
_PRIMARY_KEY = [side_effects.c.tenant, side_effects.c.side_effect_key]

Effect = Callable[[], Any] | Callable[[], Awaitable[Any]]


@dataclass(frozen=True)
class SideEffectRef:
    task_id: str
    execution_id: str
    operation: str
    target: str
    tenant: str = ""
    """The tenant whose ledger records the effect, or empty for the tenant this process serves.
    The key leaves it out, so each tenant's ledger holds its own record under the same key."""


@dataclass(frozen=True)
class SideEffectOutcome:
    key: str
    replayed: bool
    result: Any
    reentrant: bool = False
    # Another caller holds a live reservation and is running the effect now, so this caller ran
    # nothing and has no result.
    in_flight: bool = False


def _seconds(seconds: int) -> Any:
    return literal(timedelta(seconds=seconds), Interval())


def ref_tenant(ref: SideEffectRef) -> str:
    return ref.tenant or get_settings().tenant


def side_effect_key(ref: SideEffectRef) -> str:
    canonical = _UNIT_SEPARATOR.join((ref.task_id, ref.execution_id, ref.operation, ref.target))
    return hashlib.sha256(canonical.encode()).hexdigest()


def intake_start_target(issue_key: str, repo: str, tenant: str = "") -> str:
    """Return the intake start target of an issue in a repository, scoped to the tenant."""
    scope = f"{issue_key}{_TENANT_MARK}{tenant}" if tenant else issue_key
    return f"{scope}:{repo}"


def intake_start_target_repo(operation: str, target: str) -> str:
    if operation != _INTAKE_START:
        return ""
    _, separator, repo = target.rpartition(":")
    if not separator:
        return ""
    return repo


def intake_start_target_tenant(target: str) -> str:
    scope, separator, _ = target.rpartition(":")
    if not separator:
        return ""
    _, mark, tenant = scope.rpartition(_TENANT_MARK)
    return tenant if mark else ""


def _intake_start_repo(ref: SideEffectRef) -> str:
    return intake_start_target_repo(ref.operation, ref.target)


def _in_intake_start_scope(ref: SideEffectRef, target: str) -> bool:
    """Whether a recorded target starts the ref's issue in the same repository for its tenant."""
    repo = _intake_start_repo(ref)
    return (
        bool(repo)
        and intake_start_target_repo(ref.operation, target) == repo
        and intake_start_target_tenant(target) == intake_start_target_tenant(ref.target)
    )


def _same_intake_start_scope(left: SideEffectRef, right: SideEffectRef) -> bool:
    return (
        left.task_id == right.task_id
        and left.execution_id == right.execution_id
        and left.operation == right.operation
        and _in_intake_start_scope(left, right.target)
    )


def _matching_ref_key(refs: Mapping[str, SideEffectRef], ref: SideEffectRef) -> str | None:
    key = side_effect_key(ref)
    if key in refs:
        return key
    for candidate_key, candidate in refs.items():
        if _same_intake_start_scope(ref, candidate):
            return candidate_key
    return None


async def _resolve(effect: Effect) -> Any:
    result = effect()
    if inspect.isawaitable(result):
        return await result
    return result


class SideEffectLedger(Protocol):
    async def reserve(self, ref: SideEffectRef) -> SideEffectOutcome: ...

    async def record(self, ref: SideEffectRef, result: Any) -> SideEffectOutcome: ...

    async def run_once(self, ref: SideEffectRef, effect: Effect) -> SideEffectOutcome: ...


class RecordedSideEffectLedger(SideEffectLedger, Protocol):
    async def lookup(self, ref: SideEffectRef) -> Any | None: ...


class PostgresSideEffectLedger:
    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine

    def _get_engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = shared_platform_engine()
        return self._engine

    async def reserve(self, ref: SideEffectRef) -> SideEffectOutcome:
        key = side_effect_key(ref)
        tenant = ref_tenant(ref)
        engine = self._get_engine()
        async with engine.begin() as conn:
            existing = (
                await conn.execute(
                    select(
                        side_effects.c.side_effect_key,
                        side_effects.c.status,
                        side_effects.c.result,
                    ).where(side_effects.c.tenant == tenant, side_effects.c.side_effect_key == key)
                )
            ).first()
            if existing is None and _intake_start_repo(ref):
                scoped_rows = (
                    await conn.execute(
                        select(
                            side_effects.c.side_effect_key,
                            side_effects.c.status,
                            side_effects.c.result,
                            side_effects.c.target,
                        )
                        .where(side_effects.c.tenant == tenant)
                        .where(side_effects.c.task_id == ref.task_id)
                        .where(side_effects.c.execution_id == ref.execution_id)
                        .where(side_effects.c.operation == ref.operation)
                        .order_by(side_effects.c.updated_at.desc())
                    )
                ).all()
                existing = next(
                    (row for row in scoped_rows if _in_intake_start_scope(ref, str(row.target))),
                    None,
                )
            if existing is not None and existing.status == _COMPLETED:
                return SideEffectOutcome(
                    existing.side_effect_key, replayed=True, result=existing.result
                )
            await conn.execute(
                insert(side_effects)
                .values(
                    side_effect_key=key,
                    task_id=ref.task_id,
                    execution_id=ref.execution_id,
                    operation=ref.operation,
                    target=ref.target,
                    status=_PENDING,
                    tenant=tenant,
                )
                .on_conflict_do_nothing(index_elements=_PRIMARY_KEY)
            )
        return SideEffectOutcome(key, replayed=False, result=None, reentrant=existing is not None)

    async def record(self, ref: SideEffectRef, result: Any) -> SideEffectOutcome:
        key = side_effect_key(ref)
        engine = self._get_engine()
        async with engine.begin() as conn:
            await conn.execute(
                update(side_effects)
                .where(side_effects.c.tenant == ref_tenant(ref))
                .where(side_effects.c.side_effect_key == key)
                .values(status=_COMPLETED, result=result)
            )
        return SideEffectOutcome(key, replayed=False, result=result)

    async def claim(self, ref: SideEffectRef) -> SideEffectOutcome:
        """Take the reservation exclusively, so two concurrent callers never both run an effect.

        A completed key replays its result. A pending key whose holder renewed it within
        CLAIM_LEASE_SECONDS is in flight. An older pending key is taken over, because its holder
        crashed between the reservation and the record.
        """
        key = side_effect_key(ref)
        tenant = ref_tenant(ref)
        engine = self._get_engine()
        async with engine.begin() as conn:
            completed = await self._completed(conn, ref, key)
            if completed is not None:
                return SideEffectOutcome(completed[0], replayed=True, result=completed[1])
            inserted = (
                await conn.execute(
                    insert(side_effects)
                    .values(
                        side_effect_key=key,
                        task_id=ref.task_id,
                        execution_id=ref.execution_id,
                        operation=ref.operation,
                        target=ref.target,
                        status=_PENDING,
                        tenant=tenant,
                    )
                    .on_conflict_do_nothing(index_elements=_PRIMARY_KEY)
                    .returning(side_effects.c.side_effect_key)
                )
            ).first()
            if inserted is not None:
                return SideEffectOutcome(key, replayed=False, result=None)
            row = (
                await conn.execute(
                    select(side_effects.c.status, side_effects.c.result, side_effects.c.updated_at)
                    .where(side_effects.c.tenant == tenant)
                    .where(side_effects.c.side_effect_key == key)
                    .with_for_update()
                )
            ).first()
            if row is not None and row.status == _COMPLETED:
                return SideEffectOutcome(key, replayed=True, result=row.result)
            stale = (
                await conn.execute(
                    update(side_effects)
                    .where(side_effects.c.tenant == tenant)
                    .where(side_effects.c.side_effect_key == key)
                    .where(side_effects.c.status == _PENDING)
                    .where(side_effects.c.updated_at < func.now() - _seconds(CLAIM_LEASE_SECONDS))
                    .values(updated_at=func.now())
                    .returning(side_effects.c.side_effect_key)
                )
            ).first()
        if stale is None:
            return SideEffectOutcome(key, replayed=False, result=None, in_flight=True)
        return SideEffectOutcome(key, replayed=False, result=None, reentrant=True)

    async def _completed(self, conn: Any, ref: SideEffectRef, key: str) -> tuple[str, Any] | None:
        tenant = ref_tenant(ref)
        row = (
            await conn.execute(
                select(side_effects.c.result)
                .where(side_effects.c.tenant == tenant)
                .where(side_effects.c.side_effect_key == key)
                .where(side_effects.c.status == _COMPLETED)
            )
        ).first()
        if row is not None:
            return key, row.result
        if not _intake_start_repo(ref):
            return None
        scoped_rows = (
            await conn.execute(
                select(side_effects.c.side_effect_key, side_effects.c.result, side_effects.c.target)
                .where(side_effects.c.tenant == tenant)
                .where(side_effects.c.task_id == ref.task_id)
                .where(side_effects.c.execution_id == ref.execution_id)
                .where(side_effects.c.operation == ref.operation)
                .where(side_effects.c.status == _COMPLETED)
                .order_by(side_effects.c.updated_at.desc())
            )
        ).all()
        for scoped in scoped_rows:
            if _in_intake_start_scope(ref, str(scoped.target)):
                return scoped.side_effect_key, scoped.result
        return None

    async def lookup(self, ref: SideEffectRef) -> Any | None:
        """Return the result recorded under ``ref``, or None when no effect completed under it."""
        async with self._get_engine().connect() as conn:
            completed = await self._completed(conn, ref, side_effect_key(ref))
        return completed[1] if completed else None

    async def release(self, ref: SideEffectRef) -> None:
        """Leave a pending reservation for the next caller to take over at once."""
        async with self._get_engine().begin() as conn:
            await conn.execute(
                update(side_effects)
                .where(side_effects.c.tenant == ref_tenant(ref))
                .where(side_effects.c.side_effect_key == side_effect_key(ref))
                .where(side_effects.c.status == _PENDING)
                .values(updated_at=func.now() - _seconds(CLAIM_LEASE_SECONDS + 1))
            )

    async def run_once(self, ref: SideEffectRef, effect: Effect) -> SideEffectOutcome:
        claimed = await self.claim(ref)
        if claimed.replayed or claimed.in_flight:
            return claimed
        try:
            result = await _resolve(effect)
        except BaseException:
            await self.release(ref)
            raise
        return await self.record(ref, result)


class InMemorySideEffectLedger:
    """A ledger that holds each tenant's records apart under the same key, as the table's primary
    key of tenant and key does."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], tuple[SideEffectRef, Any]] = {}
        self._pending: dict[tuple[str, str], SideEffectRef] = {}
        self._running: set[tuple[str, str]] = set()

    def _recorded(self, ref: SideEffectRef) -> dict[str, SideEffectRef]:
        tenant = ref_tenant(ref)
        return {key: record[0] for (owner, key), record in self._records.items() if owner == tenant}

    def _reserved(self, ref: SideEffectRef) -> dict[str, SideEffectRef]:
        tenant = ref_tenant(ref)
        return {key: pending for (owner, key), pending in self._pending.items() if owner == tenant}

    async def reserve(self, ref: SideEffectRef) -> SideEffectOutcome:
        tenant, key = ref_tenant(ref), side_effect_key(ref)
        existing_key = _matching_ref_key(self._recorded(ref), ref)
        if existing_key is not None:
            return SideEffectOutcome(
                existing_key, replayed=True, result=self._records[tenant, existing_key][1]
            )
        reentrant = _matching_ref_key(self._reserved(ref), ref) is not None
        self._pending[tenant, key] = ref
        return SideEffectOutcome(key, replayed=False, result=None, reentrant=reentrant)

    async def lookup(self, ref: SideEffectRef) -> Any | None:
        key = _matching_ref_key(self._recorded(ref), ref)
        return self._records[ref_tenant(ref), key][1] if key is not None else None

    async def record(self, ref: SideEffectRef, result: Any) -> SideEffectOutcome:
        tenant, key = ref_tenant(ref), side_effect_key(ref)
        self._records[tenant, key] = (ref, result)
        self._pending.pop((tenant, key), None)
        return SideEffectOutcome(key, replayed=False, result=result)

    async def run_once(self, ref: SideEffectRef, effect: Effect) -> SideEffectOutcome:
        scope = (ref_tenant(ref), side_effect_key(ref))
        if scope in self._running:
            return SideEffectOutcome(scope[1], replayed=False, result=None, in_flight=True)
        reserved = await self.reserve(ref)
        if reserved.replayed:
            return reserved
        self._running.add(scope)
        try:
            result = await _resolve(effect)
        finally:
            self._running.discard(scope)
        return await self.record(ref, result)
