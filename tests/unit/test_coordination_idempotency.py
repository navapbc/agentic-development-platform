"""Idempotency-primitive tests: deterministic keys and replay-is-a-no-op semantics."""

from __future__ import annotations

from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, cast

import pytest
from services.coordination.idempotency import (
    InMemorySideEffectLedger,
    PostgresSideEffectLedger,
    SideEffectRef,
    intake_start_target,
    intake_start_target_repo,
    intake_start_target_tenant,
    side_effect_key,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

STALE = -1


@dataclass
class _SideEffectRow:
    side_effect_key: str
    task_id: str
    execution_id: str
    operation: str
    target: str
    status: str
    result: Any = None
    updated_at: int = 0
    tenant: str = ""


class _FakeResult:
    def __init__(self, rows: list[Any], *, rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


class _FakeEngine:
    def __init__(self, rows: list[_SideEffectRow]) -> None:
        self.rows = {(row.tenant, row.side_effect_key): row for row in rows}

    def begin(self):
        return _FakeConnection(self)


class _FakeConnection:
    def __init__(self, engine: _FakeEngine) -> None:
        self._engine = engine

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def execute(self, statement):
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        params = compiled.params
        if statement.is_select:
            return _FakeResult(self._select(sql, params))
        if statement.is_insert:
            key = str(params["side_effect_key"])
            if (params["tenant"], key) in self._engine.rows:
                return _FakeResult([], rowcount=0)
            self._engine.rows[params["tenant"], key] = _SideEffectRow(
                side_effect_key=key,
                task_id=str(params["task_id"]),
                execution_id=str(params["execution_id"]),
                operation=str(params["operation"]),
                target=str(params["target"]),
                status=str(params["status"]),
                tenant=str(params["tenant"]),
            )
            returned = [SimpleNamespace(side_effect_key=key)] if "RETURNING" in sql else []
            return _FakeResult(returned, rowcount=1)
        if statement.is_update:
            row = self._engine.rows.get((params["tenant_1"], str(params["side_effect_key_1"])))
            if row is None or ("status_1" in params and row.status != params["status_1"]):
                return _FakeResult([], rowcount=0)
            if "status" in params:
                row.status = str(params["status"])
                row.result = params["result"]
                return _FakeResult([], rowcount=1)
            # A reservation's age stands in for now() here, and STALE is older than the lease.
            if "updated_at <" in sql:
                if row.updated_at != STALE:
                    return _FakeResult([], rowcount=0)
                row.updated_at = 0
                return _FakeResult(
                    [SimpleNamespace(side_effect_key=row.side_effect_key)], rowcount=1
                )
            row.updated_at = STALE
            return _FakeResult([], rowcount=1)
        raise AssertionError(f"unexpected statement: {statement}")

    def _select(self, sql: str, params: dict[str, Any]) -> list[Any]:
        status = params.get("status_1")
        if "side_effect_key = " in sql:
            row = self._engine.rows.get((params["tenant_1"], str(params["side_effect_key_1"])))
            if row is None or (status is not None and row.status != status):
                return []
            return [_row_result(row)]
        rows = [
            row
            for row in self._engine.rows.values()
            if row.tenant == params["tenant_1"]
            and row.task_id == params["task_id_1"]
            and row.execution_id == params["execution_id_1"]
            and row.operation == params["operation_1"]
            and (status is None or row.status == status)
        ]
        if "ORDER BY" in sql:
            assert "updated_at DESC" in sql
            rows.sort(key=lambda row: row.updated_at, reverse=True)
        return [_row_result(row) for row in rows]


def _row_result(row: _SideEffectRow):
    return SimpleNamespace(
        side_effect_key=row.side_effect_key,
        status=row.status,
        result=row.result,
        target=row.target,
    )


def test_key_is_deterministic_and_field_sensitive():
    base = SideEffectRef("AGENTDEV-1", "e1", "jira_transition", "In Progress")

    assert side_effect_key(base) == side_effect_key(
        SideEffectRef("AGENTDEV-1", "e1", "jira_transition", "In Progress")
    )
    assert side_effect_key(base) != side_effect_key(
        SideEffectRef("AGENTDEV-1", "e1", "jira_transition", "Done")
    )
    assert side_effect_key(base) != side_effect_key(
        SideEffectRef("AGENTDEV-1", "e2", "jira_transition", "In Progress")
    )
    assert side_effect_key(base) != side_effect_key(
        SideEffectRef("AGENTDEV-1", "e1", "jira_comment", "In Progress")
    )
    assert side_effect_key(base) != side_effect_key(
        SideEffectRef("AGENTDEV-2", "e1", "jira_transition", "In Progress")
    )


async def test_replay_returns_recorded_result_without_rerunning_effect():
    ledger = InMemorySideEffectLedger()
    ref = SideEffectRef("AGENTDEV-1", "e1", "jira_transition", "In Progress")
    calls: list[int] = []

    def effect():
        calls.append(1)
        return {"transitioned": True}

    first = await ledger.run_once(ref, effect)
    second = await ledger.run_once(ref, effect)

    assert first.replayed is False
    assert second.replayed is True
    assert len(calls) == 1
    assert second.result == {"transitioned": True}
    assert first.key == second.key


async def test_distinct_refs_each_execute():
    ledger = InMemorySideEffectLedger()
    calls: list[str] = []

    async def make(target: str):
        ref = SideEffectRef("AGENTDEV-1", "e1", "jira_comment", target)

        def effect():
            calls.append(target)
            return {"target": target}

        return await ledger.run_once(ref, effect)

    a = await make("pr_link")
    b = await make("summary")

    assert a.replayed is False
    assert b.replayed is False
    assert calls == ["pr_link", "summary"]


async def test_legacy_digest_based_intake_start_replays_for_the_same_ticket_repo():
    ledger = InMemorySideEffectLedger()
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    calls: list[str] = []

    async def start_legacy():
        calls.append("legacy")
        return {"workflow_id": "wf-legacy"}

    async def start_current():
        calls.append("current")
        return {"workflow_id": "wf-current"}

    first = await ledger.run_once(legacy, start_legacy)
    second = await ledger.run_once(current, start_current)

    assert first.replayed is False
    assert second.replayed is True
    assert calls == ["legacy"]
    assert second.result == {"workflow_id": "wf-legacy"}


async def test_legacy_pending_intake_start_is_completed_under_the_current_key():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="pending",
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start_current():
        calls.append("current")
        return {"workflow_id": "wf-current"}

    first = await ledger.run_once(current, start_current)
    second = await ledger.run_once(current, start_current)

    assert first.replayed is False
    assert second.replayed is True
    assert calls == ["current"]
    assert engine.rows["", side_effect_key(current)].status == "completed"
    assert engine.rows["", side_effect_key(current)].result == {"workflow_id": "wf-current"}


async def test_pending_legacy_intake_start_row_makes_the_current_key_reentrant():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="pending",
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))

    outcome = await ledger.reserve(current)

    assert outcome.replayed is False
    assert outcome.reentrant is True
    assert outcome.key == side_effect_key(current)


