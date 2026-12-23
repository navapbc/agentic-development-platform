"""Activities a gate park runs to offer Redo and to carry a Redo onto the active config bundle."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from temporalio import activity

log = logging.getLogger(__name__)


@dataclass
class RedoOfferRequest:
    execution_id: str
    park_build_id: str = ""
    pin_epoch: int = 0


@dataclass
class RedoOffer:
    offered: bool = False


@dataclass
class AdoptRedoRequest:
    execution_id: str
    park_build_id: str = ""
    park_stage: str = ""
    pin_epoch: int = 0
    task_id: str = ""
    workflow_id: str = ""
    park_key: str = ""


@dataclass
class AdoptRedoResult:
    config_bundle: dict[str, Any] = field(default_factory=dict)
    """The tenant's active bundle as the manifest records one, or empty when none is active."""
    tenant: str = ""
    invalidated: list[str] = field(default_factory=list)
    pin_epoch: int = 0
    """The run's pin epoch after the Redo, one past the request's when a bundle was adopted."""
    refusal: str = ""
    """Why the Redo adopted nothing, in which case the run stays parked on its pin."""


@dataclass
class AdmitApprovalRequest:
    execution_id: str
    park_build_id: str = ""
    park_stage: str = ""
    pin_epoch: int = 0


@dataclass
class AdmitApprovalResult:
    refusal: str = ""


def _active_bundle():
    from services.integration.tenant_config import active_tenant_config

    config = active_tenant_config()
    return None if config is None else config.active


async def _unavailable_pin(execution_id: str, epoch: int) -> str:
    """Name the run's pinned bundle when this worker can no longer fetch it, or return empty."""
    import asyncio

    from services.coordination.manifest import recorded_config_bundle
    from services.integration.tenant_config import (
        BundleIdentity,
        BundleUnavailableError,
        active_tenant_config,
    )

    config = active_tenant_config()
    if config is None:
        return ""
    recorded = await recorded_config_bundle(execution_id, epoch=epoch)
    if recorded is None:
        return ""
    identity = BundleIdentity.from_manifest(*recorded)
    try:
        await asyncio.to_thread(config.path_for, identity)
    except BundleUnavailableError:
        return (
            f"The config bundle {identity.id} this run is pinned to is no longer available, so "
            "the run cannot continue on it. Redo moves the run onto the tenant's active bundle."
        )
    return ""


async def moved_digests(recorded: Mapping[str, str]) -> dict[str, str]:
    """Map each recorded tag that names another digest now to the digest reference it names.

    Raises `ImageResolutionError` when a tag does not resolve.
    """
    from services.integration.image_resolution import resolve_digests

    resolved = await resolve_digests(recorded)
    return {tag: now for tag, now in resolved.items() if now != recorded[tag]}


async def _images_moved(recorded: Mapping[str, str]) -> bool:
    from services.integration.image_resolution import ImageResolutionError

    if not recorded:
        return False
    try:
        return bool(await moved_digests(recorded))
    except ImageResolutionError:
        log.warning("could not read whether the tags of a parked run moved", exc_info=True)
        return False


@activity.defn
async def redo_offer(req: RedoOfferRequest) -> RedoOffer:
    """Whether the park's build, the run's pinned bundle, or its tagged images' digests moved.

    The run's pin is the bundle identity and image digests recorded for its pin epoch. Bundles
    have no order, so any difference offers Redo, and so does any tag that names another digest
    than the one the pin recorded.
    """
    from scripts.config import get_settings

    from services.coordination.manifest import recorded_pin
    from services.integration.tenant_config import BundleIdentity

    build = get_settings().agent_build_id
    recorded = await recorded_pin(req.execution_id, epoch=req.pin_epoch)
    pinned = BundleIdentity.from_pin(recorded)
    active = _active_bundle()
    newer_build = bool(build and req.park_build_id and build != req.park_build_id)
    other_bundle = pinned is not None and active is not None and pinned.id != active.id
    return RedoOffer(
        offered=newer_build
        or other_bundle
        or await _images_moved(recorded.image_digests if recorded is not None else {})
    )


async def _invalidated(req: AdoptRedoRequest, moved_images: list[str]) -> list[str]:
    """The stages before the park whose output the release floor voids for the run's images.

    The images are the scanner images the run's evidence recorded and the digests of its tagged
    images that the Redo moves away from.
    """
    from services.orchestration.redo import invalidated_before, recorded_scanner_images
    from services.orchestration.release_floor import load_release_floor

    images = [*await recorded_scanner_images(req.execution_id), *moved_images]
    stages = load_release_floor().invalidated_stages(req.park_build_id, images)
    return sorted(invalidated_before(req.park_stage, frozenset(stages)))


@activity.defn
async def adopt_redo(req: AdoptRedoRequest) -> AdoptRedoResult:
    """Pin the tenant's active bundle for the rerun, and return the stages the release voids.

    The adoption is recorded here, on the active bundle, because every activity the run starts
    before the record exists reads the run's previous pin, which may no longer be fetchable. The
    record carries the digests the active bundle's tagged images resolve to now, which the rerun
    pulls. When a tag does not resolve, nothing is adopted and the result carries the reason.
    """
    from services.coordination.manifest import (
        BUNDLE_ADOPTED_EVENT,
        bundle_adopted_event_id,
        recorded_pin,
    )
    from services.integration.image_resolution import ImageResolutionError, run_image_digests
    from services.orchestration.temporal_activities.persistence import (
        PARK_KEY,
        AuditEvent,
        record_audit_event,
    )

    active = _active_bundle()
    if active is None:
        return AdoptRedoResult(invalidated=await _invalidated(req, []), pin_epoch=req.pin_epoch)
    try:
        image_digests = await run_image_digests()
    except ImageResolutionError as exc:
        return AdoptRedoResult(
            pin_epoch=req.pin_epoch,
            refusal=(
                "Redo did not move this run onto the current images, so it stays parked on the "
                "images it recorded. Redo can be chosen again once the registry answers.\n"
                f"Resolution error: {exc}"
            ),
        )
    pin = await recorded_pin(req.execution_id, epoch=req.pin_epoch)
    previous = pin.image_digests if pin is not None else {}
    moved_from = [old for tag, old in previous.items() if image_digests.get(tag, old) != old]
    invalidated = await _invalidated(req, moved_from)
    epoch = req.pin_epoch + 1
    bundle = active.to_manifest()
    await record_audit_event(
        AuditEvent(
            event_id=bundle_adopted_event_id(req.execution_id, epoch),
            task_id=req.task_id,
            execution_id=req.execution_id,
            event_type=BUNDLE_ADOPTED_EVENT,
            stage=req.park_stage,
            workflow_id=req.workflow_id or None,
            reason=str(bundle.get("id") or ""),
            correlation_ids={
                "tenant": active.tenant,
                "config_bundle": bundle,
                "image_digests": image_digests,
                PARK_KEY: req.park_key,
            },
        )
    )
    return AdoptRedoResult(
        config_bundle=bundle, tenant=active.tenant, invalidated=invalidated, pin_epoch=epoch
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

    unavailable = await _unavailable_pin(req.execution_id, req.pin_epoch)
    if unavailable:
        return AdmitApprovalResult(refusal=unavailable)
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
