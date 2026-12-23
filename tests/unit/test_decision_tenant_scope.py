"""A tenant's gate, repair, and restart decisions reach only that tenant's parked runs.

Every tenant's workflows share one Temporal namespace, so an issue key that two tenants both
track names a parked run in each. The decision stores read the platform executions table, and the
tenant scope is what keeps a decision from signalling the other tenant's run.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from database.models.schema import executions, suspended_flows
from scripts.config import Settings
from services.orchestration import gate_decision, repair_decision, task_restart
from services.orchestration.intake_retry import WorkflowLiveness
from services.orchestration.suspension import SuspendReason
from sqlalchemy import Engine, create_engine, event, insert

ISSUE = "PROJ-12"
PARKED = {"alpha": "wf-alpha", "beta": "wf-beta", "": "wf-empty"}


class _SqliteEngine:
    """Run the stores' statements against an in-memory executions table."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def connect(self):
        with self._engine.connect() as conn:
            yield _Connection(conn)

    async def dispose(self) -> None:
        return None


class _Connection:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, statement):
        return self._conn.execute(statement)


@pytest.fixture
def engine() -> Iterator[_SqliteEngine]:
    sync = create_engine("sqlite://")
    event.listen(
        sync,
        "connect",
        lambda conn, _: conn.execute("ATTACH DATABASE ':memory:' AS agent_platform"),
    )
    with sync.begin() as conn:
        executions.create(conn)
        suspended_flows.create(conn)
        for tenant, workflow_id in PARKED.items():
            conn.execute(
                insert(executions).values(
                    execution_id=workflow_id,
                    task_id=ISSUE,
                    state="AWAITING_HUMAN",
                    workflow_id=workflow_id,
                    tenant=tenant,
                )
            )
        conn.execute(
            insert(executions).values(
                execution_id="wf-alpha-running",
                task_id=ISSUE,
                state="IMPLEMENTING",
                workflow_id="wf-alpha-running",
                tenant="alpha",
            )
        )
    yield _SqliteEngine(sync)
    sync.dispose()


class _Signaller:
    def __init__(self, _settings: Any = None) -> None:
        self.signalled: list[str] = []
        _SENT.append(self)

    async def signal_gate_decision(
        self, workflow_id: str, *, gate: str, approved: bool, actor: str
    ) -> None:
        self.signalled.append(workflow_id)

    async def signal_repair_decision(self, workflow_id: str, *, retry: bool, actor: str) -> None:
        self.signalled.append(workflow_id)

    async def park_reason(self, workflow_id: str) -> str | None:
        return _LIVE_REASONS.get(workflow_id, "")


_SENT: list[_Signaller] = []
_LIVE_REASONS: dict[str, str | None] = {}


async def _connect(*args, **kwargs) -> object:
    return object()


class _Decider(_Signaller):
    def __init__(self, _settings: Any = None, _client: Any = None, **kwargs: Any) -> None:
        super().__init__(_settings)

    async def decide(self, workflow_id, execution_id, *, gate, verdict, actor):
        from services.orchestration.gate_decision import GateOutcome

        self.signalled.append(workflow_id)
        return GateOutcome(workflow_id, True, f"{verdict} sent")


@pytest.fixture
def platform(engine, monkeypatch) -> Iterator[None]:
    _SENT.clear()
    _LIVE_REASONS.clear()
    for module in (gate_decision, repair_decision, task_restart):
        monkeypatch.setattr(module, "create_platform_engine", lambda _url: engine)
    monkeypatch.setattr(gate_decision, "TemporalGateDecider", _Decider)
    monkeypatch.setattr("services.temporal_client.connect", _connect)
    monkeypatch.setattr(repair_decision, "TemporalRepairSignaller", _Signaller)
    monkeypatch.setattr(task_restart, "TemporalRepairSignaller", _Signaller)
    yield
    _SENT.clear()


@pytest.mark.parametrize(
    ("tenant", "expected"),
    [("alpha", ["wf-alpha"]), ("beta", ["wf-beta"]), ("", ["wf-empty"])],
)
async def test_a_gate_decision_reaches_only_the_tenants_parked_run(platform, tenant, expected):
    result = await gate_decision.run_gate_decision(
        ISSUE,
        gate="plan",
        verdict=gate_decision.GateVerdict.APPROVE,
        settings=Settings(tenant=tenant),
    )

    assert sorted(outcome.workflow_id for outcome in result.outcomes) == expected
    assert sorted(_SENT[0].signalled) == expected


