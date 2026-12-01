"""Decide what a Redo on a gate park does, and whether an Approve may stand, for one parked run.

A Redo reruns the parked stage on the current build with the tenant's active config bundle, from
the earliest stage a release invalidates at or before the park. A run that cannot move onto the
current build, or whose plan or implementation a release invalidates after the plan gate, is
restarted from its plan instead. An Approve is refused while the run's build is below the release
floor or a release invalidates output the park rests on.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Any

from services.orchestration.release_floor import (
    GATES,
    IMPLEMENTATION,
    PLAN,
    REVIEW,
    ReleaseFloor,
    load_release_floor,
    recorded_image,
)
from services.orchestration.suspension import SUSPENSION_STATE_QUERY, is_newer_build

POLICY = "policy"
COMMIT = "commit"
REDO_OFFERED_QUERY = "redo_offered"
REDO_DECISION_UPDATE = "apply_redo_decision"
REDO_DECISION = "redo"
_RPC_TIMEOUT = timedelta(seconds=10)
_RESTART_STAGES = frozenset({PLAN, IMPLEMENTATION})
_OUTPUT_BEFORE_PARK = {
    PLAN: frozenset({PLAN}),
    COMMIT: frozenset({PLAN, IMPLEMENTATION, GATES}),
    REVIEW: frozenset({PLAN, IMPLEMENTATION, REVIEW, GATES}),
    POLICY: frozenset({PLAN, IMPLEMENTATION, REVIEW, GATES}),
}


def invalidated_before(park_stage: str, invalidated: frozenset[str]) -> frozenset[str]:
    """The invalidated stages whose output a park at `park_stage` rests on."""
    return invalidated & _OUTPUT_BEFORE_PARK.get(park_stage, frozenset())


def restarts(park_stage: str, invalidated: frozenset[str]) -> bool:
    stale = invalidated_before(park_stage, invalidated)
    return park_stage != PLAN and bool(stale & _RESTART_STAGES)


def replans(park_stage: str, invalidated: frozenset[str]) -> bool:
    return park_stage == PLAN and PLAN in invalidated


def reruns_review(park_stage: str, invalidated: frozenset[str]) -> bool:
    return park_stage == POLICY and bool(invalidated & {REVIEW, GATES})


async def recorded_scanner_images(execution_id: str, engine: Any = None) -> list[str]:
    """The image each scanner of a run last ran in, from the newest evidence row per scanner."""
    from database.engine import shared_platform_engine
    from database.models.schema import evidence_artifacts
    from sqlalchemy import select

    resolved = engine or shared_platform_engine()
    async with resolved.connect() as conn:
        rows = (
            await conn.execute(
                select(evidence_artifacts.c.source_component, evidence_artifacts.c.metadata)
                .where(evidence_artifacts.c.execution_id == execution_id)
                .where(evidence_artifacts.c.source_component.like("gate:%"))
                .order_by(evidence_artifacts.c.created_at.desc())
            )
        ).all()
    newest: dict[str, str] = {}
    for row in rows:
        metadata = row.metadata or {}
        if metadata.get("kind") == "scanner" and row.source_component not in newest:
            newest[row.source_component] = recorded_image(metadata)
    return list(newest.values())


class RedoRoute(StrEnum):
    RERUN = "rerun"
    RESTART = "restart"
    CURRENT = "current"


@dataclass(frozen=True)
class ReleaseCheck:
    """A parked run measured against this process's build and release floor."""

    build: str
    pinned_build: str
    """The build the run routes to now, or empty when Temporal could not describe the run."""
    output_build: str
    """The build the park was made on, whose output the release floor judges."""
    park_stage: str
    floor: ReleaseFloor = field(default_factory=ReleaseFloor)
    invalidated: frozenset[str] = frozenset()
    redo_offered: bool = False
    park_key: str = ""
    park_known: bool = True
    """Whether the run answered which park it waits on, without which its stage is unknown."""

    @property
    def stuck(self) -> bool:
        """Whether the run stays pinned to an older build than this process's.

        A run Temporal could not describe is not known to be stuck, so nothing that ends a run
        acts on it.
        """
        return bool(self.pinned_build) and is_newer_build(self.build, self.pinned_build)

    @property
    def pin_below_floor(self) -> bool:
        if not self.floor.entries:
            return False
        return not self.pinned_build or self.floor.below(self.pinned_build)

    def approve_refusal(self) -> str:
        """Why an Approve may not stand, or an empty string when it may."""
        if self.pin_below_floor:
            entry = self.floor.entry_below(self.pinned_build) if self.pinned_build else None
            why = entry.reason if entry else "Temporal could not report the run's build"
            advice = f" {entry.advisory}" if entry else ""
            return (
                f"This run is on a build below the release floor ({why}), so it cannot be "
                f"approved. Press Redo to rerun it on the current version, or Reject.{advice}"
            )
        if not self.park_known and any(entry.invalidates for entry in self.floor.entries):
            return (
                "The run did not report the park it waits on, so the release floor's "
                "invalidations cannot be checked and it cannot be approved now. Press Redo to "
                "rerun it on the current version, or try again shortly."
            )
        stale = invalidated_before(self.park_stage, self.invalidated)
        if stale:
            return (
                f"A release invalidates the {', '.join(sorted(stale))} output this decision "
                "rests on, so it cannot be approved. Press Redo to rerun it on the current "
                "version, or Reject."
            )
        return ""

    def redo_route(self) -> RedoRoute:
        if self.stuck or restarts(self.park_stage, self.invalidated):
            return RedoRoute.RESTART
        if (
            self.redo_offered
            or not self.pinned_build
            or not self.output_build
            or self.output_build != self.build
            or invalidated_before(self.park_stage, self.invalidated)
        ):
            return RedoRoute.RERUN
        return RedoRoute.CURRENT


ImagesReader = Callable[[str], Awaitable[list[str]]]


async def release_check(
    client: Any,
    settings: Any,
    workflow_id: str,
    execution_id: str,
    *,
    floor: ReleaseFloor | None = None,
    images: ImagesReader = recorded_scanner_images,
) -> ReleaseCheck:
    """Measure a parked run after any repin, reading its build, park, and scanner images."""
    from services.orchestration.worker_versioning import pinned_build

    handle = client.get_workflow_handle(workflow_id)
    resolved_floor = floor if floor is not None else load_release_floor()

    async def pin() -> str:
        try:
            return pinned_build(await handle.describe())
        except Exception:  # noqa: BLE001  an undescribed run is treated as below the floor
            return ""

    pinned, state, offered, used = await asyncio.gather(
        pin(),
        _query(handle, SUSPENSION_STATE_QUERY, None),
        _query(handle, REDO_OFFERED_QUERY, False),
        images(execution_id),
    )
    park_known = isinstance(state, dict) and bool(state.get("park_key"))
    state = state if isinstance(state, dict) else {}
    output_build = str(state.get("parked_build_id") or "") or pinned
    invalidated = frozenset(resolved_floor.invalidated_stages(output_build, used))
    return ReleaseCheck(
        build=settings.agent_build_id,
        pinned_build=pinned,
        output_build=output_build,
        park_stage=str(state.get("stage") or ""),
        floor=resolved_floor,
        invalidated=invalidated,
        redo_offered=bool(offered),
        park_key=str(state.get("park_key") or ""),
        park_known=park_known,
    )


async def _query(handle: Any, name: str, default: Any) -> Any:
    try:
        answer = await handle.query(name, rpc_timeout=_RPC_TIMEOUT)
    except Exception:  # noqa: BLE001  an unanswered query reads as the default
        return default
    return default if answer is None else answer
