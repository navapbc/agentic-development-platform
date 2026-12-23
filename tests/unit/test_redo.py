from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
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


async def _offer(monkeypatch, *, pinned_files: dict[str, str], epoch: int = 0):
    from scripts import config
    from services.coordination import manifest
    from services.integration.tenant_config import BundleIdentity
    from services.orchestration.temporal_activities import redo as activities

    active = BundleIdentity("adp", "directory", {"gates": "a"})
    pinned = BundleIdentity("adp", "directory", pinned_files).to_manifest()
    pins = {epoch: manifest.RecordedPin("adp", pinned)}
    epochs = []

    async def recorded(execution_id, engine=None, *, epoch=0):
        epochs.append(epoch)
        return pins.get(epoch)

    monkeypatch.setattr(manifest, "recorded_pin", recorded)
    monkeypatch.setattr(activities, "_active_bundle", lambda: active)
    monkeypatch.setattr(
        config, "get_settings", lambda: SimpleNamespace(agent_build_id=BUILD), raising=False
    )
    offer = await activities.redo_offer(
        activities.RedoOfferRequest("exec", park_build_id=BUILD, pin_epoch=epoch)
    )
    return offer.offered, epochs


async def test_a_park_on_this_build_offers_redo_when_its_recorded_pin_is_not_the_active_bundle(
    monkeypatch,
) -> None:
    assert await _offer(monkeypatch, pinned_files={"gates": "b"}, epoch=2) == (True, [2])


async def test_a_park_on_this_build_pinned_to_the_active_bundle_offers_no_redo(
    monkeypatch,
) -> None:
    assert await _offer(monkeypatch, pinned_files={"gates": "a"}) == (False, [0])


TAG = "host.docker.internal:5001/buildah:adp-local-v1"
_TAG_MANIFEST = "https://host.docker.internal:5001/v2/buildah/manifests/adp-local-v1"


def _sha(character: str) -> str:
    return "sha256:" + character * 64


class _Registry:
    """The workstation registry, which answers the tag with the digest it names now."""

    def __init__(self) -> None:
        self.digest: str | None = _sha("1")

    def __call__(self, request):
        import httpx

        assert (request.method, str(request.url)) == ("HEAD", _TAG_MANIFEST)
        if self.digest is None:
            return httpx.Response(503)
        return httpx.Response(200, headers={"Docker-Content-Digest": self.digest})


@pytest.fixture
def tagged_run(monkeypatch, tmp_path):
    """A run of a tenant whose builder image is a tag, with its pins and adoptions held in memory.

    Epoch 0 pins the active bundle with the tag at the registry's first digest.
    """
    import httpx
    from services.coordination import manifest
    from services.integration import image_resolution
    from services.integration.tenant_config import BundleIdentity
    from services.orchestration import redo, release_floor
    from services.orchestration.temporal_activities import persistence
    from services.orchestration.temporal_activities import redo as activities
    from tests.support import configure_tenant, hermetic_settings, write_image_policy

    bundle = configure_tenant(monkeypatch, tmp_path)
    write_image_policy(
        tmp_path, "config_version: 1\npreset: client-development\nregistries: [docker.io/]\n"
    )
    (bundle / "repositories.yaml").write_text("config_version: 1\nrepositories: {}\n")
    settings = hermetic_settings(gate_engine_builder_image=TAG)
    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)
    registry = _Registry()
    monkeypatch.setattr(
        image_resolution,
        "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(registry)),
    )
    active = BundleIdentity("adp", "directory", {"checks": "c2"})
    pins = {0: manifest.RecordedPin("adp", active.to_manifest(), {TAG: f"{TAG}@{_sha('1')}"})}
    events = []

    async def recorded_pin(execution_id, engine=None, *, epoch=0):
        return pins.get(epoch)

    async def record(event):
        events.append(event)
        epoch = int(event.event_id.rsplit(":", 1)[-1])
        ids = event.correlation_ids
        pins[epoch] = manifest.RecordedPin(
            ids["tenant"], ids["config_bundle"], ids["image_digests"]
        )
        return event.event_id

    async def images(execution_id):
        return []

    monkeypatch.setattr(manifest, "recorded_pin", recorded_pin)
    monkeypatch.setattr(activities, "_active_bundle", lambda: active)
    monkeypatch.setattr(persistence, "record_audit_event", record)
    monkeypatch.setattr(redo, "recorded_scanner_images", images)
    monkeypatch.setattr(release_floor, "load_release_floor", lambda: FLOOR)
    return SimpleNamespace(
        registry=registry, pins=pins, events=events, active=active, settings=settings
    )


