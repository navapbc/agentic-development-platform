"""Activities a gate park runs to offer Redo and to carry a Redo onto the active config bundle."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from temporalio import activity


@dataclass
class RedoOfferRequest:
    execution_id: str
    park_build_id: str = ""


@dataclass
class RedoOffer:
    offered: bool = False


@dataclass
class AdoptRedoRequest:
    execution_id: str
    park_build_id: str = ""
    park_stage: str = ""


@dataclass
class AdoptRedoResult:
    config_bundle: dict[str, Any] = field(default_factory=dict)
    """The tenant's active bundle as the manifest records one, or empty when none is active."""
    tenant: str = ""
    invalidated: list[str] = field(default_factory=list)


@dataclass
class AdmitApprovalRequest:
    execution_id: str
    park_build_id: str = ""
    park_stage: str = ""


@dataclass
class AdmitApprovalResult:
    refusal: str = ""


def _active_bundle():
    from services.integration.tenant_config import active_tenant_config

    config = active_tenant_config()
    return None if config is None else config.active


@activity.defn
async def redo_offer(req: RedoOfferRequest) -> RedoOffer:
    """Whether the park's build or the run's pinned bundle differs from the current ones.

    The activity runs pinned to the run's bundle, so the bundle it reads is the run's pin.
    Bundles have no order, so any difference offers Redo.
    """
    from scripts.config import get_settings

    from services.integration.tenant_config import current_identity

    build = get_settings().agent_build_id
    pinned, active = current_identity(), _active_bundle()
    newer_build = bool(build and req.park_build_id and build != req.park_build_id)
    other_bundle = pinned is not None and active is not None and pinned.id != active.id
    return RedoOffer(offered=newer_build or other_bundle)


@activity.defn
async def adopt_redo(req: AdoptRedoRequest) -> AdoptRedoResult:
    """Return the tenant's active bundle for the run to pin, and the stages the release voids."""
    from services.orchestration.redo import invalidated_before, recorded_scanner_images
    from services.orchestration.release_floor import load_release_floor

    active = _active_bundle()
    images = await recorded_scanner_images(req.execution_id)
    stages = load_release_floor().invalidated_stages(req.park_build_id, images)
    return AdoptRedoResult(
        config_bundle=active.to_manifest() if active is not None else {},
        tenant=active.tenant if active is not None else "",
        invalidated=sorted(invalidated_before(req.park_stage, frozenset(stages))),
    )


@activity.defn
async def admit_approval(req: AdmitApprovalRequest) -> AdmitApprovalResult:
    """Refuse an Approve whose park rests on output this build's release floor invalidates.

    The check runs on the build that runs the workflow, so it also covers an Approve sent to the
    workflow without the Slack or CLI check, on any build that carries the invalidating entry.
    """
    from scripts.config import get_settings

    from services.orchestration.redo import ReleaseCheck, recorded_scanner_images
    from services.orchestration.release_floor import load_release_floor

    build = get_settings().agent_build_id
    floor = load_release_floor()
    images = await recorded_scanner_images(req.execution_id)
    checked = ReleaseCheck(
        build=build,
        pinned_build=build,
        output_build=req.park_build_id,
        park_stage=req.park_stage,
        floor=floor,
        invalidated=frozenset(floor.invalidated_stages(req.park_build_id, images)),
    )
    return AdmitApprovalResult(refusal=checked.approve_refusal())
