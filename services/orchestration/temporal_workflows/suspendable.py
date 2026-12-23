"""Workflow mixin that parks a durable flow on a resume signal instead of retrying."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from temporalio.exceptions import TemporalError

from services.orchestration.suspension import (
    RESUME_SIGNAL,
    TENANT_LIFECYCLE_SIGNAL,
    ResumeOn,
    SuspendReason,
    Suspension,
    TenantRunState,
    default_resume_on,
)

PARK_DECISION_KEY_PATCH = "park-decision-key"
TENANT_LIFECYCLE_PATCH = "tenant-lifecycle"
REPAIR_STAGE = "repair"
STALE_DECISION = "this decision does not match the park the run is waiting on"
LIMIT_PARK_RETRY_REFUSED = (
    "a run parked at its limit continues only through a limit grant, so it accepts abandon "
    "and refuses retry"
)


def _decision_key(suspension: Suspension | None, *, repair: bool) -> str:
    if suspension is None or not suspension.park_key:
        return ""
    # The Abandon button of a limit park sends the repair decision.
    if suspension.reason == SuspendReason.LIMIT_REACHED:
        return suspension.park_key if repair else ""
    if suspension.reason != SuspendReason.AWAITING_HUMAN:
        return ""
    if (suspension.stage == REPAIR_STAGE) != repair:
        return ""
    return suspension.park_key


def is_code_defect(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.CancelledError):
        return False
    return not isinstance(exc, TemporalError)


class SuspendableWorkflow:
    def __init__(self) -> None:
        self._resume_requested = False
        self._resume_trigger = ""
        self._suspension: Suspension | None = None
        self._announced_park: Suspension | None = None
        self._park_keys: bool | None = None
        self._park_seq: int = 0
        self._tenant_state = TenantRunState.ACTIVE

    def _park_keys_enabled(self) -> bool:
        """Whether this run keys its parks, which runs started before the patch do not."""
        if self._park_keys is None:
            self._park_keys = workflow.patched(PARK_DECISION_KEY_PATCH)
        return self._park_keys

    def _next_park_key(self, execution_id: str, stage: str, subject: str) -> str:
        """Return the key of the next park, unique within the run through its ordinal.

        ``subject`` is the gate list of a gate park or the attempt count of a repair park.
        """
        if not self._park_keys_enabled():
            return ""
        return self._numbered_park_key(execution_id, stage, subject)

    def _numbered_park_key(self, execution_id: str, stage: str, subject: str) -> str:
        self._park_seq += 1
        return f"{execution_id}:{stage}:{subject}:{self._park_seq}"

    def _announce_park(self, suspension: Suspension) -> None:
        """Accept decision updates for the park from before the alert that publishes its key.

        A decision can arrive while the activities between the alert and the wait still run, and
        a worker applies an update before the activity results delivered with it.
        """
        self._announced_park = suspension

    def _waiting_park_key(self, *, repair: bool) -> str:
        """Return the key of the park the run waits on, which a decision signal must match.

        Signals stay on the wait alone because history records them. A signal that an earlier
        build dropped before the wait must replay as dropped.
        """
        return _decision_key(self._suspension, repair=repair)

    def _require_waiting_park(self, park_key: str, *, repair: bool, retry: bool = False) -> None:
        if not park_key or park_key not in (
            self._waiting_park_key(repair=repair),
            _decision_key(self._announced_park, repair=repair),
        ):
            raise ValueError(STALE_DECISION)
        if retry and self._limit_parked(park_key):
            raise ValueError(LIMIT_PARK_RETRY_REFUSED)

    def _limit_parked(self, park_key: str) -> bool:
        """A run parked at its limit reads any repair decision as its abandon."""
        return any(
            park is not None
            and park.reason == SuspendReason.LIMIT_REACHED
            and park.park_key == park_key
            for park in (self._suspension, self._announced_park)
        )

    @workflow.signal(name=RESUME_SIGNAL)
    def resume(self, trigger: str = "") -> None:
        self._resume_trigger = trigger
        self._resume_requested = True

    @workflow.signal(name=TENANT_LIFECYCLE_SIGNAL)
    def tenant_lifecycle(self, state: str) -> None:
        try:
            self._tenant_state = TenantRunState(state)
        except ValueError:
            workflow.logger.warning("ignoring unknown tenant state %r", state)

    def _tenant_removing(self) -> bool:
        return self._tenant_state == TenantRunState.REMOVING

    async def _hold_while_tenant_disabled(self, stage: str, parked_build_id: str) -> None:
        """Park before `stage` until the tenant is enabled again.

        The park schedules no activity, because no activity worker polls a disabled tenant's
        queue. A tenant removed during the park ends the wait through the run's removal close.
        """
        if self._tenant_state != TenantRunState.DISABLED:
            return
        if not workflow.patched(TENANT_LIFECYCLE_PATCH):
            return
        await self.await_resume(
            Suspension(
                reason=SuspendReason.TENANT_DISABLED,
                resume_on=ResumeOn.TENANT_ENABLED,
                stage=stage,
                parked_build_id=parked_build_id,
            ),
            until=lambda: self._tenant_state == TenantRunState.ACTIVE,
        )

    @workflow.query
    def suspension_state(self) -> dict[str, str]:
        suspension = self._suspension
        if suspension is None:
            return {}
        return {
            "reason": suspension.reason.value,
            "resume_on": suspension.resume_on.value,
            "stage": suspension.stage,
            "parked_build_id": suspension.parked_build_id,
            "detail": suspension.detail,
            "park_key": suspension.park_key,
        }

    @staticmethod
    def _accepts_resume(suspension: Suspension, trigger: str) -> bool:
        if suspension.resume_on == ResumeOn.NEWER_BUILD:
            return True
        if not trigger:
            return False
        try:
            return ResumeOn(trigger) == suspension.resume_on
        except ValueError:
            return False

    async def suspend_for(
        self,
        reason: SuspendReason,
        *,
        resume_on: ResumeOn | None = None,
        stage: str = "",
        parked_build_id: str = "",
        detail: str = "",
    ) -> ResumeOn | None:
        return await self.await_resume(
            Suspension(
                reason=reason,
                resume_on=resume_on or default_resume_on(reason),
                stage=stage,
                parked_build_id=parked_build_id,
                detail=detail,
            )
        )

    async def await_resume(
        self, suspension: Suspension, *, until: Callable[[], bool] | None = None
    ) -> ResumeOn | None:
        """Park until a resume signal matches, or, when ``until`` is given, until it holds.

        With ``until`` the resume signal and its trigger are ignored, so only the condition
        ends the park.
        """
        self._suspension = suspension
        self._announced_park = None
        if until is not None:
            await workflow.wait_condition(until)
            self._suspension = None
            self._resume_requested = False
            self._resume_trigger = ""
            return suspension.resume_on
        while True:
            self._resume_requested = False
            self._resume_trigger = ""
            await workflow.wait_condition(lambda: self._resume_requested)
            trigger = self._resume_trigger
            if self._accepts_resume(suspension, trigger):
                break
        self._suspension = None
        self._resume_requested = False
        self._resume_trigger = ""
        if not trigger:
            return None
        try:
            return ResumeOn(trigger)
        except ValueError:
            return None
        return None
