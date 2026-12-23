from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from database.models.schema import executions, suspended_flows
from scripts.config import Settings
from services.orchestration.repair_decision import (
    PostgresRepairDecisionStore,
    RepairDecisionResult,
    TemporalRepairSignaller,
    resume_repair,
)
from services.orchestration.suspension import SuspendReason
from sqlalchemy import Engine, create_engine, event, insert
from temporalio.client import WorkflowQueryFailedError, WorkflowQueryRejectedError
from temporalio.service import RPCError, RPCStatusCode


class _Store:
    def __init__(self, parked: list[str]) -> None:
        self._parked = parked
        self.asked: list[str] = []

    async def parked_workflow_ids(self, issue_key: str) -> list[str]:
        self.asked.append(issue_key)
        return self._parked


class _Signaller:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool, str]] = []

    async def signal_repair_decision(self, workflow_id: str, *, retry: bool, actor: str) -> None:
        self.sent.append((workflow_id, retry, actor))


@pytest.mark.asyncio
async def test_retry_decision_signals_the_parked_workflow():
    store = _Store(["draft-pr-ADSER-24-intake-39d2c862"])
    signaller = _Signaller()

    result = await resume_repair(
        "ADSER-24", retry=True, actor="operator", store=store, signaller=signaller
    )

    assert isinstance(result, RepairDecisionResult)
    assert result.resumed
    assert result.retry is True
    assert signaller.sent == [("draft-pr-ADSER-24-intake-39d2c862", True, "operator")]
    assert "Sent the retry decision for" in result.message


@pytest.mark.asyncio
async def test_abandon_decision_signals_the_parked_workflow():
    store = _Store(["draft-pr-ADSER-24-intake-39d2c862"])
    signaller = _Signaller()

    result = await resume_repair(
        "ADSER-24", retry=False, actor="release-manager", store=store, signaller=signaller
    )

    assert result.retry is False
    assert signaller.sent == [("draft-pr-ADSER-24-intake-39d2c862", False, "release-manager")]
    assert "Sent the abandon decision for" in result.message


@pytest.mark.asyncio
async def test_no_parked_workflow_is_a_noop():
    store = _Store([])
    signaller = _Signaller()

    result = await resume_repair(
        "ADSER-99", retry=True, actor="operator", store=store, signaller=signaller
    )

    assert not result.resumed
    assert signaller.sent == []
    assert "nothing to resume" in result.message


@pytest.mark.asyncio
async def test_every_parked_workflow_for_the_issue_receives_the_decision():
    store = _Store(["wf-a", "wf-b"])
    signaller = _Signaller()

    result = await resume_repair(
        "ADSER-24", retry=True, actor="operator", store=store, signaller=signaller
    )

    assert result.signalled == ("wf-a", "wf-b")
    assert [wid for wid, _, _ in signaller.sent] == ["wf-a", "wf-b"]


class _SqliteEngine:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def connect(self):
        with self._engine.connect() as conn:
            yield _Connection(conn)


class _Connection:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, statement):
        return self._conn.execute(statement)


@pytest.fixture
def parked_engine() -> Iterator[_SqliteEngine]:
    sync = create_engine("sqlite://")
    event.listen(
        sync,
        "connect",
        lambda conn, _: conn.execute("ATTACH DATABASE ':memory:' AS agent_platform"),
    )
    with sync.begin() as conn:
        executions.create(conn)
        suspended_flows.create(conn)
        for workflow_id, reason in (
            ("wf-repair", SuspendReason.AWAITING_HUMAN),
            ("wf-limit", SuspendReason.LIMIT_REACHED),
        ):
            conn.execute(
                insert(executions).values(
                    execution_id=workflow_id,
                    task_id="ADSER-24",
                    state="AWAITING_HUMAN",
                    workflow_id=workflow_id,
                    tenant="alpha",
                )
            )
            conn.execute(
                insert(suspended_flows).values(
                    workflow_id=workflow_id,
                    reason=reason.value,
                    resume_on="human_approval",
                    stage="repair",
                    tenant="alpha",
                )
            )
    yield _SqliteEngine(sync)
    sync.dispose()


@pytest.mark.parametrize(
    ("retry", "expected"),
    [(True, ["wf-repair"]), (False, ["wf-limit", "wf-repair"])],
)
async def test_a_retry_skips_a_run_parked_at_its_limit_and_an_abandon_reaches_it(
    parked_engine, retry, expected
):
    store = PostgresRepairDecisionStore(parked_engine, tenant="alpha", exclude_limit_parks=retry)

    assert sorted(await store.parked_workflow_ids("ADSER-24")) == expected


class _Handle:
    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome

    async def query(self, name: str, **_: Any) -> Any:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _Client:
    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome

    def get_workflow_handle(self, workflow_id: str) -> _Handle:
        return _Handle(self._outcome)


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ({"reason": SuspendReason.LIMIT_REACHED.value}, SuspendReason.LIMIT_REACHED.value),
        (RPCError("worker unavailable", RPCStatusCode.DEADLINE_EXCEEDED, b""), None),
        (WorkflowQueryFailedError("the worker could not replay the history"), None),
        (WorkflowQueryRejectedError(None), None),
    ],
    ids=["queried", "rpc failed", "query failed", "query rejected"],
)
async def test_the_signaller_reads_the_live_park_reason_or_reports_none_on_a_failed_query(
    monkeypatch, outcome, reason
):
    async def connect(*args: Any, **kwargs: Any) -> _Client:
        return _Client(outcome)

    monkeypatch.setattr("services.temporal_client.connect", connect)

    assert await TemporalRepairSignaller(Settings()).park_reason("wf-1") == reason
