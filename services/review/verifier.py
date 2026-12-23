"""Platform verification of the review verdicts a tenant's review worker signs.

A tenant's run hands each signed verdict to the platform before it acts on it. The run's
request_review_verification local activity runs in the shared workflow worker, a platform
process, and starts ReviewVerificationWorkflow in the platform namespace with a one-time token
that only the platform namespace records. The run keeps only the token's digest. The platform
workflow reads the verdict's evidence record, verifies its signature against the active keys of
the run's tenant in the trust root, and delivers the result to the run through the
apply_review_verification update, which the Temporal authorizer admits only from a platform
identity. The run accepts a result only when its token matches a digest it waits on, so it refuses
an update it did not request and keeps waiting.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from services.orchestration.suspension import ResumeOn, SuspendReason, Suspension
from services.orchestration.task_queues import REVIEW_VERIFICATION_UPDATE

REVIEW_VERIFICATION_PATCH = "review-verification"
_VERIFICATION_WORKFLOW_PREFIX = "review-verification"
_ACTIVITY_TIMEOUT = timedelta(seconds=30)
_ACTIVITY_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1))
# The run's validator refuses a result that arrives before it records the token's digest, so a
# refused delivery is retried for a while before the verification gives up.
_DELIVERY_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1), maximum_attempts=10)
_VERIFICATION_WAIT = timedelta(hours=1)


@dataclass
class ReviewVerificationRequest:
    execution_id: str
    content_hash: str


@dataclass
class ReviewVerification:
    token: str = field(default="", kw_only=True)
    verified: bool
    reason: str = ""


@dataclass
class ReviewVerificationInput:
    tenant: str
    workflow_id: str
    run_id: str
    execution_id: str
    content_hash: str
    token: str


@dataclass
class VerdictCheck:
    tenant: str
    execution_id: str
    content_hash: str


@dataclass
class VerdictResult:
    verified: bool
    reason: str = ""


@dataclass
class VerificationDelivery:
    tenant: str
    workflow_id: str
    run_id: str
    verification: ReviewVerification


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _platform_only(action: str) -> None:
    from services.orchestration.task_queues import PLATFORM_NAMESPACE

    namespace = activity.info().workflow_namespace
    if namespace != PLATFORM_NAMESPACE:
        raise ApplicationError(
            f"{action} runs only in the platform namespace, and this workflow runs in {namespace}",
            type="NotPlatform",
            non_retryable=True,
        )


@activity.defn
async def request_review_verification(req: ReviewVerificationRequest) -> str:
    """Start the platform verification of a run's verdict and return the digest of its token.

    The tenant is the one whose namespace runs the requesting workflow.
    """
    import secrets

    from scripts.config import get_settings

    from services import temporal_client
    from services.orchestration.task_queues import PLATFORM_NAMESPACE, TENANT_NAMESPACE_PREFIX

    info = activity.info()
    namespace = info.workflow_namespace or ""
    if not namespace.startswith(TENANT_NAMESPACE_PREFIX):
        raise ApplicationError(
            f"the workflow runs in namespace {namespace}, which is no tenant's",
            type="NotATenantRun",
            non_retryable=True,
        )
    tenant = namespace.removeprefix(TENANT_NAMESPACE_PREFIX)
    token = secrets.token_hex(32)
    platform = temporal_client.for_namespace(activity.client(), PLATFORM_NAMESPACE)
    await platform.start_workflow(
        ReviewVerificationWorkflow.run,
        ReviewVerificationInput(
            tenant=tenant,
            workflow_id=info.workflow_id or "",
            run_id=info.workflow_run_id or "",
            execution_id=req.execution_id,
            content_hash=req.content_hash,
            token=token,
        ),
        id=f"{_VERIFICATION_WORKFLOW_PREFIX}-{tenant}-{uuid.uuid4().hex}",
        task_queue=get_settings().temporal_task_queue,
    )
    return token_digest(token)


async def _recorded_verdict(tenant: str, execution_id: str, content_hash: str) -> dict | None:
    from database.engine import shared_platform_engine
    from database.models.schema import evidence_artifacts
    from sqlalchemy import select

    stmt = select(evidence_artifacts.c.metadata).where(
        evidence_artifacts.c.tenant == tenant,
        evidence_artifacts.c.execution_id == execution_id,
        evidence_artifacts.c.content_hash == content_hash,
    )
    async with shared_platform_engine().connect() as conn:
        return (await conn.execute(stmt)).scalar_one_or_none()


@activity.defn
async def verify_review_verdict(check: VerdictCheck) -> VerdictResult:
    """Verify the recorded verdict against the active keys of its tenant in the trust root."""
    from scripts.config import get_settings

    from services.review.attestation import verify_envelope
    from services.review.trust_root import TrustRootError, load_trust_root

    _platform_only("review verdict verification")
    metadata: Any = await _recorded_verdict(check.tenant, check.execution_id, check.content_hash)
    envelope = (metadata or {}).get("envelope") if isinstance(metadata, dict) else None
    if not envelope:
        return VerdictResult(
            verified=False,
            reason=f"no signed evidence of {check.content_hash} is recorded for the run",
        )
    from services.integration.credentials import env_config_dir

    path = get_settings().review_trust_root_path or str(env_config_dir() / "review-trust-root.yaml")
    try:
        trust_root = load_trust_root(path)
    except TrustRootError as exc:
        return VerdictResult(verified=False, reason=f"the review trust root is not usable: {exc}")
    if not verify_envelope(envelope, check.content_hash, trust_root.allowed_signers(check.tenant)):
        return VerdictResult(
            verified=False,
            reason=(
                f"the verdict {check.content_hash} is not signed by an active review key of "
                f"tenant {check.tenant}"
            ),
        )
    return VerdictResult(verified=True)


@activity.defn
async def deliver_review_verification(delivery: VerificationDelivery) -> None:
    """Deliver the verification result to the run in the tenant's namespace."""
    from temporalio.client import WorkflowUpdateFailedError
    from temporalio.service import RPCError, RPCStatusCode

    from services import temporal_client
    from services.orchestration.task_queues import tenant_namespace

    _platform_only("review verification delivery")
    client = temporal_client.for_namespace(activity.client(), tenant_namespace(delivery.tenant))
    handle = client.get_workflow_handle(delivery.workflow_id, run_id=delivery.run_id or None)
    try:
        await handle.execute_update(
            REVIEW_VERIFICATION_UPDATE,
            delivery.verification,
            id=f"{_VERIFICATION_WORKFLOW_PREFIX}-{token_digest(delivery.verification.token)}",
        )
    except WorkflowUpdateFailedError as exc:
        raise ApplicationError(
            f"the run refused the review verification: {exc.cause}",
            type="ReviewVerificationRefused",
        ) from exc
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise ApplicationError(
                "the run that requested the review verification has ended", non_retryable=True
            ) from exc
        raise


