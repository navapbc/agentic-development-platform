"""A platform verifier stand-in for workflow tests that run without the platform namespace."""

from __future__ import annotations

import asyncio
import uuid

from services.orchestration.task_queues import REVIEW_VERIFICATION_UPDATE
from services.review.verifier import ReviewVerification, ReviewVerificationRequest, token_digest
from temporalio import activity
from temporalio.client import Client, WorkflowUpdateFailedError

_DELIVERIES: set[asyncio.Task[None]] = set()


async def _deliver(
    client: Client, workflow_id: str, run_id: str, verification: ReviewVerification
) -> None:
    handle = client.get_workflow_handle(workflow_id, run_id=run_id)
    for _ in range(50):
        try:
            await handle.execute_update(REVIEW_VERIFICATION_UPDATE, verification)
            return
        except WorkflowUpdateFailedError:
            # The run records the token's digest once this local activity returns.
            await asyncio.sleep(0.05)


def verify_every_review(verified: bool = True):
    """Return a request_review_verification stand-in that verifies every verdict as given."""

    @activity.defn(name="request_review_verification")
    async def request_review_verification(req: ReviewVerificationRequest) -> str:
        info = activity.info()
        token = uuid.uuid4().hex
        verification = ReviewVerification(
            token=token, verified=verified, reason="" if verified else "unknown key"
        )
        task = asyncio.create_task(
            _deliver(
                activity.client(), info.workflow_id or "", info.workflow_run_id or "", verification
            )
        )
        _DELIVERIES.add(task)
        task.add_done_callback(_DELIVERIES.discard)
        return token_digest(token)

    return request_review_verification