async def test_pending_legacy_intake_start_row_for_another_repo_is_not_reentrant():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-b")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="pending",
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))

    outcome = await ledger.reserve(current)

    assert outcome.replayed is False
    assert outcome.reentrant is False


async def test_the_most_recently_updated_legacy_intake_start_row_wins():
    stale = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    fresh = SideEffectRef("ADEV-1", "", "intake_start", "digest-2:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(stale),
                task_id=stale.task_id,
                execution_id=stale.execution_id,
                operation=stale.operation,
                target=stale.target,
                status="pending",
                updated_at=1,
            ),
            _SideEffectRow(
                side_effect_key=side_effect_key(fresh),
                task_id=fresh.task_id,
                execution_id=fresh.execution_id,
                operation=fresh.operation,
                target=fresh.target,
                status="completed",
                result={"workflow_id": "wf-fresh"},
                updated_at=2,
            ),
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))

    outcome = await ledger.reserve(current)

    assert outcome.replayed is True
    assert outcome.key == side_effect_key(fresh)
    assert outcome.result == {"workflow_id": "wf-fresh"}


async def test_legacy_completed_intake_start_replays_with_the_legacy_key():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="completed",
                result={"workflow_id": "wf-legacy"},
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start_current():
        calls.append("current")
        return {"workflow_id": "wf-current"}

    outcome = await ledger.run_once(current, start_current)

    assert outcome.replayed is True
    assert outcome.key == side_effect_key(legacy)
    assert outcome.key != side_effect_key(current)
    assert outcome.result == {"workflow_id": "wf-legacy"}
    assert calls == []
    assert ("", side_effect_key(current)) not in engine.rows


