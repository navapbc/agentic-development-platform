from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from services.orchestration.redo import RedoRoute, release_check
from services.orchestration.release_floor import ReleaseFloor, parse_release_floor
from services.orchestration.suspension import SUSPENSION_STATE_QUERY

BUILD = "0.3.0.20261201000000"
OLD = "0.3.0.20261130000000"
DIGEST = "sha256:" + "d" * 64
FLOOR = parse_release_floor(
    {
        "config_version": 1,
        "floors": [
            {
                "minimum_build": "0.3.0.20261130160000",
                "reason": "semgrep missed findings",
                "advisory": "Redo the run",
                "invalidates": [{"stage": "gates", "digests": [DIGEST]}],
            }
        ],
    },
    "release-floor.yaml",
)


class _Handle:
    def __init__(self, *, pinned: str, state: dict, describable: bool = True) -> None:
        self._pinned, self._state, self._describable = pinned, state, describable

    async def describe(self):
        from temporalio.api.workflow.v1 import WorkflowExecutionVersioningInfo

        if not self._describable:
            raise RuntimeError("no such run")
        info = WorkflowExecutionVersioningInfo()
        info.deployment_version.build_id = self._pinned
        return SimpleNamespace(
            raw_description=SimpleNamespace(
                workflow_execution_info=SimpleNamespace(versioning_info=info)
            )
        )

    async def query(self, name, **kwargs):
        if name == SUSPENSION_STATE_QUERY:
            return self._state
        raise RuntimeError("this build has no such query")


class _Client:
    def __init__(self, handle: _Handle) -> None:
        self._handle = handle

    def get_workflow_handle(self, workflow_id):
        return self._handle


async def _check(handle: _Handle, images: list[str]):
    async def recorded(execution_id):
        return images

    return await release_check(
        _Client(handle),
        SimpleNamespace(agent_build_id=BUILD),
        "wf",
        "exec",
        floor=FLOOR,
        images=recorded,
    )


async def test_a_policy_park_whose_scanner_digest_is_invalidated_refuses_approve() -> None:
    handle = _Handle(
        pinned=BUILD, state={"stage": "policy", "parked_build_id": BUILD, "park_key": "p"}
    )

    checked = await _check(handle, [f"semgrep:1.177.0@{DIGEST}"])

    assert "invalidates the gates output" in checked.approve_refusal()
    assert checked.redo_route() is RedoRoute.RERUN


async def test_a_run_that_cannot_be_described_is_never_ended_and_blocks_approve_under_a_floor():
    handle = _Handle(pinned=BUILD, state={"stage": "plan", "park_key": "p"}, describable=False)

    checked = await _check(handle, [])

    assert "below the release floor" in checked.approve_refusal()
    assert not checked.stuck
    assert checked.redo_route() is RedoRoute.RERUN
    assert replace(checked, floor=ReleaseFloor()).approve_refusal() == ""


async def test_a_run_that_does_not_report_its_park_cannot_be_approved_past_invalidations() -> None:
    handle = _Handle(pinned=BUILD, state={})

    checked = await _check(handle, [])

    assert "did not report the park it waits on" in checked.approve_refusal()


async def test_a_park_without_a_recorded_build_is_judged_by_its_pinned_build() -> None:
    handle = _Handle(pinned=OLD, state={"stage": "plan", "park_key": "p"})

    checked = await _check(handle, [])

    assert checked.output_build == OLD
    assert checked.redo_route() is RedoRoute.RESTART


async def _admit(monkeypatch, images: list[str], stage: str):
    from scripts import config
    from services.orchestration import redo, release_floor
    from services.orchestration.temporal_activities.redo import (
        AdmitApprovalRequest,
        admit_approval,
    )

    async def recorded(execution_id):
        return images

    monkeypatch.setattr(redo, "recorded_scanner_images", recorded)
    monkeypatch.setattr(release_floor, "load_release_floor", lambda: FLOOR)
    monkeypatch.setattr(
        config, "get_settings", lambda: SimpleNamespace(agent_build_id=BUILD), raising=False
    )
    return await admit_approval(AdmitApprovalRequest("exec", park_build_id=OLD, park_stage=stage))


async def test_a_moved_run_with_no_invalidated_output_is_admitted(monkeypatch) -> None:
    assert (await _admit(monkeypatch, [], "plan")).refusal == ""


async def test_an_approval_on_invalidated_scanner_output_is_refused_in_the_run(monkeypatch) -> None:
    result = await _admit(monkeypatch, [f"semgrep:1.177.0@{DIGEST}"], "policy")

    assert "invalidates the gates output" in result.refusal
