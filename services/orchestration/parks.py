"""Find and resume parked runs, whatever the reason they parked on.

A parked run waits on an update naming its park key. A resume reads the key from the run's
``suspension_state`` query and sends it back, so the update is refused when the run has already
left that park, and a resume sent twice, or sent after the run parked again, resumes nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any

from services.orchestration.suspension import SUSPENSION_STATE_QUERY, SuspendReason

log = logging.getLogger("parks")

_RPC_TIMEOUT = timedelta(seconds=10)
PARK_RESUME_CONCURRENCY = 4


class ParkedRunFinder:
    def __init__(self, engine: Any = None) -> None:
        self._engine = engine

    def _get_engine(self) -> Any:
        if self._engine is None:
            from database.engine import shared_platform_engine

            self._engine = shared_platform_engine()
        return self._engine

    async def _workflow_ids(self, stmt: Any) -> list[str]:
        async with self._get_engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [row.workflow_id for row in rows]


async def resume_park(
    client: Any,
    workflow_id: str,
    *,
    reason: SuspendReason,
    update: str,
    actor: str,
    actor_type: str,
    detail: str | None = None,
) -> bool:
    """Resume the run's park on ``reason``, returning whether this call resumed it.

    A ``detail`` other than None also requires the park's detail to equal it. The run first moves
    to the current build when that build replays its history, as `repin_if_replayable` describes.
    """
    from scripts.config import get_settings
    from temporalio.client import WorkflowUpdateFailedError
    from temporalio.service import RPCError, RPCStatusCode

    from services.orchestration.worker_versioning import repin_if_replayable

    try:
        await repin_if_replayable(client, get_settings(), workflow_id)
    except Exception:
        log.exception("could not move %s to the current build", workflow_id)
    handle = client.get_workflow_handle(workflow_id)
    try:
        state = await handle.query(SUSPENSION_STATE_QUERY, rpc_timeout=_RPC_TIMEOUT)
        if not isinstance(state, dict):
            return False
        if state.get("reason") != reason.value:
            return False
        park_key = str(state.get("park_key") or "")
        if not park_key or (detail is not None and state.get("detail") != detail):
            return False
        outcome = await handle.execute_update(
            update, args=[park_key, actor, actor_type], rpc_timeout=_RPC_TIMEOUT
        )
    except WorkflowUpdateFailedError:
        return False
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return isinstance(outcome, dict) and bool(outcome.get("applied"))


async def resume_each(
    workflow_ids: Sequence[str], resume: Callable[[str], Awaitable[bool]]
) -> list[str]:
    """Resume each run, at most PARK_RESUME_CONCURRENCY at once, and return the IDs resumed.

    Every resume finishes before the first failure is raised.
    """
    bound = asyncio.Semaphore(PARK_RESUME_CONCURRENCY)

    async def _one(workflow_id: str) -> bool:
        async with bound:
            return await resume(workflow_id)

    results = await asyncio.gather(*(_one(w) for w in workflow_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return [w for w, resumed in zip(workflow_ids, results, strict=True) if resumed]