async def test_legacy_completed_intake_start_for_a_different_repo_does_not_replay():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-b")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="completed",
                result={"workflow_id": "wf-legacy"},
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start_current():
        calls.append("current")
        return {"workflow_id": "wf-current"}

    outcome = await ledger.run_once(current, start_current)

    assert outcome.replayed is False
    assert outcome.key == side_effect_key(current)
    assert calls == ["current"]
    assert engine.rows["", side_effect_key(current)].result == {"workflow_id": "wf-current"}


async def test_legacy_intake_repo_match_treats_underscores_literally():
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repoXa")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo_a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(legacy),
                task_id=legacy.task_id,
                execution_id=legacy.execution_id,
                operation=legacy.operation,
                target=legacy.target,
                status="completed",
                result={"workflow_id": "wf-legacy"},
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start_current():
        calls.append("current")
        return {"workflow_id": "wf-current"}

    outcome = await ledger.run_once(current, start_current)

    assert outcome.replayed is False
    assert calls == ["current"]
    assert engine.rows["", side_effect_key(current)].result == {"workflow_id": "wf-current"}


async def test_supports_async_effect_for_evidence_writes():
    ledger = InMemorySideEffectLedger()
    ref = SideEffectRef("AGENTDEV-1", "e1", "evidence_write", "content-hash-1")
    writes: list[str] = []

    async def persist():
        writes.append("content-hash-1")
        return {"artifact_id": "a1"}

    first = await ledger.run_once(ref, persist)
    second = await ledger.run_once(ref, persist)

    assert first.result == {"artifact_id": "a1"}
    assert second.replayed is True
    assert writes == ["content-hash-1"]


async def test_reserving_a_still_pending_ref_again_reports_reentry():
    ledger = InMemorySideEffectLedger()
    ref = SideEffectRef("AGENTDEV-1", "e1", "github.commit", "demo:agent/AGENTDEV-1")

    first = await ledger.reserve(ref)
    second = await ledger.reserve(ref)

    assert (first.replayed, first.reentrant) == (False, False)
    assert (second.replayed, second.reentrant) == (False, True)


async def test_reserving_after_completion_replays_rather_than_reentering():
    ledger = InMemorySideEffectLedger()
    ref = SideEffectRef("AGENTDEV-1", "e1", "github.commit", "demo:agent/AGENTDEV-1")

    await ledger.reserve(ref)
    await ledger.record(ref, {"sha": "abc"})
    outcome = await ledger.reserve(ref)

    assert outcome.replayed is True
    assert outcome.reentrant is False
    assert outcome.result == {"sha": "abc"}


async def test_pending_legacy_intake_start_makes_the_current_key_reentrant():
    ledger = InMemorySideEffectLedger()
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-a")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")

    await ledger.reserve(legacy)
    outcome = await ledger.reserve(current)

    assert outcome.replayed is False
    assert outcome.reentrant is True


async def test_pending_intake_start_for_a_different_repo_is_not_reentrant():
    ledger = InMemorySideEffectLedger()
    legacy = SideEffectRef("ADEV-1", "", "intake_start", "digest-1:repo-b")
    current = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")

    await ledger.reserve(legacy)
    outcome = await ledger.reserve(current)

    assert outcome.replayed is False
    assert outcome.reentrant is False


async def test_a_live_reservation_makes_a_concurrent_run_in_flight():
    ref = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine([])
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start_inner():
        calls.append("inner")
        return {"workflow_id": "wf-inner"}

    async def start_outer():
        inner = await ledger.run_once(ref, start_inner)
        assert inner.in_flight is True and inner.result is None
        calls.append("outer")
        return {"workflow_id": "wf-outer"}

    outcome = await ledger.run_once(ref, start_outer)

    assert calls == ["outer"]
    assert outcome.result == {"workflow_id": "wf-outer"}


async def test_a_stale_reservation_is_taken_over_and_run():
    ref = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine(
        [
            _SideEffectRow(
                side_effect_key=side_effect_key(ref),
                task_id=ref.task_id,
                execution_id=ref.execution_id,
                operation=ref.operation,
                target=ref.target,
                status="pending",
                updated_at=STALE,
            )
        ]
    )
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))

    async def start():
        return {"workflow_id": "wf"}

    outcome = await ledger.run_once(ref, start)

    assert outcome.in_flight is False
    assert engine.rows["", side_effect_key(ref)].status == "completed"


async def test_a_failed_effect_releases_its_reservation_for_the_next_caller():
    ref = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")
    engine = _FakeEngine([])
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))

    async def fail():
        raise RuntimeError("database unavailable")

    async def start():
        return {"workflow_id": "wf"}

    with pytest.raises(RuntimeError):
        await ledger.run_once(ref, fail)
    retried = await ledger.run_once(ref, start)

    assert retried.in_flight is False
    assert retried.result == {"workflow_id": "wf"}