async def _offered(epoch: int) -> bool:
    from services.orchestration.temporal_activities import redo as activities

    offer = await activities.redo_offer(activities.RedoOfferRequest("exec", pin_epoch=epoch))
    return offer.offered


async def _adopt(stage: str = "plan", epoch: int = 0):
    from services.orchestration.temporal_activities import redo as activities

    return await activities.adopt_redo(
        activities.AdoptRedoRequest(
            "exec",
            park_build_id=BUILD,
            park_stage=stage,
            pin_epoch=epoch,
            park_key=f"exec:{stage}:1",
        )
    )


async def test_a_redo_records_the_adopted_bundle_under_the_next_pin_epoch(tagged_run) -> None:
    tagged_run.pins[2] = tagged_run.pins[0]
    tagged_run.registry.digest = _sha("2")

    result = await _adopt(epoch=2)

    (event,) = tagged_run.events
    assert (result.pin_epoch, result.refusal) == (3, "")
    assert event.event_id == "exec:CONFIG_BUNDLE_ADOPTED:3"
    assert event.correlation_ids["config_bundle"] == tagged_run.active.to_manifest()
    assert event.correlation_ids["park_key"] == "exec:plan:1"
    assert event.correlation_ids["image_digests"] == {TAG: f"{TAG}@{_sha('2')}"}


async def test_a_repushed_tag_offers_redo_and_redo_moves_the_run_onto_the_new_digest(
    tagged_run,
) -> None:
    tagged_run.registry.digest = _sha("2")

    offered = await _offered(0)
    kept = dict(tagged_run.pins[0].image_digests)
    result = await _adopt()

    assert offered
    assert kept == {TAG: f"{TAG}@{_sha('1')}"}
    assert tagged_run.pins[0].image_digests == kept
    assert result.pin_epoch == 1
    assert tagged_run.pins[1].image_digests == {TAG: f"{TAG}@{_sha('2')}"}
    assert not await _offered(1)


async def test_a_park_whose_tags_name_the_recorded_digests_offers_no_redo(tagged_run) -> None:
    assert not await _offered(0)


async def test_a_tag_that_moved_twice_before_adoption_lands_on_its_newest_digest(
    tagged_run,
) -> None:
    tagged_run.registry.digest = _sha("2")
    assert await _offered(0)
    tagged_run.registry.digest = _sha("3")

    await _adopt()

    assert tagged_run.pins[1].image_digests == {TAG: f"{TAG}@{_sha('3')}"}


async def test_a_tag_that_does_not_resolve_offers_no_redo_from_the_images(tagged_run) -> None:
    tagged_run.registry.digest = None

    assert not await _offered(0)


async def test_a_tag_that_does_not_resolve_at_adoption_refuses_the_redo(tagged_run) -> None:
    tagged_run.registry.digest = None

    result = await _adopt()

    assert TAG in result.refusal
    assert "stays parked" in result.refusal
    assert (result.pin_epoch, result.invalidated, tagged_run.events) == (0, [], [])


async def test_a_redo_onto_moved_digests_invalidates_the_stages_the_floor_names_for_them(
    monkeypatch, tagged_run
) -> None:
    from services.orchestration import release_floor

    floor = parse_release_floor(
        {
            "config_version": 1,
            "floors": [
                {
                    "minimum_build": "0.3.0.20261130160000",
                    "reason": "the builder image dropped files",
                    "advisory": "Redo the run",
                    "invalidates": [{"stage": "gates", "digests": [_sha("1")]}],
                }
            ],
        },
        "release-floor.yaml",
    )
    monkeypatch.setattr(release_floor, "load_release_floor", lambda: floor)

    unmoved = await _adopt(stage="policy")
    tagged_run.registry.digest = _sha("2")
    moved = await _adopt(stage="policy", epoch=1)

    assert unmoved.invalidated == []
    assert moved.invalidated == ["gates"]


async def test_an_approval_on_a_run_whose_pinned_bundle_is_gone_is_refused(monkeypatch) -> None:
    from services.coordination import manifest
    from services.integration import tenant_config
    from services.integration.tenant_config import BundleIdentity, BundleUnavailableError

    pinned = BundleIdentity("adp", "directory", {"checks": "c1"})

    async def recorded(execution_id, *, epoch=0):
        return ("adp", pinned.to_manifest())

    def gone(identity):
        raise BundleUnavailableError("gone")

    monkeypatch.setattr(manifest, "recorded_config_bundle", recorded)
    monkeypatch.setattr(
        tenant_config, "active_tenant_config", lambda: SimpleNamespace(path_for=gone)
    )

    result = await _admit(monkeypatch, [], "plan")

    assert f"config bundle {pinned.id}" in result.refusal
    assert "Redo" in result.refusal
