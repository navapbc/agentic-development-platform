from __future__ import annotations

from scripts.config import get_settings
from services.integration.slack.dispatcher import update_id
from services.orchestration import redo, worker_versioning
from services.orchestration.gate_decision import GateVerdict, TemporalGateDecider, resume_gate
from services.orchestration.redo import ReleaseCheck
from services.orchestration.release_floor import parse_release_floor
from services.orchestration.temporal_workflows.draft_pull_request import ParkDecisionOutcome

BUILD = "0.3.0.20261201000000"
OLD = "0.3.0.20261130000000"
PARK = "intake-39d2c862:plan:plan:1"
WORKFLOW = "draft-pr-ADSER-24-intake-39d2c862"
FLOOR = parse_release_floor(
    {
        "config_version": 1,
        "floors": [
            {
                "minimum_build": "0.3.0.20261130160000",
                "reason": "the plan gate dropped its checks",
                "advisory": "Redo the run",
            }
        ],
    },
    "release-floor.yaml",
)


class _Store:
    def __init__(self, parked: list[tuple[str, str]]) -> None:
        self._parked = parked

    async def parked_workflows(self, issue_key: str) -> list[tuple[str, str]]:
        return self._parked


class _Handle:
    def __init__(self, state: dict[str, str]) -> None:
        self.state = state
        self.updates: list[tuple[str, list, str]] = []

    async def query(self, name, **kwargs):
        return self.state

    async def execute_update(self, update, *, args, id, result_type):
        self.updates.append((update, list(args), id))
        return ParkDecisionOutcome(
            update, args[1] if update == "apply_gate_decision" else "", "", True
        )


class _Client:
    def __init__(self, handle: _Handle) -> None:
        self.handle = handle

    def get_workflow_handle(self, workflow_id):
        return self.handle


def _decider(monkeypatch, *, pinned: str = BUILD, output: str = BUILD):
    async def no_repin(client, settings, workflow_id):
        return None

    async def check(client, settings, workflow_id, execution_id):
        return ReleaseCheck(
            build=BUILD, pinned_build=pinned, output_build=output, park_stage="plan", floor=FLOOR
        )

    monkeypatch.setattr(worker_versioning, "repin_if_replayable", no_repin)
    monkeypatch.setattr(redo, "release_check", check)
    handle = _Handle({"reason": "awaiting_human", "stage": "plan", "park_key": PARK})
    settings = get_settings().model_copy(update={"tenant": "adp", "agent_build_id": BUILD})
    return handle, TemporalGateDecider(settings, _Client(handle), actor_type="operator")


async def _decide(decider, verdict: GateVerdict):
    return await resume_gate(
        "ADSER-24",
        gate="plan",
        verdict=verdict,
        actor="tech-lead",
        store=_Store([(WORKFLOW, "intake-39d2c862")]),
        decider=decider,
    )


async def test_an_approve_sends_the_keyed_update_under_the_slack_update_id(monkeypatch) -> None:
    handle, decider = _decider(monkeypatch)

    result = await _decide(decider, GateVerdict.APPROVE)

    assert result.resumed
    assert handle.updates == [
        ("apply_gate_decision", [PARK, True, "tech-lead", "operator", ""], update_id("adp", PARK))
    ]


async def test_a_redo_sends_the_redo_update_under_the_same_update_id(monkeypatch) -> None:
    handle, decider = _decider(monkeypatch, output=OLD)

    await _decide(decider, GateVerdict.REDO)

    assert handle.updates == [
        ("apply_redo_decision", [PARK, "tech-lead", "operator", ""], update_id("adp", PARK))
    ]


async def test_an_approve_on_a_run_below_the_floor_is_refused_and_sends_nothing(
    monkeypatch,
) -> None:
    handle, decider = _decider(monkeypatch, pinned=OLD, output=OLD)

    result = await _decide(decider, GateVerdict.APPROVE)

    assert not result.resumed
    assert "below the release floor (the plan gate dropped its checks)" in result.message
    assert handle.updates == []


async def test_a_redo_on_a_run_that_cannot_move_restarts_it(monkeypatch) -> None:
    from services.orchestration import task_restart

    handle, decider = _decider(monkeypatch, pinned=OLD, output=OLD)
    restarted = []

    async def restart(client, settings, **kwargs):
        restarted.append(kwargs["workflow_id"])
        return task_restart.RestartResultSummary(True, "ADSER-24 restarted")

    monkeypatch.setattr(task_restart, "restart_from_plan", restart)

    class _Engine:
        async def dispose(self):
            return None

    monkeypatch.setattr(
        "services.orchestration.gate_decision.create_platform_engine", lambda url: _Engine()
    )

    result = await _decide(decider, GateVerdict.REDO)

    assert result.resumed
    assert restarted == [WORKFLOW]
    assert handle.updates == []


async def test_a_redo_on_a_current_run_changes_nothing(monkeypatch) -> None:
    handle, decider = _decider(monkeypatch)

    result = await _decide(decider, GateVerdict.REDO)

    assert not result.resumed
    assert "nothing to redo" in result.message
    assert handle.updates == []


async def test_no_parked_workflow_is_a_noop(monkeypatch) -> None:
    _, decider = _decider(monkeypatch)

    result = await resume_gate(
        "ADSER-24",
        gate="plan",
        verdict=GateVerdict.APPROVE,
        actor="tech-lead",
        store=_Store([]),
        decider=decider,
    )

    assert not result.resumed
    assert "has no workflow parked at a human gate" in result.message


async def test_an_approve_on_an_unkeyed_park_is_measured_against_the_floor(monkeypatch) -> None:
    handle, decider = _decider(monkeypatch, pinned=OLD, output=OLD)
    handle.state = {"reason": "awaiting_human", "stage": "plan", "park_key": ""}
    signals = []

    async def signal(name, args):
        signals.append(name)

    handle.signal = signal

    result = await _decide(decider, GateVerdict.APPROVE)

    assert not result.resumed
    assert "below the release floor" in result.message
    assert signals == []