async def test_the_in_memory_ledger_refuses_a_concurrent_run_of_the_same_effect():
    ledger = InMemorySideEffectLedger()
    ref = SideEffectRef("ADEV-1", "", "intake_start", "ADEV-1:repo-a")

    async def start_inner():
        raise AssertionError("a concurrent run must not run the effect")

    async def start_outer():
        assert (await ledger.run_once(ref, start_inner)).in_flight is True
        return {"workflow_id": "wf"}

    assert (await ledger.run_once(ref, start_outer)).result == {"workflow_id": "wf"}


def _completed_row(ref: SideEffectRef, workflow_id: str) -> _SideEffectRow:
    return _SideEffectRow(
        side_effect_key=side_effect_key(ref),
        task_id=ref.task_id,
        execution_id=ref.execution_id,
        operation=ref.operation,
        target=ref.target,
        status="completed",
        result={"workflow_id": workflow_id},
    )


def _tenant_start(tenant: str) -> SideEffectRef:
    return SideEffectRef(
        "ADEV-1", "", "intake_start", intake_start_target("ADEV-1", "repo-a", tenant)
    )


def test_the_intake_start_target_keeps_the_repository_last_and_names_the_tenant():
    target = intake_start_target("ADEV-1", "repo-a", "beta")

    assert intake_start_target_repo("intake_start", target) == "repo-a"
    assert intake_start_target_tenant(target) == "beta"
    assert intake_start_target_tenant(intake_start_target("ADEV-1", "repo-a")) == ""
    assert intake_start_target_tenant("digest-1:repo-a") == ""


@pytest.mark.parametrize("ledger_kind", ["memory", "postgres"])
async def test_two_tenants_start_the_same_issue_in_the_same_repository(ledger_kind):
    ledger: Any = (
        InMemorySideEffectLedger()
        if ledger_kind == "memory"
        else PostgresSideEffectLedger(cast(AsyncEngine, _FakeEngine([])))
    )
    calls: list[str] = []

    def start(tenant: str):
        async def effect():
            calls.append(tenant)
            return {"workflow_id": f"wf-{tenant}"}

        return effect

    adp = await ledger.run_once(_tenant_start("adp"), start("adp"))
    beta = await ledger.run_once(_tenant_start("beta"), start("beta"))

    assert adp.replayed is False
    assert beta.replayed is False
    assert calls == ["adp", "beta"]


@pytest.mark.parametrize("untenanted_target", ["ADEV-1:repo-a", "digest-1:repo-a"])
async def test_a_tenant_does_not_replay_a_start_recorded_without_a_tenant(untenanted_target):
    untenanted = SideEffectRef("ADEV-1", "", "intake_start", untenanted_target)
    engine = _FakeEngine([_completed_row(untenanted, "wf-before-tenants")])
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    calls: list[str] = []

    async def start():
        calls.append("adp")
        return {"workflow_id": "wf-adp"}

    outcome = await ledger.run_once(_tenant_start("adp"), start)

    assert outcome.replayed is False
    assert calls == ["adp"]


async def test_two_tenants_keep_their_own_record_of_one_side_effect():
    engine = _FakeEngine([])
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    ref = SideEffectRef("ADEV-1", "e1", "jira_comment", "summary")
    calls: list[str] = []

    def comment(tenant: str):
        def effect():
            calls.append(tenant)
            return {"tenant": tenant}

        return effect

    adp = await ledger.run_once(replace(ref, tenant="adp"), comment("adp"))
    beta = await ledger.run_once(replace(ref, tenant="beta"), comment("beta"))

    assert (adp.replayed, beta.replayed) == (False, False)
    assert calls == ["adp", "beta"]
    assert engine.rows["beta", side_effect_key(ref)].result == {"tenant": "beta"}


async def test_a_ref_without_a_tenant_is_recorded_for_the_tenant_the_process_serves(monkeypatch):
    monkeypatch.setenv("TENANT", "adp")
    engine = _FakeEngine([])
    ledger = PostgresSideEffectLedger(cast(AsyncEngine, engine))
    ref = SideEffectRef("ADEV-1", "e1", "jira_comment", "summary")

    await ledger.run_once(ref, lambda: {"done": True})

    assert set(engine.rows) == {("adp", side_effect_key(ref))}
