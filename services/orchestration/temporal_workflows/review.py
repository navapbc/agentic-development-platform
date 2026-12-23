"""Plan-review workflow that drafts a change plan and gates it with a replan cap."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

from services.orchestration.temporal_workflows.suspendable import SuspendableWorkflow

with workflow.unsafe.imports_passed_through():
    from services.orchestration.temporal_activities.bedrock import (
        MODEL_RETRY_POLICY,
        ModelRequest,
        ModelResponse,
        invoke_model,
    )
    from services.orchestration.temporal_activities.persistence import (
        AuditEvent,
        ExecutionState,
        UsageMetrics,
        persist_execution_state,
        record_audit_event,
        record_usage_metrics,
    )
    from services.orchestration.temporal_activities.planning import (
        ContextRequest,
        ContextResult,
        gather_repo_context,
    )
    from services.orchestration.temporal_activities.review import (
        ReviewOutcome,
        ReviewRequest,
        review_plan,
    )
    from services.orchestration.temporal_activities.suspension import (
        ClearSuspensionRequest,
        RecordSuspensionRequest,
        clear_suspension,
        record_suspension,
    )
    from services.review.verifier import (
        REVIEW_VERIFICATION_PATCH,
        ReviewVerificationReceiver,
        invalid_signature_park,
    )

REPLAN_CAP = 2
PLANNING_MODEL = "planning-model"
# The planning model thinks before it answers, and its thinking counts against max_tokens.
PLAN_MAX_TOKENS = 16000


@dataclass
class PlanReviewInput:
    task_id: str
    execution_id: str
    repo: str = ""
    commit: str = ""
    focus: str = ""
    plan: str = ""
    context_summary: str = ""
    task: str = ""
    description: str = ""
    review_task_queue: str = ""


@dataclass
class PlanReviewOutput:
    execution_id: str
    verdict: str
    approved: bool
    escalated: bool
    replans: int
    attestation_hash: str = ""
    plan: str = ""


def _plan_prompt(params: PlanReviewInput, context_summary: str, prior_findings: list[str]) -> str:
    parts = [f"Task {params.task_id}."]
    if params.task:
        parts.append(f"Summary:\n{params.task}")
    if params.description:
        parts.append(f"Requirements:\n{params.description}")
    if context_summary:
        parts.append(f"Repository context:\n{context_summary}")
    if prior_findings:
        joined = "\n".join(f"- {f}" for f in prior_findings)
        parts.append(f"Blocking review findings to resolve:\n{joined}")
    return "\n\n".join(parts)


@workflow.defn
class PlanReviewWorkflow(ReviewVerificationReceiver, SuspendableWorkflow):
    def __init__(self) -> None:
        super().__init__()
        self._signature_parks = 0

    async def _verified_review(
        self, params: PlanReviewInput, request: ReviewRequest, workflow_id: str
    ) -> ReviewOutcome:
        """Review the plan until the platform verifies the verdict's signature.

        A verdict the platform cannot verify parks the run, and the plan is reviewed again once
        the park is resumed.
        """
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        while True:
            outcome: ReviewOutcome = await workflow.execute_activity(
                review_plan,
                request,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=retry,
                task_queue=params.review_task_queue or workflow.info().task_queue,
            )
            if not workflow.patched(REVIEW_VERIFICATION_PATCH):
                return outcome
            verification = await self.verify_review(
                execution_id=params.execution_id, content_hash=outcome.attestation_hash
            )
            if verification.verified:
                return outcome
            suspension = invalid_signature_park("PLAN_REVIEW", [verification])
            self._signature_parks += 1
            await workflow.execute_activity(
                record_audit_event,
                AuditEvent(
                    event_id=(
                        f"{params.execution_id}:REVIEW_SIGNATURE_INVALID:PLAN_REVIEW:"
                        f"{self._signature_parks}"
                    ),
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REVIEW_SIGNATURE_INVALID",
                    stage="PLAN_REVIEW",
                    new_state="PLAN_REVIEW",
                    workflow_id=workflow_id,
                    decision="park",
                    reason=suspension.detail,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            await workflow.execute_activity(
                record_suspension,
                RecordSuspensionRequest(
                    workflow_id=workflow_id,
                    reason=suspension.reason.value,
                    resume_on=suspension.resume_on.value,
                    stage=suspension.stage,
                    detail=suspension.detail,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            await self.await_resume(suspension)
            await workflow.execute_activity(
                clear_suspension,
                ClearSuspensionRequest(workflow_id=workflow_id),
                start_to_close_timeout=short,
                retry_policy=retry,
            )

    @workflow.run
    async def run(self, params: PlanReviewInput) -> PlanReviewOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        model_timeout = timedelta(minutes=5)
        info = workflow.info()
        workflow_id = info.workflow_id
        execution_owner = info.parent.workflow_id if info.parent else workflow_id

        async def persist(state: str) -> None:
            await workflow.execute_activity(
                persist_execution_state,
                ExecutionState(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    state=state,
                    workflow_id=execution_owner,
                    repository=params.repo or None,
                    repository_sha=params.commit or None,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )

        async def audit(event: AuditEvent) -> None:
            await workflow.execute_activity(
                record_audit_event,
                event,
                start_to_close_timeout=short,
                retry_policy=retry,
            )

        async def usage(stage: str, outcome: ReviewOutcome) -> None:
            await workflow.execute_activity(
                record_usage_metrics,
                UsageMetrics(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    stage=stage,
                    workflow_id=workflow_id,
                    model_id=outcome.model_id,
                    prompt_tokens=outcome.prompt_tokens,
                    completion_tokens=outcome.completion_tokens,
                    cache_read_tokens=outcome.cache_read_tokens,
                    cache_write_tokens=outcome.cache_write_tokens,
                    total_tokens=outcome.total_tokens,
                    llm_calls=outcome.llm_calls,
                    cost_usd=outcome.cost_usd,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )

        await persist("PLANNING")

        context_summary = params.context_summary
        if not context_summary and params.repo:
            context: ContextResult = await workflow.execute_activity(
                gather_repo_context,
                ContextRequest(
                    repo=params.repo,
                    commit=params.commit,
                    focus=params.focus,
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                ),
                start_to_close_timeout=model_timeout,
                retry_policy=retry,
            )
            context_summary = context.summary

        draft: ModelResponse = await workflow.execute_activity(
            invoke_model,
            ModelRequest(
                logical_model=PLANNING_MODEL,
                prompt=_plan_prompt(params, context_summary, []),
                max_tokens=PLAN_MAX_TOKENS,
                execution_id=params.execution_id,
                task_id=params.task_id,
                stage="plan",
                system_prompt_name="planning",
            ),
            start_to_close_timeout=model_timeout,
            retry_policy=MODEL_RETRY_POLICY,
        )
        plan = draft.content or params.plan
        await audit(
            AuditEvent(
                event_id=f"{params.execution_id}:PLAN_GENERATED:0",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="PLAN_GENERATED",
                stage="PLANNING",
                new_state="PLANNING",
                model_id=draft.model_id,
                workflow_id=workflow_id,
            )
        )

        replans = 0
        attempt = 0
        plan_prompt = 0
        plan_completion = 0
        plan_cache_read = 0
        plan_cache_write = 0
        plan_total = 0
        plan_calls = 0
        while True:
            await persist("PLAN_REVIEW")
            outcome = await self._verified_review(
                params,
                ReviewRequest(
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    subject=plan,
                    context_ref=params.commit,
                    context_summary=context_summary,
                    repo=params.repo,
                ),
                workflow_id,
            )
            plan_prompt += outcome.prompt_tokens
            plan_completion += outcome.completion_tokens
            plan_cache_read += outcome.cache_read_tokens
            plan_cache_write += outcome.cache_write_tokens
            plan_total += outcome.total_tokens
            plan_calls += outcome.llm_calls
            await usage(
                "PLAN_REVIEW",
                replace(
                    outcome,
                    prompt_tokens=plan_prompt,
                    completion_tokens=plan_completion,
                    cache_read_tokens=plan_cache_read,
                    cache_write_tokens=plan_cache_write,
                    total_tokens=plan_total,
                    llm_calls=plan_calls,
                ),
            )
            await audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:REVIEW_COMPLETED:{attempt}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REVIEW_COMPLETED",
                    stage="PLAN_REVIEW",
                    prev_state="PLAN_REVIEW",
                    new_state="PLAN_REVIEW",
                    model_id=outcome.model_id,
                    decision=outcome.verdict,
                    prompt_version=outcome.prompt_version,
                    artifact_hashes={"attestation": outcome.attestation_hash},
                    workflow_id=workflow_id,
                )
            )

            if outcome.verdict == "pass":
                await persist("AWAITING_PLAN_APPROVAL")
                await audit(
                    AuditEvent(
                        event_id=f"{params.execution_id}:PLAN_APPROVED",
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        event_type="PLAN_APPROVED",
                        stage="PLAN_REVIEW",
                        prev_state="PLAN_REVIEW",
                        new_state="AWAITING_PLAN_APPROVAL",
                        decision="approve",
                        prompt_version=outcome.prompt_version,
                        artifact_hashes={"attestation": outcome.attestation_hash},
                        workflow_id=workflow_id,
                    )
                )
                return PlanReviewOutput(
                    execution_id=params.execution_id,
                    verdict=outcome.verdict,
                    approved=True,
                    escalated=False,
                    replans=replans,
                    attestation_hash=outcome.attestation_hash,
                    plan=plan,
                )

            if replans >= REPLAN_CAP:
                await persist("FAILED")
                await audit(
                    AuditEvent(
                        event_id=f"{params.execution_id}:REVIEW_ESCALATED",
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        event_type="REVIEW_ESCALATED",
                        stage="PLAN_REVIEW",
                        prev_state="PLAN_REVIEW",
                        new_state="FAILED",
                        decision="escalate",
                        reason=f"plan blocked after {replans} replans (cap {REPLAN_CAP})",
                        prompt_version=outcome.prompt_version,
                        artifact_hashes={"attestation": outcome.attestation_hash},
                        workflow_id=workflow_id,
                    )
                )
                return PlanReviewOutput(
                    execution_id=params.execution_id,
                    verdict=outcome.verdict,
                    approved=False,
                    escalated=True,
                    replans=replans,
                    attestation_hash=outcome.attestation_hash,
                    plan=plan,
                )

            replans += 1
            attempt += 1
            revised: ModelResponse = await workflow.execute_activity(
                invoke_model,
                ModelRequest(
                    logical_model=PLANNING_MODEL,
                    prompt=_plan_prompt(params, context_summary, outcome.findings),
                    max_tokens=PLAN_MAX_TOKENS,
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    stage="plan",
                    system_prompt_name="planning",
                ),
                start_to_close_timeout=model_timeout,
                retry_policy=MODEL_RETRY_POLICY,
            )
            plan = revised.content or plan
            await audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:PLAN_GENERATED:{attempt}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="PLAN_GENERATED",
                    stage="PLANNING",
                    prev_state="PLAN_REVIEW",
                    new_state="PLANNING",
                    model_id=revised.model_id,
                    reason=f"replan {replans}",
                    workflow_id=workflow_id,
                )
            )