@pytest.mark.parametrize(
    ("tenant", "expected"),
    [("alpha", ["wf-alpha"]), ("beta", ["wf-beta"]), ("", ["wf-empty"])],
)
async def test_a_repair_decision_reaches_only_the_tenants_parked_run(platform, tenant, expected):
    result = await repair_decision.run_repair_decision(
        ISSUE, retry=True, settings=Settings(tenant=tenant)
    )

    assert sorted(result.signalled) == expected
    assert sorted(_SENT[0].signalled) == expected


def _park_at_limit(engine: _SqliteEngine, workflow_id: str, *, issue: str = ISSUE) -> None:
    with engine._engine.begin() as conn:
        conn.execute(
            insert(executions).values(
                execution_id=workflow_id,
                task_id=issue,
                state="AWAITING_HUMAN",
                workflow_id=workflow_id,
                tenant="alpha",
            )
        )
        conn.execute(
            insert(suspended_flows).values(
                workflow_id=workflow_id,
                reason=SuspendReason.LIMIT_REACHED.value,
                resume_on="limit_grant",
                tenant="alpha",
            )
        )


@pytest.mark.parametrize(
    ("retry", "expected"), [(True, ["wf-alpha"]), (False, ["wf-alpha", "wf-alpha-limit"])]
)
async def test_a_retry_skips_the_tenants_run_parked_at_its_limit(platform, engine, retry, expected):
    _park_at_limit(engine, "wf-alpha-limit")

    result = await repair_decision.run_repair_decision(
        ISSUE, retry=retry, settings=Settings(tenant="alpha")
    )

    assert sorted(result.signalled) == expected
    assert sorted(_SENT[0].signalled) == expected
    if retry:
        assert result.limit_parked == ("wf-alpha-limit",)
        assert "skipped the runs parked at a limit (wf-alpha-limit)" in result.message
    else:
        assert result.limit_parked == ()


async def test_a_retry_names_the_runs_parked_at_their_limit(platform, engine):
    _park_at_limit(engine, "wf-limit", issue="PROJ-13")

    result = await repair_decision.run_repair_decision(
        "PROJ-13", retry=True, settings=Settings(tenant="alpha")
    )

    assert not result.resumed
    assert result.limit_parked == ("wf-limit",)
    assert "wf-limit" in result.message
    assert "inv repair --abandon" in result.message


async def test_a_retry_skips_a_run_whose_live_park_is_a_limit_park_before_it_is_stored(platform):
    _LIVE_REASONS["wf-alpha"] = SuspendReason.LIMIT_REACHED.value

    result = await repair_decision.run_repair_decision(
        ISSUE, retry=True, settings=Settings(tenant="alpha")
    )

    assert result.signalled == ()
    assert result.limit_parked == ("wf-alpha",)
    assert _SENT[0].signalled == []
    assert "inv repair --abandon" in result.message


async def test_a_retry_skips_a_run_whose_park_cannot_be_read(platform, engine):
    _park_at_limit(engine, "wf-alpha-limit")
    _LIVE_REASONS["wf-alpha"] = None

    result = await repair_decision.run_repair_decision(
        ISSUE, retry=True, settings=Settings(tenant="alpha")
    )

    assert result.signalled == ()
    assert result.unconfirmed == ("wf-alpha",)
    assert result.limit_parked == ("wf-alpha-limit",)
    assert _SENT[0].signalled == []
    assert "could not be read (wf-alpha)" in result.message
    assert "parked at a limit (wf-alpha-limit)" in result.message


class _IntakeStore:
    def __init__(self, _engine: Any, *, tenant: str) -> None:
        self.tenant = tenant

    async def workflow_ids(self, issue_key: str) -> list[str]:
        return []

    async def clear_intake_dedup(self, issue_key: str, repo: str | None) -> int:
        return 1

    async def mark_non_terminal_failed(self, issue_key: str) -> int:
        return 0

    async def clear_sequence_gate(self, issue_key: str) -> int:
        return 0

    async def clear_work_claims(self, issue_key: str) -> int:
        return 0


async def test_a_restart_abandons_only_the_tenants_parked_run(platform, monkeypatch):
    async def ended(_workflow_id: str) -> WorkflowLiveness:
        return WorkflowLiveness.ENDED

    monkeypatch.setattr(task_restart, "PostgresIntakeRetryStore", _IntakeStore)
    monkeypatch.setattr(task_restart, "temporal_workflow_liveness", lambda _settings: ended)
    monkeypatch.setattr(task_restart, "build_intake_cursor_release", lambda _settings: None)

    result = await task_restart.run_restart_task(ISSUE, settings=Settings(tenant="alpha"))

    assert result.abandoned == ("wf-alpha",)
    assert _SENT[0].signalled == ["wf-alpha"]