@workflow.defn
class ReviewVerificationWorkflow:
    """Verify one verdict of a tenant's run and deliver the result to the run."""

    @workflow.run
    async def run(self, params: ReviewVerificationInput) -> bool:
        result = await workflow.execute_local_activity(
            verify_review_verdict,
            VerdictCheck(
                tenant=params.tenant,
                execution_id=params.execution_id,
                content_hash=params.content_hash,
            ),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY,
        )
        await workflow.execute_local_activity(
            deliver_review_verification,
            VerificationDelivery(
                tenant=params.tenant,
                workflow_id=params.workflow_id,
                run_id=params.run_id,
                verification=ReviewVerification(
                    token=params.token, verified=result.verified, reason=result.reason
                ),
            ),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_DELIVERY_RETRY,
        )
        return result.verified


class ReviewVerificationReceiver:
    """Workflow mixin that waits for the platform's verification of each verdict it acts on.

    The mixin precedes the workflow's other bases, so its ``__init__`` runs theirs.
    """

    def __init__(self) -> None:
        super().__init__()
        self._awaited_review_digests: set[str] = set()
        self._review_verifications: dict[str, ReviewVerification] = {}

    @workflow.update(name=REVIEW_VERIFICATION_UPDATE)
    def apply_review_verification(self, verification: ReviewVerification) -> None:
        digest = token_digest(verification.token)
        self._awaited_review_digests.discard(digest)
        self._review_verifications[digest] = verification

    @apply_review_verification.validator
    def _validate_review_verification(self, verification: ReviewVerification) -> None:
        if token_digest(verification.token) not in self._awaited_review_digests:
            raise ValueError("this run awaits no review verification with this token")

    async def verify_review(self, *, execution_id: str, content_hash: str) -> ReviewVerification:
        """Have the platform verify a verdict and wait for its result.

        A verification that does not arrive within the wait counts as a failed one, so the run
        parks where an operator sees it.
        """
        digest = await workflow.execute_local_activity(
            request_review_verification,
            ReviewVerificationRequest(execution_id=execution_id, content_hash=content_hash),
            start_to_close_timeout=_ACTIVITY_TIMEOUT,
            retry_policy=_ACTIVITY_RETRY,
        )
        self._awaited_review_digests.add(digest)
        try:
            await workflow.wait_condition(
                lambda: digest in self._review_verifications, timeout=_VERIFICATION_WAIT
            )
        except TimeoutError:
            self._awaited_review_digests.discard(digest)
            return ReviewVerification(
                verified=False,
                reason=f"the platform delivered no verification of {content_hash} in time",
            )
        return self._review_verifications.pop(digest)


def invalid_signature_park(stage: str, verifications: list[ReviewVerification]) -> Suspension:
    """Return the park of a run whose verdict the platform could not verify.

    The park resumes on a human decision, after which the run reviews the change again.
    """
    return Suspension(
        reason=SuspendReason.REVIEW_SIGNATURE_INVALID,
        resume_on=ResumeOn.HUMAN_APPROVAL,
        stage=stage,
        detail="\n".join(v.reason for v in verifications if not v.verified),
    )
