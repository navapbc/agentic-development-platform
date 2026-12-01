"""Keep the Slack buttons of a park fresh until a decision settles its posts."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from services.orchestration.temporal_activities.notify import (
        AlertHumanInterventionRequest,
        AlertHumanInterventionResult,
        ParkPost,
        RefreshParkButtonsRequest,
        RefreshParkButtonsResult,
        SettleParkPostsRequest,
        refresh_park_buttons,
        settle_park_posts,
    )

from services.orchestration.suspension import REFRESH_PARK_BUTTONS_UPDATE, Suspension
from services.orchestration.temporal_workflows.suspendable import (
    STALE_DECISION,
    SuspendableWorkflow,
)

_PARK_BUTTON_REFRESH_PATCH = "park-button-refresh"
_PARK_REMINDER_LEAD = timedelta(hours=4)
_PARK_REFRESH_DEBOUNCE = timedelta(minutes=1)


class ParkButtonsWorkflow(SuspendableWorkflow):
    """A workflow whose decision parks post buttons, which this refreshes before they expire."""

    def __init__(self) -> None:
        super().__init__()
        self._park_alert: AlertHumanInterventionRequest | None = None
        self._park_posts: list[ParkPost] = []
        self._park_ttl_hours: int = 0
        self._park_remind_at: datetime | None = None
        self._park_refresher_key: str = ""
        self._park_refresh_requested: bool = False
        self._park_buttons_at: datetime | None = None

    @workflow.update(name=REFRESH_PARK_BUTTONS_UPDATE)
    def refresh_park_buttons(self, park_key: str) -> bool:
        """Ask the park's refresher to post fresh buttons, and return whether this call asked.

        A call within _PARK_REFRESH_DEBOUNCE of the last fresh buttons asks nothing.
        """
        now = workflow.now()
        recent = self._park_buttons_at and now - self._park_buttons_at < _PARK_REFRESH_DEBOUNCE
        if self._park_refresh_requested or recent:
            return False
        self._park_refresh_requested = True
        self._park_buttons_at = now
        return True

    @refresh_park_buttons.validator
    def _validate_refresh_park_buttons(self, park_key: str) -> None:
        suspension = self._suspension
        if not park_key or park_key != self._park_refresher_key:
            raise ValueError(STALE_DECISION)
        if suspension is None or suspension.park_key != park_key:
            raise ValueError(STALE_DECISION)

    def _track_park_posts(
        self, request: AlertHumanInterventionRequest, alert: AlertHumanInterventionResult
    ) -> None:
        self._park_alert = request
        self._park_posts = [alert.park_post] if alert.park_post else []
        self._park_ttl_hours = alert.ttl_hours
        self._park_remind_at = self._reminder_time(alert.issued_at)
        self._park_refresh_requested = False
        self._park_buttons_at = None

    def _park_reminder_lead(self) -> timedelta:
        return min(_PARK_REMINDER_LEAD, timedelta(hours=self._park_ttl_hours) / 4)

    def _reminder_time(self, issued_at: int) -> datetime:
        expires_at = datetime.fromtimestamp(issued_at, UTC) + timedelta(hours=self._park_ttl_hours)
        return expires_at - self._park_reminder_lead()

    async def _await_park_decision(
        self, suspension: Suspension, *, until: Callable[[], bool] | None
    ) -> bool:
        """Return whether the run tracks the park's posts, which the decision then settles."""
        tracked = bool(
            until is not None
            and suspension.park_key
            and self._park_posts
            and self._park_ttl_hours > 0
            and workflow.patched(_PARK_BUTTON_REFRESH_PATCH)
        )
        if not tracked or until is None:
            await self.await_resume(suspension, until=until)
            return False
        self._park_refresher_key = suspension.park_key
        refresher = asyncio.create_task(self._refresh_park_buttons_until(until))
        try:
            await self.await_resume(suspension, until=until)
        except BaseException:
            refresher.cancel()
            raise
        finally:
            self._park_refresher_key = ""
        await refresher
        return True

    async def _refresh_park_buttons_until(self, decided: Callable[[], bool]) -> None:
        while not decided():
            remind_at = self._park_remind_at or workflow.now()
            wait = remind_at - workflow.now()
            if wait > timedelta(0) and not self._park_refresh_requested:
                with contextlib.suppress(TimeoutError):
                    await workflow.wait_condition(
                        lambda: decided() or self._park_refresh_requested, timeout=wait
                    )
            if decided():
                return
            reminder = not self._park_refresh_requested
            self._park_refresh_requested = False
            await self._post_fresh_park_buttons(reminder=reminder)

    async def _before_park_refresh(self) -> None:
        """Adjust the park's alert before its buttons are posted again."""

    async def _post_fresh_park_buttons(self, *, reminder: bool) -> None:
        if self._park_alert is None:
            return
        await self._before_park_refresh()
        self._park_buttons_at = workflow.now()
        result: RefreshParkButtonsResult | None = None
        try:
            result = await workflow.execute_activity(
                refresh_park_buttons,
                RefreshParkButtonsRequest(
                    alert=self._park_alert, posts=list(self._park_posts), reminder=reminder
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError:
            workflow.logger.warning("the park's fresh buttons were not posted")
        if result is None or not result.issued_at:
            self._park_remind_at = workflow.now() + self._park_reminder_lead()
            return
        self._park_posts = list(result.posts)
        self._park_ttl_hours = result.ttl_hours or self._park_ttl_hours
        self._park_remind_at = self._reminder_time(result.issued_at)

    async def _settle_park_posts(self, decision: str, actor: str) -> None:
        posts, self._park_posts, self._park_alert = self._park_posts, [], None
        try:
            await workflow.execute_activity(
                settle_park_posts,
                SettleParkPostsRequest(posts=posts, decision=decision, actor=actor),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError:
            workflow.logger.warning("the park's posts were not edited to the decision")
