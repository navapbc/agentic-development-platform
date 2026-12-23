"""Temporal orchestrator that drives a bounded task from claim to draft PR and Jira linkback."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, FailureError
from temporalio.exceptions import TimeoutError as TemporalTimeoutError

with workflow.unsafe.imports_passed_through():
    from adapters.interfaces.git_host import PublishResult

    from services.integration.litellm_admin import (
        MODEL_BUDGET_REASONS,
        RUN_MODEL_BUDGET_EXCEEDED,
        TENANT_MODEL_BUDGET_EXCEEDED,
    )
    from services.integration.slack.messages import PostState
    from services.operator_remedy import OPERATOR_ACTOR_TYPE, Remedy
    from services.orchestration.branch_sync import RESYNC_CURRENT, RESYNC_MERGED
    from services.orchestration.change_narrative import (
        PullRequestNarrative,
        compose_pull_request_body,
        compose_testing_evidence,
    )
    from services.orchestration.detail_text import bounded_detail
    from services.orchestration.gates.contract import PAUSE_FOR_HUMAN, GateContext
    from services.orchestration.gates.runner import run_gate_stage
    from services.orchestration.intake_base import declared_issue_key
    from services.orchestration.model_path import model_unavailable_failure, model_unavailable_hop
    from services.orchestration.redo import (
        POLICY,
        REDO_DECISION,
        REDO_DECISION_UPDATE,
        REDO_OFFERED_QUERY,
        replans,
        reruns_review,
    )
    from services.orchestration.remedies import (
        abandoned_remedy,
        approval_rejected_remedy,
        branch_sync_remedy,
        claim_denied_remedy,
        code_defect_remedy,
        existing_pr_remedy,
        file_held_remedy,
        gate_decision_remedy,
        gate_rejected_remedy,
        implementation_remedy,
        issue_recheck_remedy,
        lockfile_failed_remedy,
        model_unavailable_park_remedy,
        plan_rejected_remedy,
        policy_denied_remedy,
        repair_remedy,
        resync_conflict_remedy,
        review_blocked_remedy,
        run_failed_remedy,
        with_redo,
        workflow_files_remedy,
    )
    from services.orchestration.temporal_activities.authorship import (
        SignAuthorshipRequest,
        VerifyAuthorshipRequest,
        sign_authorship,
        verify_authorship_merge,
    )
    from services.orchestration.temporal_activities.branch_sync import (
        RecheckRequest,
        RecheckResult,
        ResyncRequest,
        ResyncResult,
        recheck_issue,
        resync_branch,
    )
    from services.orchestration.temporal_activities.checks import (
        RunChecksRequest,
        RunChecksResult,
        run_checks,
    )
    from services.orchestration.temporal_activities.dependency import (
        CaptureBaseHeadRequest,
        CaptureBaseHeadResult,
        CheckDependencyCycleRequest,
        CheckDependencyCycleResult,
        DetectDependencyRequest,
        DetectDependencyResult,
        SignalDependencyReadyRequest,
        capture_base_head,
        check_dependency_cycle,
        detect_dependency,
        signal_dependency_ready,
    )
    from services.orchestration.temporal_activities.gates import (
        ClassifyTestFailuresRequest,
        EvaluateGateRequest,
        GatePlan,
        LoadGatePlanRequest,
        TriageResult,
        classify_test_failures,
        evaluate_gate,
        load_gate_plan,
    )
    from services.orchestration.temporal_activities.implementation import (
        FinalizeClaimRequest,
        FinalizeClaimResult,
        ResetCoordinationRequest,
        finalize_work_claim,
        reset_task_coordination,
    )
    from services.orchestration.temporal_activities.limits import (
        RUN_LIMITS_QUERY,
        PeriodAlertThread,
        RunBudget,
        RunBudgetRequest,
        RunLimits,
        RunLimitsState,
        RunUsage,
        TenantBudgetRequest,
        period_alert_thread,
        read_run_budget,
        read_tenant_budget,
    )
    from services.orchestration.temporal_activities.lockfile import (
        DependencyStepRequest,
        DependencyStepResult,
        prepare_dependencies,
    )
    from services.orchestration.temporal_activities.manifest import (
        RecordManifestRequest,
        record_manifest,
    )
    from services.orchestration.temporal_activities.model_access import (
        DeleteRunModelKeyRequest,
        delete_run_model_key,
    )
    from services.orchestration.temporal_activities.notify import (
        AlertHumanInterventionRequest,
        AlertHumanInterventionResult,
        alert_human_intervention,
    )
    from services.orchestration.temporal_activities.persistence import (
        PARK_KEY,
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
        PlanEvidenceRequest,
        gather_repo_context,
        record_plan_evidence,
    )
    from services.orchestration.temporal_activities.policy import (
        EvaluatePromotionRequest,
        EvaluatePromotionResult,
        evaluate_promotion,
    )
    from services.orchestration.temporal_activities.pull_request import (
        ApplyStatusRequest,
        CommitPushRequest,
        CommitPushResult,
        LinkbackRequest,
        LinkbackResult,
        ParkTaskRequest,
        ParkTaskResult,
        PromotePrRequest,
        PromotePrResult,
        ReadStatusRequest,
        ReadStatusResult,
        RecordApprovalRequest,
        RecordDependencyLinkRequest,
        UnparkTaskRequest,
        apply_task_status,
        commit_and_push,
        link_pr_to_issue,
        mark_task_parked,
        promote_pr,
        read_ticket_status,
        record_dependency_link,
        record_pr_approval,
        unmark_task_parked,
    )
    from services.orchestration.temporal_activities.redo import (
        AdmitApprovalRequest,
        AdmitApprovalResult,
        AdoptRedoRequest,
        AdoptRedoResult,
        RedoOffer,
        RedoOfferRequest,
        admit_approval,
        adopt_redo,
        redo_offer,
    )
    from services.orchestration.temporal_activities.repair import (
        AnalyzeCIFailureRequest,
        AnalyzeCIFailureResult,
        ApplyCIRepairRequest,
        ApplyCIRepairResult,
        analyze_ci_failure,
        apply_ci_repair,
    )
    from services.orchestration.temporal_activities.security import (
        ScanChangeRequest,
        ScanChangeResult,
        ScanFindingRecord,
        scan_change,
    )
    from services.orchestration.temporal_activities.suspension import (
        ClearSuspensionRequest,
        RecordSuspensionRequest,
        clear_suspension,
        record_suspension,
    )
    from services.orchestration.temporal_workflows.branch_sync import (
        BranchSyncInput,
        BranchSyncOutput,
        BranchSyncWorkflow,
    )
    from services.orchestration.temporal_workflows.implementation import (
        COST_BUDGET_EXCEEDED,
        EXISTING_PR_REUSED,
        LLM_CALLS_EXCEEDED,
        MAX_TOKENS_EXCEEDED,
        STAGE_ACTIVITY_TIMEOUT_SECONDS,
        ImplementationInput,
        ImplementationOutput,
        ImplementationWorkflow,
    )
    from services.orchestration.temporal_workflows.pull_request import (
        PullRequestInput,
        PullRequestOutput,
        PullRequestWorkflow,
    )
    from services.orchestration.temporal_workflows.review import (
        PlanReviewInput,
        PlanReviewOutput,
        PlanReviewWorkflow,
    )
    from services.orchestration.terminal_guard import (
        CompletionInputs,
        evaluate_completion,
    )
    from services.review.verifier import (
        REVIEW_VERIFICATION_PATCH,
        ReviewVerification,
        ReviewVerificationReceiver,
        invalid_signature_park,
    )

from adapters.interfaces.policy_engine import PolicyGate

from services.orchestration.suspension import (
    RESUME_LIMIT_PARK_UPDATE,
    RESUME_MODEL_PATH_UPDATE,
    ResumeOn,
    SuspendReason,
    Suspension,
    park_event_id,
)
from services.orchestration.temporal_workflows.park_buttons import ParkButtonsWorkflow
from services.orchestration.temporal_workflows.suspendable import (
    REPAIR_STAGE,
    STALE_DECISION,
    TENANT_LIFECYCLE_PATCH,
    is_code_defect,
)

CLAIM_DENIED = "claim_denied"
IMPL_FAILED = "impl_failed"
PLAN_REJECTED = "plan_rejected"
SYNC_PAUSED = "sync_paused"
BRANCH_READY = "branch_ready"
DRAFT_PR_OPEN = "draft_pr_open"
CI_PASSED = "ci_passed"
CI_FAILED = "ci_failed"
CHECKS_RUNNING = "CHECKS_RUNNING"
REPAIRING = "REPAIRING"
REVIEW_PASSED = "review_passed"
REVIEW_BLOCKED = "review_blocked"
POLICY_ALLOWED = "policy_allowed"
POLICY_DENIED = "policy_denied"
POLICY_EVALUATION = "POLICY_EVALUATION"
PR_PROMOTED = "pr_promoted"
PROMOTION_CANCELLED = "promotion_cancelled"
AWAITING_PR_APPROVAL = "AWAITING_PR_APPROVAL"
PR_CREATED = "PR_CREATED"
AWAITING_PR_CLOSE = "AWAITING_PR_CLOSE"
AWAITING_DEPENDENCY = "AWAITING_DEPENDENCY"
DEPENDENCY_CYCLE = "dependency_cycle"
DEPENDENCY_UNRESOLVED = "dependency_replans_exhausted"
AWAITING_HUMAN = "AWAITING_HUMAN"
HUMAN_ABANDONED = "human_abandoned"
CANCELLED = "CANCELLED"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
RUN_FAILED = "run_failed"
PR_MERGED = "pr_merged"
PR_CLOSED_UNMERGED = "pr_closed_unmerged"
TENANT_REMOVED = "tenant_removed"

_SEQUENCE_STRIDE = 100
_COMMIT_OFFSET = 2
_REPAIR_BASE_OFFSET = 3
_CI_TRIGGER_OFFSET = 4
_REPAIR_STRIDE = 2
_APPROVAL_OFFSET = 1
_PROMOTE_OFFSET = 2

# A commit clones the target repository. On an established repository that transfer has overrun
# a five-minute budget under load, and the sequence gate discards every retry that follows.
_COMMIT_TIMEOUT = timedelta(minutes=15)

_CODE_REVIEW = "code-review"
_SECURITY_REVIEW = "security-review"
_ACCEPTANCE = "acceptance"
_REVIEW = "REVIEW"
_REVIEW_KIND = "review"

# Patch ids that keep executions started before these branches existed replaying deterministically.
_DELETE_RUN_MODEL_KEY_PATCH = "delete-run-model-key"
_RUN_MODEL_BUDGET_STOP_PATCH = "run-model-budget-stop"
_FINALIZE_ON_CANCEL_PATCH = "finalize-on-cancel"
_CODE_DEFECT_ALERT_PATCH = "code-defect-alert"
_IMPLEMENTATION_TASK_DESCRIPTION_PATCH = "implementation-task-description"
_RUN_FAILED_ALERT_PATCH = "run-failed-alert"
_MODEL_PATH_PARK_PATCH = "model-path-park"
_MODEL_PATH_RESUME_WAIT_PATCH = "model-path-resume-wait"
_MANIFEST_MODEL_PATH_PARK_PATCH = "manifest-model-path-park"
_STAGE_MODEL_PATH_PARK_PATCH = "stage-model-path-park"
_REDO_DECISION_PATCH = "redo-decision"
_IMAGE_REDO_PATCH = "image-redo"
_REDO_REQUESTED = "redo_requested"
_SUSPENSION_TIMEOUT = timedelta(seconds=30)
_MODEL_PATH_RESUME_WAIT = timedelta(seconds=5)
_ADOPT_REDO_TIMEOUT = timedelta(minutes=2)
_MANIFEST_RETRY = RetryPolicy(
    maximum_attempts=6,
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=30),
)
_LIMIT_GRANTS_PATCH = "limit-grants"
_PINNED_RUN_LIMITS_PATCH = "pinned-run-limits"
_LIMIT_PARK_PATCH = "limit-park"
_LIMIT_PARK_RETRY_SIGNAL_PATCH = "limit-park-retry-signal"
_IMPLEMENTATION_LIMIT_PARK_PATCH = "implementation-limit-park"
_IMPLEMENTATION_LIMIT_REASONS = frozenset(
    {COST_BUDGET_EXCEEDED, MAX_TOKENS_EXCEEDED, LLM_CALLS_EXCEEDED}
)
_PERIOD_BUDGET_PARK_PATCH = "period-budget-park"
_PERIOD_BUDGET_THREAD_PATCH = "period-budget-thread"
_PLAN_REJECTED_PERSIST_PATCH = "plan-rejected-persist"
_ABANDONED_RESTART_ALERT_PATCH = "abandoned-restart-alert"
_FILE_IMPACT_REPORT_PATCH = "file-impact-report"
_COMMIT_GATES_PATCH = "commit-gates"
_RETRY_RESYNC_PATCH = "retry-resync"
_BLOCKED_STATE_PATCH = "blocked-terminal-state"
_SYNC_PAUSED_STATE_PATCH = "sync-paused-terminal-state"
_WORK_STARTED_AT_IMPLEMENTATION_PATCH = "work-started-at-implementation"
_RESYNC_TIMEOUT = timedelta(minutes=10)
_DEPENDENCY_STEP_TIMEOUT = timedelta(minutes=30)
_COMMIT_STAGE = "commit"
_FILE_CLAIM_GATE = "file_claim"
_WORKFLOW_FILES_GATE = "workflow_files"
_LOCKFILE_GATE = "lockfile"
_DEPENDENCY_SCAN_GATE = "dependency_scan"
_LIMIT_PARK_RESUME_WAIT = timedelta(minutes=5)
_RUN_LIMIT_NAMES = {
    COST_BUDGET_EXCEEDED: "IMPLEMENTATION_MAX_COST_USD",
    MAX_TOKENS_EXCEEDED: "IMPLEMENTATION_MAX_TOKENS",
    LLM_CALLS_EXCEEDED: "IMPLEMENTATION_MAX_LLM_CALLS",
    RUN_MODEL_BUDGET_EXCEEDED: "RUN_MODEL_BUDGET_USD",
    TENANT_MODEL_BUDGET_EXCEEDED: "TENANT_MODEL_BUDGET_USD",
}

_FAILURE_SUMMARY_LIMIT = 1000

_SLACK_ACTOR = "slack"
_RESUME_DECISION = "resume"
APPROVAL_BASIS = "approval_basis"

_GATE_FAILED_PREFIX = "gate_failed:"


def _thread_ids(thread: PeriodAlertThread | None) -> dict[str, str]:
    if thread is None:
        return {}
    if thread.ts:
        return {"period_alert_ts": thread.ts}
    return {"period_alert_fallback": thread.reason}


def _gate_names(human_review: Sequence[str]) -> str:
    """Render policy human-review entries as the gate names an operator passes to `inv gate`.

    The promotion policy emits each entry as ``gate_failed:<name>``. Carried through verbatim the
    operator is told to approve a gate called ``gate_failed:security-review``, which is not the
    name on any gate.
    """
    return ",".join(entry.removeprefix(_GATE_FAILED_PREFIX) for entry in human_review)


def _gate_findings(
    gates: Sequence[str], summaries: Mapping[str, str], findings: Mapping[str, Sequence[str]]
) -> str:
    """Each gate's summary and finding titles, which a park on those gates asks a human to judge."""
    blocks = []
    for gate in gates:
        lines = [f"Findings of the {gate} gate:"]
        if summary := summaries.get(gate):
            lines.append(summary)
        lines += [f"- {title}" for title in findings.get(gate) or ()]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _gate_label(gates: Sequence[str]) -> str:
    names = ", ".join(gates)
    return f"{names} gate" if len(gates) == 1 else f"{names} gates"


def _gate_pause_detail(
    gates: Sequence[str], summaries: Mapping[str, str], findings: Mapping[str, Sequence[str]]
) -> str:
    """The detail of a park on paused gates, which says what Approve and Reject do."""
    verb = "blocked this change and waits" if len(gates) == 1 else "blocked this change and wait"
    return (
        f"The {_gate_label(gates)} {verb} for a decision. Approve accepts the change as it is, "
        "and Reject cancels the run.\n\n" + _gate_findings(gates, summaries, findings)
    )


@dataclass
class DraftPullRequestInput:
    task_id: str
    execution_id: str
    repo: str
    base: str
    base_sha: str
    task: str
    issue_key: str = ""
    focus: str = ""
    task_description: str = ""
    work_unit: str = "unit-1"
    agent_id: str = "agent-a"
    file_impact: list[str] = field(default_factory=list)
    commit_message: str = "Apply bounded agent change"
    title: str = ""
    body: str = ""
    stored_issue: dict[str, Any] = field(default_factory=dict)
    max_cost_usd: float = 5.0
    max_llm_calls: int = 200
    max_tokens: int = 2_000_000
    activity_timeout_seconds: float = STAGE_ACTIVITY_TIMEOUT_SECONDS
    build_id: str = ""
    parked_status: str = ""
    checks_timeout_minutes: int = 25
    max_repair_attempts: int = 5
    run_reviews: bool = False
    run_planning: bool = False
    run_policy: bool = False
    run_test_triage: bool = False
    run_approval: bool = False
    run_dependency_detection: bool = False
    max_dependency_replans: int = 3
    await_pr_close: bool = False
    jira_project: str = ""
    snapshot_version: int = 0
    plan_approved: bool = False
    jira_snapshot_current: bool = True
    review_task_queue: str = ""
    seed_plan: str = ""
    """An approved plan a restart carries over, which the run parks at the plan gate without
    planning again."""
    seed_plan_verdict: str = ""
    seed_plan_attestation: str = ""
    seed_context_summary: str = ""
    seed_context_package: dict[str, Any] = field(default_factory=dict)


@dataclass
class DraftPullRequestOutput:
    execution_id: str
    status: str
    terminal_reason: str = ""
    plan_status: str = ""
    plan_verdict: str = ""
    branch: str = ""
    pr_number: int = 0
    pr_url: str = ""
    linkback: str = "none"
    reused: bool = False
    ci_status: str = ""
    repair_attempts: int = 0
    review_status: str = ""
    code_verdict: str = ""
    security_verdict: str = ""
    acceptance_verdict: str = ""
    review_verdicts: dict[str, str] = field(default_factory=dict)
    review_attestations: dict[str, str] = field(default_factory=dict)
    review_findings: dict[str, list[str]] = field(default_factory=dict)
    review_summaries: dict[str, str] = field(default_factory=dict)
    policy_status: str = ""
    policy_bundle_version: str = ""
    policy_next_action: str = ""
    policy_reasons: list[str] = field(default_factory=list)
    scan_blocking_findings: int = 0
    scan_findings: list[dict[str, str]] = field(default_factory=list)
    scan_severity_counts: dict[str, int] = field(default_factory=dict)
    approval_status: str = ""
    approver: str = ""
    promoted: bool = False
    pr_merged: bool = False
    pr_close_status: str = ""


@dataclass(frozen=True)
class _PrApproval:
    approved: bool
    approver: str = ""


@dataclass(frozen=True)
class _PrClosed:
    merged: bool


@dataclass(frozen=True)
class _RepairDecision:
    retry: bool
    actor: str = ""
    actor_type: str = OPERATOR_ACTOR_TYPE
    basis: str = ""

    @property
    def label(self) -> str:
        return "retry" if self.retry else "abandon"


@dataclass(frozen=True)
class _GateDecision:
    gate: str
    approved: bool
    actor: str = ""
    actor_type: str = OPERATOR_ACTOR_TYPE
    basis: str = ""
    redo: bool = False
    refused: bool = False

    @property
    def label(self) -> str:
        if self.redo:
            return REDO_DECISION
        if self.refused:
            return PostState.APPROVAL_REFUSED.value
        return "approved" if self.approved else "rejected"


def _decision_correlation_ids(park_key: str, basis: str) -> dict[str, str]:
    if not park_key:
        return {}
    return {PARK_KEY: park_key, **({APPROVAL_BASIS: basis} if basis else {})}


@dataclass
class ParkDecisionOutcome:
    """The decision that resolves a park, returned to the caller that sent a decision update.

    ``applied`` is false when an earlier decision for the same park already stood, in which
    case the other fields describe that earlier decision.
    """

    decision: str
    actor: str
    actor_type: str
    applied: bool


def _resume_outcome(
    recorded: ParkDecisionOutcome | None,
    resumed_keys: set[str],
    park_key: str,
    actor: str,
    actor_type: str,
) -> tuple[ParkDecisionOutcome, ParkDecisionOutcome | None]:
    if recorded is None and park_key not in resumed_keys:
        resume = ParkDecisionOutcome(_RESUME_DECISION, actor, actor_type, applied=True)
        return replace(resume), resume
    if recorded is None:
        return ParkDecisionOutcome(_RESUME_DECISION, actor, actor_type, applied=False), None
    outcome = ParkDecisionOutcome(recorded.decision, recorded.actor, recorded.actor_type, False)
    return outcome, None


@dataclass
class _PlanResult:
    rejected: bool
    output: DraftPullRequestOutput | None = None
    plan_text: str = ""
    context_summary: str = ""
    context_package: dict[str, Any] = field(default_factory=dict)


@dataclass
class _DependencyOutcome:
    plan_text: str
    context_package: dict[str, Any]
    rejection: DraftPullRequestOutput | None = None


def _project_from_issue(issue_key: str) -> str:
    return issue_key.split("-", 1)[0] if "-" in issue_key else ""


def _billable_tokens(usage: RunUsage) -> int:
    return max(0, usage.tokens - usage.cache_read_tokens)


def _model_budget_reason(terminal_reason: str) -> str:
    return terminal_reason if terminal_reason in MODEL_BUDGET_REASONS else ""


def _scanner_unavailable_result(plan: GatePlan) -> ScanChangeResult:
    names = [node.name for node in plan.scanner]
    findings = [
        ScanFindingRecord(
            finding_id=f"{name}-backend-error",
            scanner=name,
            kind="error",
            severity="critical",
            title=f"gate {name!r} backend failed",
            detail="scanner backend unavailable after retries",
            rule_id="gate-backend-error",
        )
        for name in names
    ]
    return ScanChangeResult(
        scanners=names,
        findings=findings,
        blocking_count=len(findings),
        threshold="high",
        content_hash="",
        evidence_id="",
        severity_counts={"critical": len(findings)} if findings else {},
        scanner_verdicts={name: "block" for name in names},
    )


def _acceptance_criteria(params: DraftPullRequestInput) -> str:
    """Resolve the acceptance criteria the completion gate judges against.

    Backends that expose a dedicated criteria field supply it on the stored issue.
    The rebar backend has no such field and carries the criteria inside the ticket
    description, so the description is the fallback.
    """
    stated = str(params.stored_issue.get("acceptance_criteria") or "").strip()
    return stated or params.task_description.strip()


def _change_subject(
    impl: ImplementationOutput, commit_sha: str, checks_command: str = "", checks_output: str = ""
) -> str:
    """Describe the change under review, with the passing project checks as evidence when they
    ran, so a criterion such as a passing test suite can be judged against their output."""
    files = "\n".join(impl.changed_files) if impl.changed_files else "(no file list)"
    subject = f"Change on branch {impl.branch} at {commit_sha}.\nChanged files:\n{files}"
    if impl.summary:
        subject = f"{subject}\n\nImplementation summary:\n{impl.summary}"
    if checks_command:
        output = bounded_detail(checks_output.strip()) or "(no output)"
        subject = (
            f"{subject}\n\nVerification evidence:\nThe project checks `{checks_command}` ran "
            f"against {commit_sha} and exited 0. Their output:\n{output}"
        )
    return subject


def _failure_summary(error: BaseException) -> str:
    root = error
    seen = {id(root)}
    while root.__cause__ is not None and id(root.__cause__) not in seen:
        root = root.__cause__
        seen.add(id(root))
    return _summary_of(root)


def _summary_of(root: BaseException) -> str:
    kind = root.type if isinstance(root, ApplicationError) and root.type else type(root).__name__
    message = root.message if isinstance(root, FailureError) else str(root)
    summary = f"{kind}: {message}" if message else kind
    if len(summary) > _FAILURE_SUMMARY_LIMIT:
        return f"{summary[: _FAILURE_SUMMARY_LIMIT - 3]}..."
    return summary


def _intervention_event_id(
    params: DraftPullRequestInput, event_type: str, park_key: str, unkeyed_subject: str
) -> str:
    """Return the ID of a park's intervention audit event.

    A keyed park takes its ID from the park key, so a park repeated on one gate or repair
    attempt writes its own events. An unkeyed park keeps the ID of runs recorded before the
    park-decision-key patch.
    """
    if park_key:
        return park_event_id(park_key, event_type)
    return f"{params.execution_id}:{event_type}:{unkeyed_subject}"


def _repair_sequence(impl: ImplementationOutput, attempt: int) -> int:
    """The sequence of the commit in repair slot `attempt`, which a re-sync also takes."""
    return impl.claim_version * _SEQUENCE_STRIDE + _REPAIR_BASE_OFFSET + _REPAIR_STRIDE * attempt


def _patched_at(patch: str, point: int | str) -> bool:
    """Whether `patch` applies at one numbered point of a run, such as a commit sequence.

    The SDK memoizes a patch at its first use, so a run moved onto a newer build that replays a
    point recorded before the patch would otherwise skip the patch at every later point too.
    """
    return workflow.patched(f"{patch}-{point}")


def _running_build(fallback: str) -> str:
    """The build running this workflow task, or `fallback` for a worker without versioning.

    An unversioned worker reports its binary checksum as the build with no deployment name.
    """
    version = workflow.info().get_current_deployment_version()
    if version is None or not version.deployment_name or not version.build_id:
        return fallback
    return version.build_id


def _park_ordinal(park_key: str) -> str:
    return park_key.rsplit(":", 1)[-1]


def _commit_park(issue_key: str, result: CommitPushResult) -> tuple[str, str, Remedy] | None:
    """The gate, detail, and remedy of the park a commit result needs, or None to go on."""
    if result.held_path:
        return (
            _FILE_CLAIM_GATE,
            f"{result.held_path} is held by work unit {result.held_by_work_unit} "
            f"of {result.held_by_task_id}",
            file_held_remedy(
                issue_key,
                _FILE_CLAIM_GATE,
                path=result.held_path,
                holder_task_id=result.held_by_task_id,
                holder_work_unit=result.held_by_work_unit,
            ),
        )
    if result.guarded_paths:
        return (
            _WORKFLOW_FILES_GATE,
            result.guarded_diff,
            workflow_files_remedy(issue_key, _WORKFLOW_FILES_GATE, paths=result.guarded_paths),
        )
    return None


@workflow.defn
class DraftPullRequestWorkflow(ReviewVerificationReceiver, ParkButtonsWorkflow):
    def __init__(self) -> None:
        super().__init__()
        self._sync: BranchSyncOutput | None = None
        self._commit: CommitPushResult | None = None
        self._outside_file_impact: list[str] = []
        self._regenerated_lockfiles: list[str] = []
        self._checks_command = ""
        self._checks_ran = True
        self._pr: PullRequestOutput | None = None
        self._pr_body: str = ""
        self._pr_approval: _PrApproval | None = None
        self._pr_closed: _PrClosed | None = None
        self._repair_decision: _RepairDecision | None = None
        self._gate_decision: _GateDecision | None = None
        self._max_attempt_used: int = 0
        self._repair_cost: float = 0.0
        self._repair_tokens: int = 0
        self._repair_cache_read_tokens: int = 0
        self._repair_llm_calls: int = 0
        self._platform_usage: RunUsage | None = None
        self._pins_limits = False
        self._pinned_limits: RunLimits | None = None
        self._effective_limits: RunLimits | None = None
        self._plan_approved: bool = False
        self._alert_seq: int = 0
        self._checks_output: str = ""
        self._repairs_exhausted: bool = False
        self._dependency_finding: DetectDependencyResult | None = None
        self._replan_attempts: int = 0
        self._dependency_seq: int = 0
        self._base_sha: str = ""
        self._resyncs = 0
        self._authorship: dict[str, dict] = {}
        self._claim_owner_workflow_id: str = ""
        self._claim_completed: bool = False
        self._run_model_key_deleted: bool = False
        self._stage: str = "manifest"
        self._plan_children: int = 0
        self._model_path_resume: ParkDecisionOutcome | None = None
        self._model_path_resumed_keys: set[str] = set()
        self._limit_resume: ParkDecisionOutcome | None = None
        self._limit_resumed_keys: set[str] = set()
        self._start_build: str = ""
        self._pin_epoch: int = 0
        self._redos: int = 0
        self._redo_invalidated: frozenset[str] = frozenset()
        self._redo_offered: bool = False
        self._park_refreshes: int = 0
        self._closed_for_removal = False
        self._signature_parks: int = 0

    async def _record_suspension(self, workflow_id: str, suspension: Suspension) -> None:
        await workflow.execute_activity(
            record_suspension,
            RecordSuspensionRequest(
                workflow_id=workflow_id,
                reason=suspension.reason.value,
                resume_on=suspension.resume_on.value,
                parked_build_id=suspension.parked_build_id,
                stage=suspension.stage,
                detail=suspension.detail,
            ),
            start_to_close_timeout=_SUSPENSION_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _clear_suspension(self, workflow_id: str) -> None:
        await workflow.execute_activity(
            clear_suspension,
            ClearSuspensionRequest(workflow_id=workflow_id),
            start_to_close_timeout=_SUSPENSION_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _sign_authorship(
        self,
        params: DraftPullRequestInput,
        *,
        kind: str,
        artifact: str,
        commit: str = "",
        force: bool = False,
    ) -> None:
        if kind in self._authorship and not force:
            return
        record = await workflow.execute_activity(
            sign_authorship,
            SignAuthorshipRequest(
                execution_id=params.execution_id, kind=kind, artifact=artifact, commit=commit
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if record is not None:
            self._authorship[kind] = record

    async def _verify_authorship(self) -> None:
        await workflow.execute_activity(
            verify_authorship_merge,
            VerifyAuthorshipRequest(records=list(self._authorship.values())),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    @property
    def _head_sha(self) -> str:
        """The branch head the run last committed, or the base before its first commit."""
        return self._commit.commit_sha if self._commit else self._base_sha

    @workflow.signal(name="submit_pr_approval")
    def submit_pr_approval(self, approved: bool, approver: str = "") -> None:
        self._pr_approval = _PrApproval(approved=approved, approver=approver)
        self._resume_trigger = ResumeOn.HUMAN_APPROVAL.value
        self._resume_requested = True

    @workflow.signal(name="submit_completion")
    def submit_completion(self, merged: bool, actor: str = "") -> None:
        self._pr_closed = _PrClosed(merged=merged)
        self._resume_trigger = ResumeOn.PR_CLOSED.value
        self._resume_requested = True

    @workflow.signal(name="submit_pr_closed")
    def submit_pr_closed(self, merged: bool) -> None:
        self.submit_completion(merged)

    @workflow.signal(name="submit_repair_decision")
    def submit_repair_decision(self, retry: bool, actor: str = "") -> None:
        if self._park_keys:
            park_key = self._waiting_park_key(repair=True)
            if park_key and self._repair_decision is None:
                if (
                    retry
                    and self._limit_parked(park_key)
                    and workflow.patched(_LIMIT_PARK_RETRY_SIGNAL_PATCH)
                ):
                    return
                self._repair_decision = _RepairDecision(retry=retry, actor=actor)
            return
        self._repair_decision = _RepairDecision(retry=retry, actor=actor)
        self._resume_trigger = ResumeOn.HUMAN_APPROVAL.value
        self._resume_requested = True

    @workflow.signal(name="submit_gate_decision")
    def submit_gate_decision(self, gate: str, approved: bool, actor: str = "") -> None:
        if self._park_keys:
            if self._waiting_park_key(repair=False) and self._gate_decision is None:
                self._gate_decision = _GateDecision(gate=gate, approved=approved, actor=actor)
            return
        self._gate_decision = _GateDecision(gate=gate, approved=approved, actor=actor)
        self._resume_trigger = ResumeOn.HUMAN_APPROVAL.value
        self._resume_requested = True

    @workflow.update(name="apply_gate_decision")
    def apply_gate_decision(
        self,
        park_key: str,
        approved: bool,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> ParkDecisionOutcome:
        recorded = self._gate_decision
        applied = recorded is None
        if recorded is None:
            recorded = _GateDecision(
                gate="", approved=approved, actor=actor, actor_type=actor_type, basis=basis
            )
            self._gate_decision = recorded
        return ParkDecisionOutcome(recorded.label, recorded.actor, recorded.actor_type, applied)

    @apply_gate_decision.validator
    def _validate_gate_decision(
        self,
        park_key: str,
        approved: bool,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> None:
        self._require_waiting_park(park_key, repair=False)

    @workflow.update(name=REDO_DECISION_UPDATE)
    def apply_redo_decision(
        self,
        park_key: str,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> ParkDecisionOutcome:
        recorded = self._gate_decision
        applied = recorded is None
        if recorded is None:
            recorded = _GateDecision(
                gate="",
                approved=False,
                actor=actor,
                actor_type=actor_type,
                basis=basis,
                redo=True,
            )
            self._gate_decision = recorded
        return ParkDecisionOutcome(recorded.label, recorded.actor, recorded.actor_type, applied)

    @apply_redo_decision.validator
    def _validate_redo_decision(
        self,
        park_key: str,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> None:
        self._require_waiting_park(park_key, repair=False)

    @workflow.query(name=REDO_OFFERED_QUERY)
    def redo_offered(self) -> bool:
        return self._redo_offered

    @workflow.query(name=RUN_LIMITS_QUERY)
    def run_limits(self) -> RunLimitsState:
        return RunLimitsState(configured=self._pinned_limits, effective=self._effective_limits)

    @workflow.update(name="apply_repair_decision")
    def apply_repair_decision(
        self,
        park_key: str,
        retry: bool,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> ParkDecisionOutcome:
        recorded = self._repair_decision
        applied = recorded is None
        if recorded is None:
            recorded = _RepairDecision(retry=retry, actor=actor, actor_type=actor_type, basis=basis)
            self._repair_decision = recorded
        return ParkDecisionOutcome(recorded.label, recorded.actor, recorded.actor_type, applied)

    @apply_repair_decision.validator
    def _validate_repair_decision(
        self,
        park_key: str,
        retry: bool,
        actor: str,
        actor_type: str = _SLACK_ACTOR,
        basis: str = "",
    ) -> None:
        self._require_waiting_park(park_key, repair=True, retry=retry)

    @workflow.update(name=RESUME_MODEL_PATH_UPDATE)
    async def resume_model_path(
        self, park_key: str, actor: str, actor_type: str = OPERATOR_ACTOR_TYPE
    ) -> ParkDecisionOutcome:
        if workflow.patched(_MODEL_PATH_RESUME_WAIT_PATCH):
            try:
                await workflow.wait_condition(
                    lambda: (
                        self._parked_on(SuspendReason.MODEL_UNAVAILABLE, park_key)
                        or park_key in self._model_path_resumed_keys
                    ),
                    timeout=_MODEL_PATH_RESUME_WAIT,
                )
            except TimeoutError as exc:
                raise ApplicationError(STALE_DECISION, non_retryable=True) from exc
        elif not self._parked_on(SuspendReason.MODEL_UNAVAILABLE, park_key):
            raise ApplicationError(STALE_DECISION, non_retryable=True)
        outcome, resume = _resume_outcome(
            self._model_path_resume, self._model_path_resumed_keys, park_key, actor, actor_type
        )
        if resume is not None:
            self._model_path_resume = resume
            self._model_path_resumed_keys.add(park_key)
        return outcome

    @resume_model_path.validator
    def _validate_model_path_resume(
        self, park_key: str, actor: str, actor_type: str = OPERATOR_ACTOR_TYPE
    ) -> None:
        # A worker without a cached run applies an update before the activity results that
        # bring the run to its park, so the park itself is checked in the handler. Only checks
        # that hold whatever the run's progress belong here.
        if not park_key or park_key in self._model_path_resumed_keys:
            raise ValueError(STALE_DECISION)

    @workflow.update(name=RESUME_LIMIT_PARK_UPDATE)
    async def resume_limit_park(
        self, park_key: str, actor: str, actor_type: str = OPERATOR_ACTOR_TYPE
    ) -> ParkDecisionOutcome:
        try:
            await workflow.wait_condition(
                lambda: (
                    self._parked_on(SuspendReason.LIMIT_REACHED, park_key)
                    or park_key in self._limit_resumed_keys
                ),
                timeout=_LIMIT_PARK_RESUME_WAIT,
            )
        except TimeoutError as exc:
            raise ApplicationError(STALE_DECISION, non_retryable=True) from exc
        outcome, resume = _resume_outcome(
            self._limit_resume, self._limit_resumed_keys, park_key, actor, actor_type
        )
        if resume is not None:
            self._limit_resume = resume
            self._limit_resumed_keys.add(park_key)
        return outcome

    @resume_limit_park.validator
    def _validate_limit_park_resume(
        self, park_key: str, actor: str, actor_type: str = OPERATOR_ACTOR_TYPE
    ) -> None:
        if not park_key or park_key in self._limit_resumed_keys:
            raise ValueError(STALE_DECISION)

    def _parked_on(self, reason: SuspendReason, park_key: str) -> bool:
        suspension = self._suspension
        return (
            suspension is not None
            and suspension.reason == reason
            and suspension.park_key == park_key
        )

    @workflow.run
    async def run(self, params: DraftPullRequestInput) -> DraftPullRequestOutput:
        """Drive the orchestration to its outcome, or close the run when its tenant is removed.

        A removed tenant's run closes where it stands, inside a park, a child workflow, or an
        activity, and schedules no activity, because no activity worker polls a removed
        tenant's queue. The tenant lifecycle task settles the claim of a run closed this way.
        """
        orchestration = asyncio.create_task(self._settled_outcome(params))
        try:
            await workflow.wait_condition(lambda: orchestration.done() or self._tenant_removing())
        except asyncio.CancelledError:
            orchestration.cancel()
            return await orchestration
        if not orchestration.done() and workflow.patched(TENANT_LIFECYCLE_PATCH):
            self._closed_for_removal = True
            orchestration.cancel()
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=TENANT_REMOVED,
                terminal_reason=TENANT_REMOVED,
            )
        return await orchestration

    async def _settled_outcome(self, params: DraftPullRequestInput) -> DraftPullRequestOutput:
        """Drive the orchestration and settle the work claim however the run ends.

        Every exit has to settle the claim, otherwise the work unit stays claimed and no
        later run can take it. `inv restart` drops a row this leaves behind. A run that fails on
        an error no outcome handles is recorded as FAILED and alerted before the claim settles.
        """
        try:
            outcome = await self._orchestrate(params)
        except asyncio.CancelledError:
            if self._closed_for_removal:
                raise
            # Temporal delivers a workflow cancel to the run task once, so the activities the
            # cleanup schedules after catching it run to completion and are not cancelled.
            if workflow.patched(_FINALIZE_ON_CANCEL_PATCH):
                await self._finalize_claim(params)
            raise
        except Exception as exc:
            if self._closed_for_removal:
                raise
            if isinstance(exc, FailureError) and workflow.patched(_RUN_FAILED_ALERT_PATCH):
                await self._report_run_failure(params, exc)
            await self._finalize_claim(params)
            raise
        await self._finalize_claim(params)
        return outcome

    async def _enter_stage(self, params: DraftPullRequestInput, stage: str) -> None:
        await self._hold_while_tenant_disabled(stage, _running_build(params.build_id))
        self._stage = stage

    async def _report_run_failure(self, params: DraftPullRequestInput, error: FailureError) -> None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        workflow_id = workflow.info().workflow_id
        stage = self._stage
        summary = _failure_summary(error)
        commit_sha = self._head_sha
        with contextlib.suppress(Exception):
            await workflow.execute_activity(
                persist_execution_state,
                ExecutionState(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    state=FAILED,
                    workflow_id=workflow_id,
                    repository=params.repo or None,
                    repository_sha=commit_sha or None,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
        with contextlib.suppress(Exception):
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:RUN_FAILED",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="RUN_FAILED",
                    stage=stage,
                    new_state=FAILED,
                    workflow_id=workflow_id,
                    reason=summary,
                )
            )
        with contextlib.suppress(Exception):
            await self._terminal_alert(
                params,
                workflow_id,
                reason=RUN_FAILED,
                stage=stage,
                detail=summary,
                remedy=run_failed_remedy(params.issue_key, stage),
            )

    async def _finalize_claim(self, params: DraftPullRequestInput) -> None:
        await self._delete_run_model_key(params)
        owner = self._claim_owner_workflow_id
        if not owner:
            return
        self._claim_owner_workflow_id = ""
        settled: FinalizeClaimResult | None = None
        try:
            settled = await workflow.execute_activity(
                finalize_work_claim,
                FinalizeClaimRequest(
                    task_id=params.task_id,
                    work_unit=params.work_unit,
                    owner_workflow_id=owner,
                    completed=self._claim_completed,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except Exception:
            settled = None
        try:
            await self._audit(self._settlement_event(params, owner, settled))
        except Exception:
            # Neither settling the claim nor recording the attempt may replace the run's
            # own outcome. A claim left unsettled is recoverable with inv restart.
            return

    async def _delete_run_model_key(self, params: DraftPullRequestInput) -> None:
        if self._run_model_key_deleted or not workflow.patched(_DELETE_RUN_MODEL_KEY_PATCH):
            return
        self._run_model_key_deleted = True
        try:
            await workflow.execute_activity(
                delete_run_model_key,
                DeleteRunModelKeyRequest(execution_id=params.execution_id),
                start_to_close_timeout=timedelta(seconds=30),
                schedule_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except Exception:
            # The key expires at the access TTL, so a failed delete never replaces the outcome.
            return

    def _settlement_event(
        self,
        params: DraftPullRequestInput,
        owner: str,
        settled: FinalizeClaimResult | None,
    ) -> AuditEvent:
        if settled is None:
            decision = "not_settled"
            reason = "finalize_work_claim did not complete"
        elif not settled.finalized:
            decision = "not_settled"
            reason = f"no claim held by {owner} for work unit {params.work_unit}"
        else:
            decision = settled.state
            reason = None
        return AuditEvent(
            event_id=f"{params.execution_id}:WORK_UNIT_SETTLED",
            task_id=params.task_id,
            execution_id=params.execution_id,
            event_type="WORK_UNIT_SETTLED",
            stage="SETTLING",
            decision=decision,
            reason=reason,
            workflow_id=owner,
        )

    async def _orchestrate(self, params: DraftPullRequestInput) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        workflow_id = workflow.info().workflow_id
        self._start_build = params.build_id
        if workflow.patched(_PINNED_RUN_LIMITS_PATCH):
            self._pins_limits = True
            await self._run_limits(params)

        tracker_key = declared_issue_key(params.stored_issue.get("labels") or ())
        default_title = (
            f"{tracker_key}: {params.task}" if tracker_key else f"[{params.task_id}] {params.task}"
        )
        title = params.title or default_title

        while True:
            try:
                await workflow.execute_activity(
                    record_manifest,
                    RecordManifestRequest(
                        execution_id=params.execution_id,
                        task_id=params.task_id,
                        repository_sha=params.base_sha,
                        snapshot_version=params.snapshot_version,
                        repo=params.repo,
                    ),
                    start_to_close_timeout=short,
                    retry_policy=_MANIFEST_RETRY,
                )
                break
            except FailureError as exc:
                hop = model_unavailable_hop(exc)
                if hop is None or not workflow.patched(_MANIFEST_MODEL_PATH_PARK_PATCH):
                    raise
                await self._park_for_model_path(
                    params, workflow_id, stage="manifest", hop=hop, error=exc
                )

        async def linkback_existing(pr_url: str, branch: str) -> str:
            if not params.issue_key:
                return "none"
            result: LinkbackResult = await workflow.execute_activity(
                link_pr_to_issue,
                LinkbackRequest(
                    issue_key=params.issue_key,
                    execution_id=params.execution_id,
                    pr_url=pr_url,
                    pr_title=title,
                    repo=params.repo,
                    branch=branch,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            return result.action

        self._plan_approved = params.plan_approved
        self._base_sha = params.base_sha
        plan_text = ""
        context_package: dict[str, Any] = {}
        if params.run_planning:
            await self._enter_stage(params, "plan")
            plan_result = await self._produce_plan(params, workflow_id)
            if plan_result.rejected and plan_result.output is not None:
                return plan_result.output
            plan_text = plan_result.plan_text
            context_package = plan_result.context_package

        if params.run_dependency_detection and context_package:
            await self._enter_stage(params, "dependency")
            outcome = await self._resolve_dependencies(
                params, workflow_id, plan_text, context_package
            )
            if outcome.rejection is not None:
                return outcome.rejection
            plan_text = outcome.plan_text
            context_package = outcome.context_package

        await self._sign_authorship(
            params, kind="plan", artifact=plan_text or params.task, commit=self._base_sha
        )

        if params.work_unit:
            self._claim_owner_workflow_id = workflow_id

        coding_task = params.task
        if params.task_description and workflow.patched(_IMPLEMENTATION_TASK_DESCRIPTION_PATCH):
            coding_task = f"{coding_task}\n\n{params.task_description}"

        await self._enter_stage(params, "implementation")
        if await self._hold_at_period_budget(params, workflow_id, "implementation"):
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=HUMAN_ABANDONED,
                terminal_reason=HUMAN_ABANDONED,
            )
        limits = await self._run_limits(params)
        work_started = bool(params.issue_key) and workflow.patched(
            _WORK_STARTED_AT_IMPLEMENTATION_PATCH
        )
        if work_started:
            await self._apply_work_started(params)
        impl, impl_child_id = await self._implementation_child(
            params,
            workflow_id,
            ImplementationInput(
                task_id=params.task_id,
                execution_id=params.execution_id,
                repo=params.repo,
                commit=self._base_sha,
                task=coding_task,
                base=params.base,
                focus=params.focus,
                work_unit=params.work_unit,
                agent_id=params.agent_id,
                file_impact=list(params.file_impact),
                max_cost_usd=limits.max_cost_usd,
                max_llm_calls=limits.max_llm_calls,
                max_tokens=limits.max_tokens,
                activity_timeout_seconds=params.activity_timeout_seconds,
                plan=plan_text,
                context_package=context_package,
                owner_workflow_id=workflow_id,
            ),
        )
        if impl.claimed:
            # A child that completed under the previous build reports no owner, and the claim
            # row it wrote names the child workflow rather than this one.
            self._claim_owner_workflow_id = impl.claim_owner_workflow_id or impl_child_id
        else:
            self._claim_owner_workflow_id = ""

        if impl.status == "implemented":
            breach = self._budget_breach(await self._run_limits(params), impl)
            if breach:
                impl = replace(impl, status="failed", terminal_reason=breach, agent_completed=True)

        if impl.status == EXISTING_PR_REUSED:
            action = await linkback_existing(impl.pr_url, impl.branch)
            await self._terminal_alert(
                params,
                workflow_id,
                reason=EXISTING_PR_REUSED,
                stage="implementation",
                detail=impl.pr_url,
                remedy=existing_pr_remedy(params.issue_key, impl.pr_url),
            )
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=EXISTING_PR_REUSED,
                terminal_reason=EXISTING_PR_REUSED,
                branch=impl.branch,
                pr_number=impl.pr_number,
                pr_url=impl.pr_url,
                linkback=action,
                reused=True,
            )

        if impl.status == "claim_denied":
            await self._terminal_alert(
                params,
                workflow_id,
                reason=CLAIM_DENIED,
                stage="claim",
                detail=impl.terminal_reason,
                remedy=claim_denied_remedy(params.issue_key),
            )
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=CLAIM_DENIED,
                terminal_reason=impl.terminal_reason,
            )

        while (
            impl.status != "implemented"
            and impl.agent_completed
            and impl.terminal_reason in _IMPLEMENTATION_LIMIT_REASONS
            and workflow.patched(_IMPLEMENTATION_LIMIT_PARK_PATCH)
        ):
            if await self._park_for_implementation_limit(params, impl, workflow_id):
                return DraftPullRequestOutput(
                    execution_id=params.execution_id,
                    status=HUMAN_ABANDONED,
                    terminal_reason=HUMAN_ABANDONED,
                    branch=impl.branch,
                )
            breach = self._budget_breach(await self._run_limits(params), impl)
            if breach:
                impl = replace(impl, terminal_reason=breach)
            else:
                impl = replace(impl, status="implemented", terminal_reason=COMPLETED)

        if impl.status != "implemented":
            await self._terminal_alert(
                params,
                workflow_id,
                reason=impl.terminal_reason or IMPL_FAILED,
                stage="implementation",
                detail=impl.summary or impl.terminal_reason,
                remedy=implementation_remedy(
                    impl.terminal_reason or IMPL_FAILED,
                    issue_key=params.issue_key,
                    execution_id=params.execution_id,
                ),
            )
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=IMPL_FAILED,
                terminal_reason=impl.terminal_reason,
                branch=impl.branch,
            )

        # The push_branch checkpoint precedes the ticket status move of a run that did not move
        # it at implementation start, so a run whose tenant is disabled during implementation
        # schedules nothing more until the tenant is enabled.
        await self._hold_while_tenant_disabled("push_branch", _running_build(params.build_id))
        if params.issue_key and not work_started:
            await self._apply_work_started(params)

        self._stage = "push_branch"
        while True:
            try:
                outcome = await self._push_branch(params, impl, workflow_id)
                break
            except Exception as exc:  # noqa: BLE001
                if not is_code_defect(exc):
                    raise
                suspension = Suspension(
                    reason=SuspendReason.AWAITING_FIX,
                    resume_on=ResumeOn.NEWER_BUILD,
                    stage="push_branch",
                    parked_build_id=_running_build(params.build_id),
                    detail=str(exc),
                )
                await self._record_suspension(workflow_id, suspension)
                if workflow.patched(_CODE_DEFECT_ALERT_PATCH):
                    await self._terminal_alert(
                        params,
                        workflow_id,
                        reason=SuspendReason.AWAITING_FIX.value,
                        stage="push_branch",
                        detail=str(exc),
                        remedy=code_defect_remedy(str(exc)),
                    )
                parked_from = ""
                if params.issue_key and params.parked_status:
                    park: ParkTaskResult = await workflow.execute_activity(
                        mark_task_parked,
                        ParkTaskRequest(
                            issue_key=params.issue_key,
                            parked_status=params.parked_status,
                        ),
                        start_to_close_timeout=short,
                        retry_policy=retry,
                    )
                    parked_from = park.previous_status
                await self.await_resume(suspension)
                if params.issue_key and parked_from:
                    await workflow.execute_activity(
                        unmark_task_parked,
                        UnparkTaskRequest(
                            issue_key=params.issue_key,
                            target_status=parked_from,
                        ),
                        start_to_close_timeout=short,
                        retry_policy=retry,
                    )
                await self._clear_suspension(workflow_id)

        if outcome.status == BRANCH_READY:
            await self._enter_stage(params, "checks")
            if await self._hold_at_period_budget(params, workflow_id, "checks"):
                return replace(outcome, terminal_reason=HUMAN_ABANDONED)
            outcome = await self._ci_and_repair(params, impl, outcome, workflow_id)
            while outcome.status == CI_FAILED and outcome.terminal_reason != HUMAN_ABANDONED:
                if outcome.terminal_reason in _RUN_LIMIT_NAMES and workflow.patched(
                    _LIMIT_PARK_PATCH
                ):
                    abandon = await self._park_for_limit(params, impl, outcome, workflow_id)
                    if abandon is None:
                        outcome = await self._ci_and_repair(
                            params, impl, outcome, workflow_id, base=self._max_attempt_used + 1
                        )
                        continue
                    await self._persist_abandoned(params, workflow_id)
                    await self._alert_abandoned(params, workflow_id, stage=REPAIR_STAGE)
                    outcome = replace(outcome, terminal_reason=HUMAN_ABANDONED)
                    break
                park_key = self._repair_park_key(params, str(outcome.repair_attempts))
                await self._alert_human_intervention(
                    params, outcome, workflow_id, park_key=park_key
                )
                decision = await self._await_repair_decision(
                    params, outcome, workflow_id, park_key=park_key
                )
                if not decision.retry:
                    await self._abandon_repair(params, workflow_id)
                    outcome = replace(outcome, terminal_reason=HUMAN_ABANDONED)
                    break
                if _patched_at(
                    _RETRY_RESYNC_PATCH, self._max_attempt_used
                ) and not await self._resync_for_retry(params, impl, outcome, workflow_id):
                    outcome = replace(outcome, terminal_reason=HUMAN_ABANDONED)
                    break
                outcome = await self._ci_and_repair(
                    params, impl, outcome, workflow_id, base=self._max_attempt_used + 1
                )
            if outcome.status == CI_PASSED:
                passed = True
                review = params.run_reviews
                while True:
                    if review:
                        await self._enter_stage(params, "review")
                        if await self._hold_at_period_budget(params, workflow_id, "review"):
                            return replace(outcome, terminal_reason=HUMAN_ABANDONED)
                        outcome = await self._review(params, impl, outcome, workflow_id)
                        passed = outcome.status == REVIEW_PASSED
                    if passed and params.run_policy:
                        await self._enter_stage(params, "policy")
                        outcome = await self._policy(params, impl, outcome, workflow_id)
                        if outcome.status == _REDO_REQUESTED:
                            review = params.run_reviews and reruns_review(
                                POLICY, self._redo_invalidated
                            )
                            if not review and await self._hold_at_period_budget(
                                params, workflow_id, POLICY
                            ):
                                return replace(outcome, terminal_reason=HUMAN_ABANDONED)
                            continue
                        passed = outcome.status == POLICY_ALLOWED
                    break
                if passed:
                    await self._enter_stage(params, "promotion")
                    outcome = await self._open_pull_request(
                        params, impl, outcome, workflow_id, title
                    )
                    return await self._promote(params, impl, outcome, workflow_id)
        return outcome

    async def _push_branch(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        sequence_base = impl.claim_version * _SEQUENCE_STRIDE

        if self._sync is None:
            self._sync = await workflow.execute_child_workflow(
                BranchSyncWorkflow.run,
                BranchSyncInput(
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    repo=params.repo,
                    base=params.base,
                    base_sha=self._base_sha,
                    branch=impl.branch,
                    workspace_path=impl.workspace_path,
                    issue_key=params.issue_key,
                    stored_issue=dict(params.stored_issue),
                ),
                id=f"{workflow_id}-sync",
            )
        sync = self._sync
        if sync.status != "synced":
            if workflow.patched(_SYNC_PAUSED_STATE_PATCH):
                await self._persist_abandoned(params, workflow_id)
            await self._terminal_alert(
                params,
                workflow_id,
                reason=sync.terminal_reason or SYNC_PAUSED,
                stage="branch_sync",
                detail=sync.detail or sync.terminal_reason,
                remedy=branch_sync_remedy(
                    sync.terminal_reason or SYNC_PAUSED,
                    issue_key=params.issue_key,
                    branch=impl.branch,
                ),
            )
            return DraftPullRequestOutput(
                execution_id=params.execution_id,
                status=SYNC_PAUSED,
                terminal_reason=sync.terminal_reason,
                branch=impl.branch,
            )

        if self._commit is None:
            commit = await self._commit_unless_held(
                params,
                workflow_id,
                CommitPushRequest(
                    repo=params.repo,
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    base=params.base,
                    commit=self._base_sha,
                    message=params.commit_message,
                    sequence=sequence_base + _COMMIT_OFFSET,
                    file_impact=list(params.file_impact),
                    work_unit=params.work_unit,
                ),
            )
            if commit is None:
                return DraftPullRequestOutput(
                    execution_id=params.execution_id,
                    status=HUMAN_ABANDONED,
                    terminal_reason=HUMAN_ABANDONED,
                    branch=impl.branch,
                )
            self._commit = commit
        commit = self._commit

        return DraftPullRequestOutput(
            execution_id=params.execution_id,
            status=BRANCH_READY,
            terminal_reason=impl.terminal_reason,
            branch=commit.branch,
        )

    async def _prepare_dependencies(
        self, params: DraftPullRequestInput, workflow_id: str, request: CommitPushRequest
    ) -> bool:
        """Regenerate the lockfiles and scan the dependencies of the change about to be committed.

        Returns False when a park the step raised is rejected.
        """
        step: DependencyStepResult = await workflow.execute_activity(
            prepare_dependencies,
            DependencyStepRequest(
                repo=request.repo,
                task_id=request.task_id,
                execution_id=request.execution_id,
                base=request.base,
                commit=request.commit,
                base_ref=self._base_sha,
            ),
            start_to_close_timeout=_DEPENDENCY_STEP_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        self._regenerated_lockfiles = sorted(set(self._regenerated_lockfiles) | set(step.lockfiles))
        parks = []
        if step.lock_failed:
            parks.append(
                (
                    _LOCKFILE_GATE,
                    step.lock_detail,
                    lockfile_failed_remedy(
                        params.issue_key, _LOCKFILE_GATE, manifests=step.dependency_files
                    ),
                )
            )
        if step.blocking_count:
            parks.append(
                (
                    _DEPENDENCY_SCAN_GATE,
                    "\n".join(step.blocking),
                    gate_decision_remedy(
                        params.issue_key, _DEPENDENCY_SCAN_GATE, subject="the blocking findings"
                    ),
                )
            )
        for gate, detail, remedy in parks:
            decision = await self._park_for_gate_decision(
                params,
                workflow_id,
                gate=gate,
                stage=_COMMIT_STAGE,
                detail=detail,
                parked_build_id=_running_build(params.build_id),
                remedy=remedy,
            )
            if decision.redo:
                return await self._prepare_dependencies(params, workflow_id, request)
            if not decision.approved:
                return False
        return True

    async def _commit_unless_held(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        request: CommitPushRequest,
    ) -> CommitPushResult | None:
        """Commit and push, parking while another active work unit holds a changed file or while a
        changed workflow file awaits approval.

        Returns None when a park is rejected, after the run is recorded as abandoned.
        """
        gated = _patched_at(_COMMIT_GATES_PATCH, request.sequence)
        if gated and not await self._prepare_dependencies(params, workflow_id, request):
            await self._persist_abandoned(params, workflow_id)
            await self._alert_abandoned(params, workflow_id, stage=_COMMIT_STAGE)
            return None
        reporting = workflow.patched(_FILE_IMPACT_REPORT_PATCH)
        request = replace(request, check_claims=reporting, guard_workflow_files=gated)
        while True:
            result: CommitPushResult = await workflow.execute_activity(
                commit_and_push,
                request,
                start_to_close_timeout=_COMMIT_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            park = _commit_park(params.issue_key, result)
            if park is None:
                break
            gate, detail, remedy = park
            decision = await self._park_for_gate_decision(
                params,
                workflow_id,
                gate=gate,
                stage=_COMMIT_STAGE,
                detail=detail,
                parked_build_id=_running_build(params.build_id),
                remedy=remedy,
            )
            if decision.redo:
                continue
            if not decision.approved:
                await self._persist_abandoned(params, workflow_id)
                await self._alert_abandoned(params, workflow_id, stage=_COMMIT_STAGE)
                return None
            if gate == _WORKFLOW_FILES_GATE:
                request = replace(request, workflow_files_approved=True)
        if reporting and result.excluded_paths:
            self._outside_file_impact = sorted(
                set(self._outside_file_impact) | set(result.excluded_paths)
            )
            await self._audit(
                AuditEvent(
                    event_id=(
                        f"{params.execution_id}:FILES_OUTSIDE_FILE_IMPACT:{request.sequence}"
                    ),
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="FILES_OUTSIDE_FILE_IMPACT",
                    stage=_COMMIT_STAGE,
                    workflow_id=workflow_id,
                    artifact_hashes={"files": ",".join(result.excluded_paths)},
                )
            )
        return result

    def _testing_evidence(self, params: DraftPullRequestInput) -> str:
        return compose_testing_evidence(
            reviewed=params.run_reviews,
            policy_evaluated=params.run_policy,
            checks_command=self._checks_command,
            checks_ran=self._checks_ran,
        )

    def _post_repair_sequence_base(
        self, params: DraftPullRequestInput, impl: ImplementationOutput
    ) -> int:
        """The first sequence that clears every repair commit this run could have made.

        The gate admits a sequence only when it exceeds the one before it, so each stage has
        to outrank the stages that already ran. Repair commits occupy
        ``_REPAIR_BASE_OFFSET + _REPAIR_STRIDE * attempt`` and all of them land before the pull
        request opens, so opening the PR and promoting it both start from here.
        """
        attempts = max(params.max_repair_attempts, self._max_attempt_used)
        return (
            impl.claim_version * _SEQUENCE_STRIDE + _CI_TRIGGER_OFFSET + _REPAIR_STRIDE * attempts
        )

    async def _open_pull_request(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        title: str,
    ) -> DraftPullRequestOutput:
        commit = self._commit
        commit_branch = commit.branch if commit else outcome.branch

        body = params.body or compose_pull_request_body(
            commit.pr_template if commit else "",
            PullRequestNarrative(
                issue_key=declared_issue_key(params.stored_issue.get("labels") or ())
                or params.issue_key,
                execution_id=params.execution_id,
                summary=impl.summary or params.task,
                description=params.task_description,
                testing=self._testing_evidence(params),
                outside_file_impact=tuple(self._outside_file_impact),
                regenerated_lockfiles=tuple(self._regenerated_lockfiles),
            ),
        )
        self._pr_body = body
        if self._pr is None:
            self._pr = await workflow.execute_child_workflow(
                PullRequestWorkflow.run,
                PullRequestInput(
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    repo=params.repo,
                    base=params.base,
                    branch=commit_branch,
                    title=title,
                    body=body,
                    issue_key=params.issue_key,
                    base_sha=self._base_sha,
                    sequence=self._post_repair_sequence_base(params, impl),
                ),
                id=f"{workflow_id}-pr",
            )
        pr = self._pr

        return replace(
            outcome,
            status=DRAFT_PR_OPEN,
            branch=commit_branch,
            pr_number=pr.number,
            pr_url=pr.url,
            linkback=pr.linkback,
        )

    async def _ci_and_repair(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        base: int = 0,
    ) -> DraftPullRequestOutput:
        result = await self._run_ci(params, impl, outcome, workflow_id, attempt=base)
        repairs = base
        limit = base + params.max_repair_attempts
        budget_reason = ""
        flaky_reran = False
        while result.status == CI_FAILED and repairs < limit:
            if params.run_test_triage:
                action = await self._triage_ci_failure(params, impl, result, workflow_id)
                if action == "rerun" and not flaky_reran:
                    flaky_reran = True
                    result = await self._run_ci(params, impl, result, workflow_id, attempt=repairs)
                    continue
                if action in ("escalate", "rerun"):
                    break
            attempt = repairs + 1
            repair = await self._repair(params, impl, result, workflow_id, attempt)
            if repair is None:
                break
            if repair.terminal_reason == HUMAN_ABANDONED:
                self._max_attempt_used = max(self._max_attempt_used, repairs)
                return replace(result, repair_attempts=repairs, terminal_reason=HUMAN_ABANDONED)
            limits = await self._run_limits(params)
            budget_reason = self._budget_breach(limits, impl) or _model_budget_reason(
                repair.terminal_reason
            )
            if not repair.applied:
                break
            repairs = attempt
            flaky_reran = False
            result = await self._run_ci(params, impl, result, workflow_id, attempt=repairs)
            if budget_reason:
                break

        self._max_attempt_used = max(self._max_attempt_used, repairs)
        self._repairs_exhausted = repairs >= limit
        if budget_reason:
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:REPAIR_BUDGET_EXCEEDED:{repairs}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REPAIR_BUDGET_EXCEEDED",
                    stage="repair",
                    new_state=REPAIRING,
                    workflow_id=workflow_id,
                    reason=budget_reason,
                )
            )
            if result.status == CI_PASSED:
                return replace(result, repair_attempts=repairs)
            return replace(result, repair_attempts=repairs, terminal_reason=budget_reason)
        if result.status == CI_FAILED:
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:REPAIR_EXHAUSTED:{repairs}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REPAIR_EXHAUSTED",
                    stage="repair",
                    new_state=REPAIRING,
                    workflow_id=workflow_id,
                    reason=str(repairs),
                )
            )
        return replace(result, repair_attempts=repairs)

    async def _run_limits(self, params: DraftPullRequestInput) -> RunLimits:
        """Return the run's limits and record its usage, both read from the tenant broker by the
        workflow worker. Without an answer the run keeps the limits it started with and the usage
        its activities report.

        The first answer's limits before grants are pinned, and every later read sends them, so
        the broker applies the grants to them rather than to its current settings. A change of
        the platform settings leaves a started run's limits as they were.
        """
        started = RunLimits(
            max_cost_usd=params.max_cost_usd,
            max_llm_calls=params.max_llm_calls,
            max_tokens=params.max_tokens,
        )
        if not workflow.patched(_LIMIT_GRANTS_PATCH):
            return started
        try:
            budget: RunBudget = await workflow.execute_local_activity(
                read_run_budget,
                RunBudgetRequest(execution_id=params.execution_id, configured=self._pinned_limits),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError, ApplicationError, TemporalTimeoutError:
            # A local activity's own failure reaches the workflow unwrapped.
            return started
        if self._pins_limits and self._pinned_limits is None:
            self._pinned_limits = budget.configured
        self._platform_usage = budget.usage
        self._effective_limits = budget.limits
        return budget.limits

    def _usage(self, impl: ImplementationOutput) -> RunUsage:
        """The run's usage, the larger of what LiteLLM recorded for its key and what its activities
        report, since LiteLLM records spend in batches."""
        reported = RunUsage(
            cost_usd=impl.cost + self._repair_cost,
            llm_calls=impl.llm_calls + self._repair_llm_calls,
            tokens=impl.tokens + self._repair_tokens,
            cache_read_tokens=impl.cache_read_tokens + self._repair_cache_read_tokens,
        )
        recorded = self._platform_usage
        if recorded is None:
            return reported
        tokens = max(reported, recorded, key=_billable_tokens)
        return RunUsage(
            cost_usd=max(reported.cost_usd, recorded.cost_usd),
            llm_calls=max(reported.llm_calls, recorded.llm_calls),
            tokens=tokens.tokens,
            cache_read_tokens=tokens.cache_read_tokens,
        )

    def _budget_breach(self, limits: RunLimits, impl: ImplementationOutput) -> str:
        usage = self._usage(impl)
        if usage.llm_calls > limits.max_llm_calls:
            return LLM_CALLS_EXCEEDED
        if _billable_tokens(usage) > limits.max_tokens:
            return MAX_TOKENS_EXCEEDED
        if usage.cost_usd > limits.max_cost_usd:
            return COST_BUDGET_EXCEEDED
        return ""

    async def _terminal_alert(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        reason: str,
        stage: str,
        detail: str = "",
        remedy: Remedy,
        park_key: str = "",
        limit_usage: float | None = None,
        thread_ts: str = "",
    ) -> str:
        """Alert the operators and audit the alert. Returns the remedy as the alert rendered it."""
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        request = AlertHumanInterventionRequest(
            task_id=params.task_id,
            execution_id=params.execution_id,
            workflow_id=workflow_id,
            repo=params.repo,
            issue_key=params.issue_key,
            reason=reason,
            stage=stage,
            detail=detail,
            remedy=remedy,
            park_key=park_key,
            limit_usage=limit_usage,
            thread_ts=thread_ts,
        )
        alert: AlertHumanInterventionResult = await workflow.execute_activity(
            alert_human_intervention,
            request,
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        if park_key:
            self._track_park_posts(request, alert)
        self._alert_seq += 1
        await self._audit(
            AuditEvent(
                event_id=(
                    f"{params.execution_id}:HUMAN_INTERVENTION_ALERTED:{stage}:{self._alert_seq}"
                ),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="HUMAN_INTERVENTION_ALERTED",
                stage=stage,
                workflow_id=workflow_id,
                reason=reason,
                remedy=alert.remedy or None,
                alert_channels=list(alert.channels),
            )
        )
        await workflow.execute_activity(
            reset_task_coordination,
            ResetCoordinationRequest(
                task_id=params.task_id,
                work_unit=params.work_unit,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        return alert.remedy

    async def _alert_human_intervention(
        self,
        params: DraftPullRequestInput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        *,
        park_key: str = "",
    ) -> None:
        failure_summary = self._checks_output
        reason = "repair_exhausted" if self._repairs_exhausted else "repair_stopped"
        if outcome.terminal_reason in (
            COST_BUDGET_EXCEEDED,
            MAX_TOKENS_EXCEEDED,
            LLM_CALLS_EXCEEDED,
            *MODEL_BUDGET_REASONS,
        ):
            reason = outcome.terminal_reason
        await self._terminal_alert(
            params,
            workflow_id,
            reason=reason,
            stage="repair",
            detail=failure_summary,
            remedy=repair_remedy(
                reason, issue_key=params.issue_key, execution_id=params.execution_id
            ),
            park_key=park_key,
        )

    async def _abandon_repair(self, params: DraftPullRequestInput, workflow_id: str) -> None:
        await self._persist_abandoned(params, workflow_id)
        await self._alert_abandoned(params, workflow_id, stage=REPAIR_STAGE)

    async def _resync_for_retry(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> bool:
        """Bring the branch onto the current base before a retried repair runs the checks again.

        A moved base is merged into the branch and committed in the repair slot the retry leaves
        free, and every later commit and scan reads the new base. A conflict parks for Retry
        repair, which syncs again, or Abandon. Returns False when the run ends abandoned.
        """
        while True:
            self._resyncs += 1
            result: ResyncResult = await workflow.execute_activity(
                resync_branch,
                ResyncRequest(
                    repo=params.repo,
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    base=params.base,
                    commit=self._head_sha,
                ),
                start_to_close_timeout=_RESYNC_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if result.status == RESYNC_CURRENT:
                return True
            if result.status == RESYNC_MERGED:
                self._base_sha = result.base_head
                sequence = _repair_sequence(impl, self._max_attempt_used + 1)
                commit = await self._commit_unless_held(
                    params,
                    workflow_id,
                    CommitPushRequest(
                        repo=params.repo,
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        base=params.base,
                        commit=result.base_head,
                        message=params.commit_message,
                        sequence=sequence,
                        file_impact=list(params.file_impact),
                        work_unit=params.work_unit,
                    ),
                )
                if commit is None:
                    return False
                self._commit = commit
                await self._audit(
                    AuditEvent(
                        event_id=f"{params.execution_id}:BRANCH_RESYNCED:{self._resyncs}",
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        event_type="BRANCH_RESYNCED",
                        stage=REPAIR_STAGE,
                        workflow_id=workflow_id,
                        reason=f"agent branch brought onto {result.base_head}",
                    )
                )
                return True
            park_key = self._repair_park_key(params, f"resync-{self._resyncs}")
            await self._terminal_alert(
                params,
                workflow_id,
                reason="resync_conflict",
                stage=REPAIR_STAGE,
                detail="\n".join(result.conflicts),
                remedy=resync_conflict_remedy(params.issue_key),
                park_key=park_key,
            )
            decision = await self._await_repair_decision(
                params, outcome, workflow_id, park_key=park_key
            )
            if not decision.retry:
                await self._abandon_repair(params, workflow_id)
                return False

    def _repair_park_key(self, params: DraftPullRequestInput, subject: str) -> str:
        park_key = self._next_park_key(params.execution_id, REPAIR_STAGE, subject)
        self._repair_decision = None
        self._announce_park(self._repair_suspension(params, park_key))
        return park_key

    def _repair_suspension(self, params: DraftPullRequestInput, park_key: str) -> Suspension:
        return Suspension(
            reason=SuspendReason.AWAITING_HUMAN,
            resume_on=ResumeOn.HUMAN_APPROVAL,
            stage=REPAIR_STAGE,
            parked_build_id=_running_build(params.build_id),
            park_key=park_key,
        )

    async def _await_repair_decision(
        self,
        params: DraftPullRequestInput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        *,
        park_key: str = "",
    ) -> _RepairDecision:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        commit_sha = self._head_sha
        attempts = outcome.repair_attempts
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        requested_id = _intervention_event_id(
            params, "HUMAN_INTERVENTION_REQUESTED", park_key, str(attempts)
        )
        await self._audit(
            AuditEvent(
                event_id=requested_id,
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="HUMAN_INTERVENTION_REQUESTED",
                stage="repair",
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                reason=str(attempts),
            )
        )
        if not self._park_keys:
            self._repair_decision = None
        tracked = await self._await_park_decision(
            self._repair_suspension(params, park_key),
            until=(lambda: self._repair_decision is not None) if park_key else None,
        )
        decision = self._repair_decision or _RepairDecision(retry=False)
        self._repair_decision = None
        if tracked:
            await self._settle_park_posts(decision.label, decision.actor)
        decided_id = _intervention_event_id(
            params, "HUMAN_INTERVENTION_DECISION", park_key, str(attempts)
        )
        await self._audit(
            AuditEvent(
                event_id=decided_id,
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="HUMAN_INTERVENTION_DECISION",
                stage="repair",
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                decision=decision.label,
                reason=decision.actor,
                actor_type=decision.actor_type if park_key else None,
                actor_id=(decision.actor or None) if park_key else None,
                correlation_ids=_decision_correlation_ids(park_key, decision.basis),
            )
        )
        return decision

    async def _park_for_gate_decision(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        gate: str,
        stage: str,
        detail: str = "",
        parked_build_id: str = "",
        remedy: Remedy,
    ) -> _GateDecision:
        """Park for a gate decision and return it. A Redo reruns the caller's stage.

        The Redo branch is guarded per park at the decision, not where the park opens, so a park
        that opened before the branch existed still accepts a Redo once its run moves here.
        """
        park_key = self._next_park_key(params.execution_id, stage, gate)
        ordinal = _park_ordinal(park_key)
        park_build = _running_build(parked_build_id)
        suspension = Suspension(
            reason=SuspendReason.AWAITING_HUMAN,
            resume_on=ResumeOn.HUMAN_APPROVAL,
            stage=stage,
            parked_build_id=park_build,
            park_key=park_key,
        )
        self._gate_decision = None
        self._announce_park(suspension)
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        commit_sha = self._head_sha
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        self._redo_offered = False
        self._park_refreshes = 0
        if park_key and _patched_at(_REDO_DECISION_PATCH, f"open-{ordinal}"):
            self._redo_offered = await self._offer_redo(params.execution_id, park_build)
            if self._redo_offered:
                remedy = with_redo(remedy)
        rendered_remedy = await self._terminal_alert(
            params,
            workflow_id,
            reason=f"gate_paused:{gate}",
            stage=stage,
            detail=detail,
            remedy=remedy,
            park_key=park_key,
        )
        await self._audit(
            AuditEvent(
                event_id=_intervention_event_id(
                    params, "HUMAN_INTERVENTION_REQUESTED", park_key, f"{stage}:{gate}"
                ),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="HUMAN_INTERVENTION_REQUESTED",
                stage=stage,
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                reason=gate,
                remedy=rendered_remedy or None,
            )
        )
        if not self._park_keys:
            self._gate_decision = None
        tracked = await self._await_park_decision(
            suspension,
            until=(lambda: self._gate_decision is not None) if park_key else None,
        )
        decision = self._gate_decision or _GateDecision(gate=gate, approved=False)
        self._gate_decision = None
        if decision.redo and not _patched_at(_REDO_DECISION_PATCH, f"decide-{ordinal}"):
            decision = replace(decision, redo=False)
        refusal = ""
        if decision.redo:
            refusal = await self._adopt_redo(
                params, workflow_id, park_key=park_key, park_build=park_build, stage=stage
            )
        if decision.approved and park_key and _patched_at(_REDO_DECISION_PATCH, f"admit-{ordinal}"):
            refusal = await self._admit_approval(params.execution_id, park_build, stage)
            if refusal:
                decision = replace(decision, approved=False, refused=True)
        if tracked:
            await self._settle_park_posts(decision.label, decision.actor)
        await self._audit(
            AuditEvent(
                event_id=_intervention_event_id(
                    params, "HUMAN_INTERVENTION_DECISION", park_key, f"{stage}:{gate}"
                ),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="HUMAN_INTERVENTION_DECISION",
                stage=stage,
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                decision=decision.label,
                reason=decision.actor,
                actor_type=decision.actor_type if park_key else None,
                actor_id=(decision.actor or None) if park_key else None,
                correlation_ids=_decision_correlation_ids(park_key, decision.basis),
            )
        )
        if refusal:
            return await self._park_for_gate_decision(
                params,
                workflow_id,
                gate=gate,
                stage=stage,
                detail=detail if detail.startswith(refusal) else f"{refusal}\n\n{detail}",
                parked_build_id=parked_build_id,
                remedy=with_redo(remedy),
            )
        return decision

    async def _admit_approval(self, execution_id: str, park_build: str, stage: str) -> str:
        result: AdmitApprovalResult = await workflow.execute_activity(
            admit_approval,
            AdmitApprovalRequest(
                execution_id=execution_id,
                park_build_id=park_build or self._start_build,
                park_stage=stage,
                pin_epoch=self._pin_epoch,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return result.refusal

    async def _offer_redo(self, execution_id: str, park_build: str) -> bool:
        try:
            offer: RedoOffer = await workflow.execute_activity(
                redo_offer,
                RedoOfferRequest(
                    execution_id=execution_id, park_build_id=park_build, pin_epoch=self._pin_epoch
                ),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError:
            workflow.logger.warning("whether the park offers Redo could not be read")
            return False
        return offer.offered

    async def _before_park_refresh(self) -> None:
        """Offer Redo on the fresh buttons of a gate park once the platform has moved on.

        Each refresh takes its own patch point, so a park refreshed before the Redo branch
        existed still offers Redo at a refresh made after its run moves here.
        """
        suspension, alert = self._suspension, self._park_alert
        if (
            alert is None
            or suspension is None
            or not suspension.park_key
            or suspension.reason != SuspendReason.AWAITING_HUMAN
            or suspension.stage == REPAIR_STAGE
        ):
            return
        self._park_refreshes += 1
        point = f"refresh-{_park_ordinal(suspension.park_key)}-{self._park_refreshes}"
        if not _patched_at(_REDO_DECISION_PATCH, point):
            return
        self._redo_offered = await self._offer_redo(
            alert.execution_id, suspension.parked_build_id or self._start_build
        )
        if self._redo_offered:
            self._park_alert = replace(alert, remedy=with_redo(alert.remedy))

    async def _adopt_redo(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        park_key: str,
        park_build: str,
        stage: str,
    ) -> str:
        """Pin the tenant's active bundle for the rerun, and read what the release invalidates.

        It runs before any other activity of the decision, because those read the run's pin.
        Returns why nothing was adopted, in which case the run parks again, or empty.
        """
        refusable = _patched_at(_IMAGE_REDO_PATCH, f"adopt-{_park_ordinal(park_key)}")
        adopted: AdoptRedoResult = await workflow.execute_activity(
            adopt_redo,
            AdoptRedoRequest(
                execution_id=params.execution_id,
                park_build_id=park_build or self._start_build,
                park_stage=stage,
                pin_epoch=self._pin_epoch,
                task_id=params.task_id,
                workflow_id=workflow_id,
                park_key=park_key,
            ),
            start_to_close_timeout=_ADOPT_REDO_TIMEOUT if refusable else timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        if refusable and adopted.refusal:
            return adopted.refusal
        self._redos += 1
        self._redo_invalidated = frozenset(adopted.invalidated)
        self._pin_epoch = max(self._pin_epoch, adopted.pin_epoch)
        return ""

    def _redo_suffix(self) -> str:
        """Set apart the audit events of a stage a Redo reruns from the first run's events."""
        return f":redo-{self._redos}" if self._redos else ""

    def _model_path_parks_enabled(self) -> bool:
        return workflow.patched(_MODEL_PATH_PARK_PATCH)

    def _stage_model_path_parks_enabled(self) -> bool:
        return workflow.patched(_STAGE_MODEL_PATH_PARK_PATCH)

    async def _park_or_raise_on_model_path(
        self, params: DraftPullRequestInput, workflow_id: str, stage: str, error: FailureError
    ) -> None:
        """Park the run on a ModelUnavailable failure of the stage, and re-raise any other."""
        hop = model_unavailable_hop(error)
        if hop is None or not self._stage_model_path_parks_enabled():
            raise error
        await self._park_for_model_path(params, workflow_id, stage=stage, hop=hop, error=error)

    async def _implementation_child(
        self, params: DraftPullRequestInput, workflow_id: str, impl_input: ImplementationInput
    ) -> tuple[ImplementationOutput, str]:
        """Run the implementation child, and rerun it under a new ID after a model path park.

        The first child keeps the ID earlier histories recorded. A failed child leaves the work
        unit claimed by this run, so the claim is released before the rerun claims it again.
        """
        reruns = 0
        while True:
            child_id = f"{workflow_id}-impl-{reruns}" if reruns else f"{workflow_id}-impl"
            try:
                impl: ImplementationOutput = await workflow.execute_child_workflow(
                    ImplementationWorkflow.run, impl_input, id=child_id
                )
                return impl, child_id
            except FailureError as exc:
                await self._park_or_raise_on_model_path(params, workflow_id, "implementation", exc)
            if params.work_unit:
                await workflow.execute_activity(
                    finalize_work_claim,
                    FinalizeClaimRequest(
                        task_id=params.task_id,
                        work_unit=params.work_unit,
                        owner_workflow_id=workflow_id,
                        completed=False,
                    ),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            reruns += 1

    async def _park_for_model_path(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        stage: str,
        hop: str,
        error: FailureError,
    ) -> None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        reason = SuspendReason.MODEL_UNAVAILABLE.value
        park_key = self._next_park_key(
            params.execution_id, stage, reason
        ) or self._numbered_park_key(params.execution_id, stage, reason)
        failure = model_unavailable_failure(error)
        summary = _summary_of(failure) if failure is not None else _failure_summary(error)
        commit_sha = self._head_sha
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        suspension = Suspension(
            reason=SuspendReason.MODEL_UNAVAILABLE,
            resume_on=ResumeOn.MODEL_RESTORED,
            stage=stage,
            parked_build_id=_running_build(params.build_id),
            detail=hop,
            park_key=park_key,
        )
        await self._record_suspension(workflow_id, suspension)
        rendered_remedy = await self._terminal_alert(
            params,
            workflow_id,
            reason=reason,
            stage=stage,
            detail=summary,
            remedy=model_unavailable_park_remedy(params.issue_key, hop),
        )
        await self._audit(
            AuditEvent(
                event_id=park_event_id(park_key, "MODEL_PATH_PARKED"),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="MODEL_PATH_PARKED",
                stage=stage,
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                reason=summary,
                remedy=rendered_remedy or None,
            )
        )
        self._model_path_resume = None
        await self.await_resume(suspension, until=lambda: self._model_path_resume is not None)
        resumed = self._model_path_resume
        self._model_path_resume = None
        await self._clear_suspension(workflow_id)
        await self._audit(
            AuditEvent(
                event_id=park_event_id(park_key, "MODEL_PATH_RESUMED"),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="MODEL_PATH_RESUMED",
                stage=stage,
                workflow_id=workflow_id,
                decision=_RESUME_DECISION,
                reason=hop,
                actor_type=resumed.actor_type if resumed else None,
                actor_id=(resumed.actor or None) if resumed else None,
                correlation_ids={PARK_KEY: park_key},
            )
        )

    async def _apply_work_started(self, params: DraftPullRequestInput) -> None:
        """Move the ticket to the tenant's in-progress status."""
        await workflow.execute_activity(
            apply_task_status,
            ApplyStatusRequest(
                issue_key=params.issue_key,
                stage="work_started",
                execution_id=params.execution_id,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _persist_plan_rejected(self, params: DraftPullRequestInput, workflow_id: str) -> None:
        """Settle the execution as CANCELLED, so the orphan reaper does not reclaim it again."""
        if workflow.patched(_PLAN_REJECTED_PERSIST_PATCH):
            await self._persist_abandoned(params, workflow_id)

    async def _alert_abandoned(
        self, params: DraftPullRequestInput, workflow_id: str, *, stage: str
    ) -> None:
        """Post a Restart run alert, because abandoning settles the park post without buttons."""
        if workflow.patched(_ABANDONED_RESTART_ALERT_PATCH):
            await self._terminal_alert(
                params,
                workflow_id,
                reason=HUMAN_ABANDONED,
                stage=stage,
                remedy=abandoned_remedy(params.issue_key),
            )

    async def _persist_blocked(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        reason: str,
        stage: str,
        prev_state: str,
    ) -> None:
        """Settle a run a review or the policy blocked as FAILED, with the block as its reason.

        Without the state the execution stays at its stage, and the orphan reaper reclaims it as
        CANCELLED once the workflow has ended.
        """
        if not workflow.patched(_BLOCKED_STATE_PATCH):
            return
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=FAILED,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=self._head_sha or None,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:RUN_BLOCKED{self._redo_suffix()}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="RUN_BLOCKED",
                stage=stage,
                prev_state=prev_state,
                new_state=FAILED,
                workflow_id=workflow_id,
                reason=reason,
            )
        )

    async def _persist_abandoned(self, params: DraftPullRequestInput, workflow_id: str) -> None:
        commit_sha = self._head_sha
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=CANCELLED,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    def _limit_used(self, impl: ImplementationOutput, reason: str) -> float | None:
        usage = self._usage(impl)
        if reason in (COST_BUDGET_EXCEEDED, RUN_MODEL_BUDGET_EXCEEDED):
            return usage.cost_usd
        if reason == MAX_TOKENS_EXCEEDED:
            return float(_billable_tokens(usage))
        if reason == LLM_CALLS_EXCEEDED:
            return float(usage.llm_calls)
        return None

    def _limit_usage(self, limits: RunLimits, impl: ImplementationOutput, reason: str) -> str:
        usage = self._usage(impl)
        if reason == COST_BUDGET_EXCEEDED:
            return f"{usage.cost_usd:g} of {limits.max_cost_usd:g} USD"
        if reason == MAX_TOKENS_EXCEEDED:
            return f"{_billable_tokens(usage)} of {limits.max_tokens} billable tokens"
        if reason == LLM_CALLS_EXCEEDED:
            return f"{usage.llm_calls} of {limits.max_llm_calls} LLM calls"
        return "the LiteLLM budget refused the model call"

    async def _park_for_limit(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> _RepairDecision | None:
        """Park the run at a reached limit until a grant resumes it or the tenant abandons it.

        Returns the Abandon decision, or None when the ``resume_limit_park`` update naming this
        park's key resumed it. A denied request leaves the run parked.
        """
        reason = outcome.terminal_reason
        park_key = self._limit_park_key(params, REPAIR_STAGE, _RUN_LIMIT_NAMES[reason])
        usage = self._limit_usage(await self._run_limits(params), impl, reason)
        return await self._park_at_limit(
            params,
            workflow_id,
            reason=reason,
            stage=REPAIR_STAGE,
            park_key=park_key,
            usage=usage,
            used=self._limit_used(impl, reason),
        )

    async def _park_for_implementation_limit(
        self, params: DraftPullRequestInput, impl: ImplementationOutput, workflow_id: str
    ) -> bool:
        """Park a finished implementation that crossed a run limit, and return whether it ended.

        A grant resumes the run with the agent's finished work, so the agent does not run again.
        """
        stage = "implementation"
        reason = impl.terminal_reason
        decision = await self._park_at_limit(
            params,
            workflow_id,
            reason=reason,
            stage=stage,
            park_key=self._limit_park_key(params, stage, _RUN_LIMIT_NAMES[reason]),
            usage=self._limit_usage(await self._run_limits(params), impl, reason),
            used=self._limit_used(impl, reason),
        )
        if decision is None:
            return False
        await self._persist_abandoned(params, workflow_id)
        await self._alert_abandoned(params, workflow_id, stage=stage)
        return True

    def _limit_park_key(self, params: DraftPullRequestInput, stage: str, limit_name: str) -> str:
        return self._next_park_key(
            params.execution_id, stage, limit_name
        ) or self._numbered_park_key(params.execution_id, stage, limit_name)

    async def _hold_at_period_budget(
        self, params: DraftPullRequestInput, workflow_id: str, stage: str
    ) -> bool:
        """Return whether the tenant abandoned the run while it was parked at the period budget."""
        if not workflow.patched(_PERIOD_BUDGET_PARK_PATCH):
            return False
        reason = TENANT_MODEL_BUDGET_EXCEEDED
        while True:
            try:
                budget = await workflow.execute_activity(
                    read_tenant_budget,
                    TenantBudgetRequest(execution_id=params.execution_id),
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError:
                # The stage starts, and the LiteLLM team budget still refuses a model call over it.
                return False
            if not budget.spent:
                return False
            park_key = self._limit_park_key(params, stage, _RUN_LIMIT_NAMES[reason])
            decision = await self._park_at_limit(
                params,
                workflow_id,
                reason=reason,
                stage=stage,
                park_key=park_key,
                usage=f"{budget.usage} this period",
                used=None,
                thread=await self._period_alert_thread(params),
            )
            if decision is not None:
                await self._persist_abandoned(params, workflow_id)
                await self._alert_abandoned(params, workflow_id, stage=stage)
                return True

    async def _period_alert_thread(self, params: DraftPullRequestInput) -> PeriodAlertThread | None:
        if not workflow.patched(_PERIOD_BUDGET_THREAD_PATCH):
            return None
        try:
            return await workflow.execute_activity(
                period_alert_thread,
                TenantBudgetRequest(execution_id=params.execution_id),
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
        except ActivityError:
            return PeriodAlertThread(reason="the period alert post was not read")

    async def _park_at_limit(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        *,
        reason: str,
        stage: str,
        park_key: str,
        usage: str,
        used: float | None,
        thread: PeriodAlertThread | None = None,
    ) -> _RepairDecision | None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        limit_name = _RUN_LIMIT_NAMES[reason]
        commit_sha = self._head_sha
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        suspension = Suspension(
            reason=SuspendReason.LIMIT_REACHED,
            resume_on=ResumeOn.LIMIT_GRANTED,
            stage=stage,
            parked_build_id=_running_build(params.build_id),
            detail=limit_name,
            park_key=park_key,
        )
        self._repair_decision = None
        self._announce_park(suspension)
        await self._record_suspension(workflow_id, suspension)
        rendered_remedy = await self._terminal_alert(
            params,
            workflow_id,
            reason=reason,
            stage=stage,
            detail=f"Limit: {limit_name}\nUsage: {usage}",
            remedy=repair_remedy(
                reason, issue_key=params.issue_key, execution_id=params.execution_id
            ),
            park_key=park_key,
            limit_usage=used,
            thread_ts=thread.ts if thread else "",
        )
        await self._audit(
            AuditEvent(
                event_id=park_event_id(park_key, "LIMIT_PARKED"),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="LIMIT_PARKED",
                stage=stage,
                new_state=AWAITING_HUMAN,
                workflow_id=workflow_id,
                reason=limit_name,
                remedy=rendered_remedy or None,
                correlation_ids={PARK_KEY: park_key, **_thread_ids(thread)},
            )
        )
        self._limit_resume = None
        if not self._park_keys:
            self._repair_decision = None
        tracked = await self._await_park_decision(
            suspension,
            until=lambda: self._limit_resume is not None or self._repair_decision is not None,
        )
        resumed, decision = self._limit_resume, self._repair_decision
        self._limit_resume = None
        self._repair_decision = None
        if tracked:
            if resumed:
                settled = (
                    PostState.PERIOD_RESET
                    if resumed.actor_type == PostState.PERIOD_RESET
                    else PostState.GRANTED
                )
                await self._settle_park_posts(settled, resumed.actor)
            elif decision is not None:
                await self._settle_park_posts(decision.label, decision.actor)
        await self._clear_suspension(workflow_id)
        actor = resumed or decision
        await self._audit(
            AuditEvent(
                event_id=park_event_id(park_key, "LIMIT_PARK_DECISION"),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="LIMIT_PARK_DECISION",
                stage=stage,
                workflow_id=workflow_id,
                decision=_RESUME_DECISION if resumed else HUMAN_ABANDONED,
                reason=limit_name,
                actor_type=actor.actor_type if actor else None,
                actor_id=(actor.actor or None) if actor else None,
                correlation_ids={PARK_KEY: park_key},
            )
        )
        return None if resumed else decision

    async def _triage_ci_failure(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> str:
        retry = RetryPolicy(maximum_attempts=3)
        model_timeout = timedelta(minutes=10)
        commit_sha = self._head_sha

        triage: TriageResult = await workflow.execute_activity(
            classify_test_failures,
            ClassifyTestFailuresRequest(
                task_id=params.task_id,
                execution_id=params.execution_id,
                repo=params.repo,
                ref=commit_sha,
                repo_root=impl.workspace_path,
            ),
            start_to_close_timeout=model_timeout,
            retry_policy=retry,
        )
        if not triage.enabled:
            return ""
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:TEST_TRIAGE:{params.build_id}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="TEST_TRIAGE",
                stage="repair",
                new_state=REPAIRING,
                workflow_id=workflow_id,
                decision=triage.action,
                reason=triage.summary,
            )
        )
        return triage.action

    async def _repair(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        attempt: int,
    ) -> ApplyCIRepairResult | None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        commit_sha = self._head_sha

        async def persist_repairing() -> None:
            await workflow.execute_activity(
                persist_execution_state,
                ExecutionState(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    state=REPAIRING,
                    workflow_id=workflow_id,
                    repository=params.repo or None,
                    repository_sha=commit_sha or None,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )

        await persist_repairing()
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:REPAIR_STARTED:{attempt}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="REPAIR_STARTED",
                stage="repair",
                new_state=REPAIRING,
                workflow_id=workflow_id,
                reason=str(attempt),
                decision=params.build_id,
            )
        )

        while True:
            try:
                plan: AnalyzeCIFailureResult = await workflow.execute_activity(
                    analyze_ci_failure,
                    AnalyzeCIFailureRequest(failure_summary=self._checks_output, repo=params.repo),
                    start_to_close_timeout=short,
                    retry_policy=retry,
                )
                if not plan.actionable:
                    return None

                repair: ApplyCIRepairResult = await workflow.execute_activity(
                    apply_ci_repair,
                    ApplyCIRepairRequest(
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        repo=params.repo,
                        base=params.base,
                        commit=commit_sha,
                        instruction=plan.instruction,
                        failure_summary=self._checks_output,
                        changed_paths=tuple(params.file_impact),
                        task=params.focus or params.task,
                        base_commit=self._base_sha,
                    ),
                    start_to_close_timeout=timedelta(seconds=params.activity_timeout_seconds),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                break
            except FailureError as exc:
                await self._park_or_raise_on_model_path(params, workflow_id, "repair", exc)
            await persist_repairing()
        self._repair_cost += repair.cost
        self._repair_tokens += repair.tokens
        self._repair_cache_read_tokens += repair.cache_read_tokens
        self._repair_llm_calls += repair.llm_calls
        await workflow.execute_activity(
            record_usage_metrics,
            UsageMetrics(
                execution_id=params.execution_id,
                task_id=params.task_id,
                stage="REPAIRING",
                workflow_id=workflow_id,
                total_tokens=self._repair_tokens,
                cache_read_tokens=self._repair_cache_read_tokens,
                llm_calls=self._repair_llm_calls,
                cost_usd=self._repair_cost,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        if not repair.applied:
            return repair

        sequence = _repair_sequence(impl, attempt)
        commit = await self._commit_unless_held(
            params,
            workflow_id,
            CommitPushRequest(
                repo=params.repo,
                task_id=params.task_id,
                execution_id=params.execution_id,
                base=params.base,
                commit=commit_sha,
                message=params.commit_message,
                sequence=sequence,
                file_impact=list(params.file_impact),
                work_unit=params.work_unit,
            ),
        )
        if commit is None:
            return replace(repair, applied=False, terminal_reason=HUMAN_ABANDONED)
        self._commit = commit
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:REPAIR_APPLIED:{attempt}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="REPAIR_APPLIED",
                stage="repair",
                new_state=REPAIRING,
                workflow_id=workflow_id,
                reason=str(attempt),
                artifact_hashes={"files": ",".join(repair.changed_files)},
            )
        )
        if workflow.patched(_FILE_IMPACT_REPORT_PATCH):
            return repair
        dropped = self._repair_dropped_by_scope(repair)
        if dropped:
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:REPAIR_OUT_OF_SCOPE:{attempt}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REPAIR_OUT_OF_SCOPE",
                    stage="repair",
                    new_state=REPAIRING,
                    workflow_id=workflow_id,
                    reason=(
                        "the repair only changed files the ticket's file_impact excludes, so the "
                        "commit dropped it: " + ", ".join(dropped)
                    ),
                )
            )
            return replace(repair, applied=False)
        return repair

    def _repair_dropped_by_scope(self, repair: ApplyCIRepairResult) -> list[str]:
        """Repair-authored paths the commit discarded, when the commit kept nothing at all.

        Only a run replaying a history recorded before the file impact report reaches this,
        because its commits staged only the declared `file_impact`. A repair that only wrote
        files outside it never reached the branch, so re-running the checks would fail the same
        way until the budget ran out. Paths are reported only when the commit staged nothing,
        because a commit that did land something made progress even though it also dropped an
        unrelated file such as a lockfile.
        """
        commit = self._commit
        if commit is None or commit.changed:
            return []
        return sorted(set(commit.excluded_paths) & set(repair.changed_files))

    async def _run_ci(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        attempt: int = 0,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        commit_sha = self._head_sha

        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=CHECKS_RUNNING,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )

        result: RunChecksResult = await workflow.execute_activity(
            run_checks,
            RunChecksRequest(
                repo=params.repo,
                execution_id=params.execution_id,
                workspace_path=impl.workspace_path or "",
                commit_sha=commit_sha,
                changed_paths=tuple(params.file_impact),
            ),
            start_to_close_timeout=timedelta(minutes=params.checks_timeout_minutes),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

        if not result.ran:
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:CHECKS_SKIPPED:{attempt}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="CHECKS_SKIPPED",
                    stage="checks",
                    new_state=CHECKS_RUNNING,
                    workflow_id=workflow_id,
                    decision="skipped",
                    reason=result.skipped_reason,
                )
            )
            self._checks_ran = False
            return replace(outcome, status=CI_PASSED, ci_status="skipped")

        self._checks_ran = True
        self._checks_command = result.command
        self._checks_output = result.output
        passed = result.exit_code == 0
        event_type = "CI_PASSED" if passed else "CI_FAILED"
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:{event_type}:{attempt}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type=event_type,
                stage="checks",
                new_state=CHECKS_RUNNING,
                workflow_id=workflow_id,
                reason=str(result.exit_code),
                decision="passed" if passed else "failed",
            )
        )

        return replace(
            outcome,
            status=CI_PASSED if passed else CI_FAILED,
            ci_status="passed" if passed else "failed",
        )

    async def _unverified_reviews(
        self, params: DraftPullRequestInput, results: list[Any]
    ) -> list[ReviewVerification]:
        """Have the platform verify each review verdict's signature, and return each failure."""
        if not workflow.patched(REVIEW_VERIFICATION_PATCH):
            return []
        reviews = [r for r in results if r.kind == _REVIEW_KIND and r.verdict != "cancelled"]
        verifications = await asyncio.gather(
            *(
                self.verify_review(
                    execution_id=params.execution_id, content_hash=result.attestation_hash
                )
                for result in reviews
            )
        )
        return [verification for verification in verifications if not verification.verified]

    async def _park_for_review_signature(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        unverified: list[ReviewVerification],
    ) -> None:
        """Park until a human resumes the run, which then reviews the change again."""
        suspension = replace(
            invalid_signature_park(_REVIEW, unverified),
            parked_build_id=_running_build(params.build_id),
        )
        await self._record_suspension(workflow_id, suspension)
        self._signature_parks += 1
        await self._audit(
            AuditEvent(
                event_id=(
                    f"{params.execution_id}:REVIEW_SIGNATURE_INVALID:{self._signature_parks}"
                ),
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="REVIEW_SIGNATURE_INVALID",
                stage=_REVIEW,
                new_state=_REVIEW,
                workflow_id=workflow_id,
                decision="park",
                reason=suspension.detail,
            )
        )
        await self.await_resume(suspension)
        await self._clear_suspension(workflow_id)

    async def _review(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        while True:
            try:
                reviewed = await self._review_once(params, impl, outcome, workflow_id)
            except FailureError as exc:
                await self._park_or_raise_on_model_path(params, workflow_id, "review", exc)
                continue
            if reviewed.status != _REDO_REQUESTED:
                return reviewed
            if await self._hold_at_period_budget(params, workflow_id, "review"):
                return replace(outcome, status=REVIEW_BLOCKED, terminal_reason=HUMAN_ABANDONED)

    async def _review_once(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        model_timeout = timedelta(minutes=5)
        commit_sha = self._head_sha
        subject = _change_subject(
            impl,
            commit_sha,
            self._checks_command if self._checks_ran else "",
            self._checks_output,
        )

        plan: GatePlan = await workflow.execute_activity(
            load_gate_plan,
            LoadGatePlanRequest(execution_id=params.execution_id, repo=params.repo),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        if not plan.review:
            return replace(outcome, status=REVIEW_PASSED, review_status="passed")

        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=_REVIEW,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )

        context = GateContext(
            task_id=params.task_id,
            execution_id=params.execution_id,
            repo=params.repo,
            ref=commit_sha,
            repo_root=impl.workspace_path or "",
            subject=subject,
            acceptance_criteria=_acceptance_criteria(params),
        )

        async def execute(spec: Any, gate_context: GateContext) -> Any:
            return await workflow.execute_activity(
                evaluate_gate,
                EvaluateGateRequest(gate=spec.name, context=gate_context),
                start_to_close_timeout=model_timeout,
                retry_policy=retry,
                task_queue=params.review_task_queue or workflow.info().task_queue,
            )

        while True:
            results = await run_gate_stage(
                plan.review, context, execute=execute, fail_fast=plan.fail_fast_review
            )
            unverified = await self._unverified_reviews(params, results)
            if not unverified:
                break
            await self._park_for_review_signature(params, workflow_id, unverified)

        required = {spec.name: spec.required for spec in plan.review}
        on_block = {spec.name: spec.on_block for spec in plan.review}
        attestations: dict[str, str] = {}
        findings: dict[str, list[str]] = {}
        summaries: dict[str, str] = {}
        verdicts: dict[str, str] = {}
        blocked = False
        for result in results:
            if result.verdict == "cancelled":
                continue
            attestations[result.name] = result.attestation_hash
            findings[result.name] = [finding.title for finding in result.findings]
            summaries[result.name] = result.summary
            verdicts[result.name] = result.verdict
            await self._audit(
                AuditEvent(
                    event_id=(
                        f"{params.execution_id}:REVIEW_COMPLETED:{result.name}{self._redo_suffix()}"
                    ),
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="REVIEW_COMPLETED",
                    stage=_REVIEW,
                    prev_state=_REVIEW,
                    new_state=_REVIEW,
                    model_id=result.metadata.get("model_id", ""),
                    decision=result.verdict,
                    prompt_version=result.metadata.get("prompt_version", ""),
                    artifact_hashes={"attestation": result.attestation_hash},
                    workflow_id=workflow_id,
                )
            )
            if result.kind == _REVIEW_KIND and "total_tokens" in result.metadata:
                await workflow.execute_activity(
                    record_usage_metrics,
                    UsageMetrics(
                        execution_id=params.execution_id,
                        task_id=params.task_id,
                        stage=result.name.upper().replace("-", "_")
                        + self._redo_suffix().replace(":redo-", "_REDO_"),
                        workflow_id=workflow_id,
                        model_id=result.metadata.get("model_id") or None,
                        prompt_tokens=int(result.metadata.get("prompt_tokens", 0)),
                        completion_tokens=int(result.metadata.get("completion_tokens", 0)),
                        cache_read_tokens=int(result.metadata.get("cache_read_tokens", 0)),
                        cache_write_tokens=int(result.metadata.get("cache_write_tokens", 0)),
                        total_tokens=int(result.metadata.get("total_tokens", 0)),
                        llm_calls=int(result.metadata.get("llm_calls", 0)),
                        cost_usd=float(result.metadata.get("cost_usd", 0.0)),
                    ),
                    start_to_close_timeout=short,
                    retry_policy=retry,
                )
            if required.get(result.name) and result.verdict == "block":
                blocked = True

        if blocked:
            blocking = sorted(
                name
                for name, verdict in verdicts.items()
                if verdict == "block" and required.get(name)
            )
            paused = [name for name in blocking if on_block.get(name) == PAUSE_FOR_HUMAN]
            fail_closed = [name for name in blocking if on_block.get(name) != PAUSE_FOR_HUMAN]
            if not fail_closed and paused:
                decision = await self._park_for_gate_decision(
                    params,
                    workflow_id,
                    gate=",".join(paused),
                    stage="review",
                    detail=_gate_pause_detail(paused, summaries, findings),
                    parked_build_id=_running_build(params.build_id),
                    remedy=gate_decision_remedy(
                        params.issue_key, ",".join(paused), subject="each gate's findings"
                    ),
                )
                if decision.redo:
                    return replace(outcome, status=_REDO_REQUESTED)
                approved = decision.approved
                blocked = not approved
                if not approved:
                    await self._terminal_alert(
                        params,
                        workflow_id,
                        reason=REVIEW_BLOCKED,
                        stage="review",
                        detail=f"gate decision rejected: {', '.join(paused)}",
                        remedy=gate_rejected_remedy(params.issue_key, ",".join(paused)),
                    )
            else:
                await self._terminal_alert(
                    params,
                    workflow_id,
                    reason=REVIEW_BLOCKED,
                    stage="review",
                    detail=f"The {_gate_label(blocking)} blocked this change, so the run "
                    "stopped.\n\n" + _gate_findings(blocking, summaries, findings),
                    remedy=review_blocked_remedy(
                        params.issue_key, ", ".join(fail_closed or blocking)
                    ),
                )

        if blocked:
            await self._persist_blocked(
                params, workflow_id, reason=REVIEW_BLOCKED, stage="review", prev_state=_REVIEW
            )
        return replace(
            outcome,
            status=REVIEW_BLOCKED if blocked else REVIEW_PASSED,
            review_status="blocked" if blocked else "passed",
            code_verdict=verdicts.get(_CODE_REVIEW, ""),
            security_verdict=verdicts.get(_SECURITY_REVIEW, ""),
            acceptance_verdict=verdicts.get(_ACCEPTANCE, ""),
            review_verdicts=verdicts,
            review_attestations=attestations,
            review_findings=findings,
            review_summaries=summaries,
        )

    async def _plan_child(
        self, params: DraftPullRequestInput, workflow_id: str, plan_input: PlanReviewInput
    ) -> PlanReviewOutput:
        while True:
            # The ordinal equals the replan count until a model path park repeats a plan child,
            # which only a run carrying the model-path-park patch does, so earlier histories keep
            # their child IDs.
            child_id = f"{workflow_id}-plan-{self._plan_children}"
            self._plan_children += 1
            try:
                return await workflow.execute_child_workflow(
                    PlanReviewWorkflow.run, plan_input, id=child_id
                )
            except FailureError as exc:
                hop = model_unavailable_hop(exc)
                if hop is None or not self._model_path_parks_enabled():
                    raise
                await self._park_for_model_path(
                    params, workflow_id, stage="plan", hop=hop, error=exc
                )

    async def _plan_gate(
        self, params: DraftPullRequestInput, workflow_id: str, plan_out: PlanReviewOutput
    ) -> _GateDecision | None:
        """Park the approved plan at the plan gate when the gates config asks for it.

        Returns None when no plan gate applies, and a Redo only when the release invalidates the
        plan, since any other Redo parks the same plan again under the adopted config.
        """
        self._plan_approved = True
        while True:
            plan: GatePlan = await workflow.execute_activity(
                load_gate_plan,
                LoadGatePlanRequest(execution_id=params.execution_id, repo=params.repo),
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if not plan.plan_pause:
                return None
            decision = await self._park_for_gate_decision(
                params,
                workflow_id,
                gate="plan",
                stage="plan",
                detail=f"plan approval requested\n\n{plan_out.plan}".rstrip(),
                remedy=gate_decision_remedy(params.issue_key, "plan", subject="the plan"),
            )
            if not decision.redo or replans("plan", self._redo_invalidated):
                return decision

    async def _produce_plan(self, params: DraftPullRequestInput, workflow_id: str) -> _PlanResult:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        seeded: PlanReviewOutput | None = None
        if params.seed_plan:
            context_summary = params.seed_context_summary
            context_package = dict(params.seed_context_package)
            seeded = PlanReviewOutput(
                execution_id=params.execution_id,
                verdict=params.seed_plan_verdict,
                approved=True,
                escalated=False,
                replans=0,
                attestation_hash=params.seed_plan_attestation,
                plan=params.seed_plan,
            )
        else:
            gathered: ContextResult = await workflow.execute_activity(
                gather_repo_context,
                ContextRequest(
                    repo=params.repo,
                    commit=self._base_sha,
                    focus=params.focus,
                    detail=params.task_description,
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=retry,
            )
            context_summary = gathered.summary
            context_package = gathered.package
        plan_input = PlanReviewInput(
            task_id=params.task_id,
            execution_id=params.execution_id,
            repo=params.repo,
            commit=self._base_sha,
            focus=params.focus,
            context_summary=context_summary,
            task=params.task,
            description=params.task_description,
            review_task_queue=params.review_task_queue,
        )
        gate: _GateDecision | None = None
        while True:
            plan_out = seeded or await self._plan_child(params, workflow_id, plan_input)
            seeded = None
            if plan_out.approved:
                gate = await self._plan_gate(params, workflow_id, plan_out)
                if gate is None or not gate.redo:
                    break
                if await self._hold_at_period_budget(params, workflow_id, "plan"):
                    return _PlanResult(
                        rejected=True,
                        output=DraftPullRequestOutput(
                            execution_id=params.execution_id,
                            status=HUMAN_ABANDONED,
                            terminal_reason=HUMAN_ABANDONED,
                        ),
                    )
                continue
            break
        if not plan_out.approved:
            await self._terminal_alert(
                params,
                workflow_id,
                reason=PLAN_REJECTED,
                stage="plan",
                detail=plan_out.verdict,
                remedy=plan_rejected_remedy(params.issue_key),
            )
            await self._persist_plan_rejected(params, workflow_id)
            return _PlanResult(
                rejected=True,
                output=DraftPullRequestOutput(
                    execution_id=params.execution_id,
                    status=PLAN_REJECTED,
                    terminal_reason=PLAN_REJECTED,
                    plan_status="rejected",
                    plan_verdict=plan_out.verdict,
                ),
            )
        if gate is not None and not gate.approved:
            await self._terminal_alert(
                params,
                workflow_id,
                reason=PLAN_REJECTED,
                stage="plan",
                detail="plan rejected by human gate",
                remedy=gate_rejected_remedy(params.issue_key, "plan"),
            )
            await self._persist_plan_rejected(params, workflow_id)
            return _PlanResult(
                rejected=True,
                output=DraftPullRequestOutput(
                    execution_id=params.execution_id,
                    status=PLAN_REJECTED,
                    terminal_reason=PLAN_REJECTED,
                    plan_status="rejected",
                    plan_verdict=plan_out.verdict,
                ),
            )
        await workflow.execute_activity(
            record_plan_evidence,
            PlanEvidenceRequest(
                execution_id=params.execution_id,
                task_id=params.task_id,
                plan=plan_out.plan,
                verdict=plan_out.verdict,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        return _PlanResult(
            rejected=False,
            plan_text=plan_out.plan,
            context_summary=context_summary,
            context_package=context_package,
        )

    async def _recapture_base(self, params: DraftPullRequestInput, workflow_id: str) -> str:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        result: CaptureBaseHeadResult = await workflow.execute_activity(
            capture_base_head,
            CaptureBaseHeadRequest(repo=params.repo, base=params.base),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        return result.base_sha or self._base_sha

    async def _resolve_dependencies(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        plan_text: str,
        context_package: dict[str, Any],
    ) -> _DependencyOutcome:
        while context_package:
            finding = await self._detect_dependency(params, context_package, workflow_id)
            if not finding.detected:
                return _DependencyOutcome(plan_text, context_package)
            if await self._is_dependency_cycle(params, finding, workflow_id):
                rejection = await self._fail_dependency(
                    params, workflow_id, finding, DEPENDENCY_CYCLE
                )
                return _DependencyOutcome(plan_text, context_package, rejection)
            if self._replan_attempts >= params.max_dependency_replans:
                rejection = await self._fail_dependency(
                    params, workflow_id, finding, DEPENDENCY_UNRESOLVED
                )
                return _DependencyOutcome(plan_text, context_package, rejection)
            await self._record_dependency_link(params, finding, workflow_id)
            await self._dependency_audit(
                params, workflow_id, "DEPENDENCY_RECORDED", "record", finding.blocking_task_id
            )
            await self._park_for_dependency(params, finding, workflow_id)
            self._replan_attempts += 1
            self._base_sha = await self._recapture_base(params, workflow_id)
            await self._dependency_audit(
                params, workflow_id, "DEPENDENCY_REBASED", "rebase", self._base_sha
            )
            replan = await self._produce_plan(params, workflow_id)
            if replan.rejected:
                return _DependencyOutcome(plan_text, context_package, replan.output)
            await self._dependency_audit(
                params, workflow_id, "DEPENDENCY_REPLANNED", "replan", finding.blocking_task_id
            )
            plan_text = replan.plan_text
            context_package = replan.context_package
        return _DependencyOutcome(plan_text, context_package)

    async def _dependency_audit(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        event_type: str,
        decision: str,
        reason: str,
    ) -> None:
        self._dependency_seq += 1
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:{event_type}:{self._dependency_seq}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type=event_type,
                stage="dependency",
                workflow_id=workflow_id,
                decision=decision,
                reason=reason,
            )
        )

    async def _is_dependency_cycle(
        self,
        params: DraftPullRequestInput,
        finding: DetectDependencyResult,
        workflow_id: str,
    ) -> bool:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        result: CheckDependencyCycleResult = await workflow.execute_activity(
            check_dependency_cycle,
            CheckDependencyCycleRequest(
                dependent_task_id=params.task_id,
                blocking_issue_key=finding.blocking_task_id,
                blocking_task_id=finding.blocking_task_id,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        return result.is_cycle

    async def _fail_dependency(
        self,
        params: DraftPullRequestInput,
        workflow_id: str,
        finding: DetectDependencyResult,
        reason: str,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=CANCELLED,
                workflow_id=workflow_id,
                repository=params.repo or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        self._dependency_seq += 1
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:DEPENDENCY_FAILED:{self._dependency_seq}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="DEPENDENCY_FAILED",
                stage="dependency",
                new_state=CANCELLED,
                workflow_id=workflow_id,
                decision=reason,
                reason=finding.blocking_task_id,
            )
        )
        return DraftPullRequestOutput(
            execution_id=params.execution_id,
            status=reason,
            terminal_reason=reason,
        )

    async def _record_dependency_link(
        self,
        params: DraftPullRequestInput,
        finding: DetectDependencyResult,
        workflow_id: str,
    ) -> None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        await workflow.execute_activity(
            record_dependency_link,
            RecordDependencyLinkRequest(
                dependent_issue_key=params.issue_key,
                blocking_issue_key=finding.blocking_task_id,
                execution_id=params.execution_id,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )

    async def _park_for_dependency(
        self,
        params: DraftPullRequestInput,
        finding: DetectDependencyResult,
        workflow_id: str,
    ) -> None:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=AWAITING_DEPENDENCY,
                workflow_id=workflow_id,
                repository=params.repo or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        suspension = Suspension(
            reason=SuspendReason.AWAITING_DEPENDENCY,
            resume_on=ResumeOn.DEPENDENCY_READY,
            stage="dependency",
            detail=finding.blocking_task_id,
        )
        await self._record_suspension(workflow_id, suspension)
        self._dependency_seq += 1
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:DEPENDENCY_PAUSED:{self._dependency_seq}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="DEPENDENCY_PAUSED",
                stage="dependency",
                new_state=AWAITING_DEPENDENCY,
                workflow_id=workflow_id,
                decision="pause",
                reason=finding.blocking_task_id,
            )
        )
        await self.await_resume(suspension)
        await self._clear_suspension(workflow_id)
        self._dependency_seq += 1
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:DEPENDENCY_RESUMED:{self._dependency_seq}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="DEPENDENCY_RESUMED",
                stage="dependency",
                workflow_id=workflow_id,
                decision="resume",
                reason=finding.blocking_task_id,
            )
        )

    async def _detect_dependency(
        self,
        params: DraftPullRequestInput,
        context_package: dict[str, Any],
        workflow_id: str,
    ) -> DetectDependencyResult:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        result: DetectDependencyResult = await workflow.execute_activity(
            detect_dependency,
            DetectDependencyRequest(
                repo=params.repo,
                task_id=params.task_id,
                execution_id=params.execution_id,
                issue_key=params.issue_key,
                context_package=context_package,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        self._dependency_finding = result
        if result.detected:
            self._dependency_seq += 1
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:DEPENDENCY_DETECTED:{self._dependency_seq}",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="DEPENDENCY_DETECTED",
                    stage="dependency",
                    workflow_id=workflow_id,
                    decision=result.reason,
                    reason=result.blocking_task_id,
                )
            )
        return result

    async def _policy(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        scan_timeout = timedelta(minutes=20)
        commit_sha = self._head_sha

        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state=POLICY_EVALUATION,
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )

        plan: GatePlan = await workflow.execute_activity(
            load_gate_plan,
            LoadGatePlanRequest(execution_id=params.execution_id, repo=params.repo),
            start_to_close_timeout=short,
            retry_policy=retry,
        )

        try:
            scan: ScanChangeResult = await workflow.execute_activity(
                scan_change,
                ScanChangeRequest(
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    repo=params.repo,
                    ref=commit_sha,
                    repo_root=impl.workspace_path,
                    base_ref=self._base_sha,
                ),
                start_to_close_timeout=scan_timeout,
                retry_policy=retry,
            )
        except ActivityError:
            # The scan could not run after its retries were exhausted. Fail the scanner gates
            # closed rather than crash the workflow, mirroring an in-band backend-error finding.
            scan = _scanner_unavailable_result(plan)
        scan_findings = [
            {
                "rule_id": finding.rule_id,
                "severity": finding.severity,
                "scanner": finding.scanner,
                "kind": finding.kind,
                "location": finding.location,
                "title": finding.title,
            }
            for finding in scan.findings
        ]
        if scan.budget_stop and workflow.patched(_RUN_MODEL_BUDGET_STOP_PATCH):
            return await self._model_budget_stop(
                params, outcome, workflow_id, scan, scan_findings, commit_sha
            )

        gates: list[PolicyGate] = []
        for node in plan.review:
            verdict = outcome.review_verdicts.get(node.name)
            if verdict is not None:
                gates.append(
                    PolicyGate(
                        name=node.name,
                        required=node.required,
                        verdict=verdict,
                        on_block=node.on_block,
                    )
                )
        for node in plan.scanner:
            verdict = scan.scanner_verdicts.get(node.name)
            if verdict is not None:
                gates.append(
                    PolicyGate(
                        name=node.name,
                        required=node.required,
                        verdict=verdict,
                        on_block=node.on_block,
                    )
                )
        required_gates = [node.name for node in [*plan.review, *plan.scanner] if node.required]

        ci_status = "success" if outcome.ci_status == "passed" else (outcome.ci_status or "unknown")
        decision: EvaluatePromotionResult = await workflow.execute_activity(
            evaluate_promotion,
            EvaluatePromotionRequest(
                task_id=params.task_id,
                execution_id=params.execution_id,
                jira_project=params.jira_project or _project_from_issue(params.issue_key),
                repository=params.repo,
                ci_status=ci_status,
                repair_attempts=outcome.repair_attempts,
                max_repair_attempts=params.max_repair_attempts,
                jira_snapshot_current=params.jira_snapshot_current,
                pr_authorized=True,
                gates=gates,
                required_gates=required_gates,
                severity_counts=dict(scan.severity_counts),
                scan_findings=scan_findings,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        event_type = "POLICY_EVALUATED" if decision.allow else "POLICY_DENIED"
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:{event_type}{self._redo_suffix()}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type=event_type,
                stage="policy",
                new_state=POLICY_EVALUATION,
                workflow_id=workflow_id,
                decision=decision.next_action,
                reason=",".join(decision.reasons),
                artifact_hashes={"bundle_version": decision.bundle_version},
            )
        )

        allowed = decision.allow
        if not decision.allow and not decision.reasons and decision.human_review:
            review_gates = _gate_names(decision.human_review)
            scanned: dict[str, list[str]] = {}
            for finding in scan_findings:
                scanned.setdefault(finding["scanner"], []).append(
                    f"{finding['rule_id']} {finding['severity']} {finding['location']}"
                )
            gate_decision = await self._park_for_gate_decision(
                params,
                workflow_id,
                gate=review_gates,
                stage=POLICY,
                detail=_gate_pause_detail(review_gates.split(","), {}, {})
                + "\n\n"
                + _gate_findings(
                    review_gates.split(","),
                    outcome.review_summaries,
                    {**scanned, **outcome.review_findings},
                ),
                parked_build_id=_running_build(params.build_id),
                remedy=gate_decision_remedy(
                    params.issue_key, review_gates, subject="each gate's findings"
                ),
            )
            if gate_decision.redo:
                return replace(outcome, status=_REDO_REQUESTED)
            allowed = gate_decision.approved
            if not allowed:
                await self._terminal_alert(
                    params,
                    workflow_id,
                    reason=POLICY_DENIED,
                    stage="policy",
                    detail=f"policy human review rejected: {review_gates}",
                    remedy=gate_rejected_remedy(params.issue_key, review_gates),
                )
        elif not decision.allow:
            await self._terminal_alert(
                params,
                workflow_id,
                reason=POLICY_DENIED,
                stage="policy",
                detail=",".join(decision.reasons),
                remedy=policy_denied_remedy(params.issue_key, ", ".join(decision.reasons)),
            )

        if not allowed:
            await self._persist_blocked(
                params,
                workflow_id,
                reason=POLICY_DENIED,
                stage="policy",
                prev_state=POLICY_EVALUATION,
            )
        return replace(
            outcome,
            status=POLICY_ALLOWED if allowed else POLICY_DENIED,
            policy_status="allowed" if allowed else "denied",
            policy_bundle_version=decision.bundle_version,
            policy_next_action=decision.next_action,
            policy_reasons=list(decision.reasons),
            scan_blocking_findings=scan.blocking_count,
            scan_findings=scan_findings,
            scan_severity_counts=dict(scan.severity_counts),
        )

    async def _model_budget_stop(
        self,
        params: DraftPullRequestInput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
        scan: ScanChangeResult,
        scan_findings: list[dict[str, Any]],
        commit_sha: str,
    ) -> DraftPullRequestOutput:
        reason = scan.budget_stop
        await workflow.execute_activity(
            persist_execution_state,
            ExecutionState(
                execution_id=params.execution_id,
                task_id=params.task_id,
                state="FAILED",
                workflow_id=workflow_id,
                repository=params.repo or None,
                repository_sha=commit_sha or None,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:MODEL_BUDGET_EXCEEDED:policy",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="MODEL_BUDGET_EXCEEDED",
                stage="policy",
                prev_state=POLICY_EVALUATION,
                new_state="FAILED",
                workflow_id=workflow_id,
                decision="cap_breach",
                reason=reason,
            )
        )
        await self._terminal_alert(
            params,
            workflow_id,
            reason=reason,
            stage="policy",
            remedy=implementation_remedy(
                reason, issue_key=params.issue_key, execution_id=params.execution_id
            ),
        )
        return replace(
            outcome,
            status=POLICY_DENIED,
            terminal_reason=reason,
            policy_status="denied",
            policy_reasons=[reason],
            scan_blocking_findings=scan.blocking_count,
            scan_findings=scan_findings,
            scan_severity_counts=dict(scan.severity_counts),
        )

    async def _promote(
        self,
        params: DraftPullRequestInput,
        impl: ImplementationOutput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)
        commit_sha = self._head_sha
        promotion_base = self._post_repair_sequence_base(params, impl)

        async def persist(state: str) -> None:
            await workflow.execute_activity(
                persist_execution_state,
                ExecutionState(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    state=state,
                    workflow_id=workflow_id,
                    repository=params.repo or None,
                    repository_sha=commit_sha or None,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            if state == COMPLETED:
                self._claim_completed = True

        approver = ""
        approved = True
        if params.run_approval:
            if params.issue_key:
                status_now: ReadStatusResult = await workflow.execute_activity(
                    read_ticket_status,
                    ReadStatusRequest(issue_key=params.issue_key),
                    start_to_close_timeout=short,
                    retry_policy=retry,
                )
                if status_now.is_terminal:
                    publish = PublishResult(
                        repo=params.repo,
                        branch=outcome.branch,
                        completion_signal_id=str(outcome.pr_number),
                    )
                    decision = evaluate_completion(
                        CompletionInputs(
                            ticket_status_terminal=True,
                            source_control_terminal=True,
                            status_provenance_authenticated=True,
                            gates_passed=True,
                            expected_branch=outcome.branch,
                            expected_completion_signal_id=str(outcome.pr_number),
                            publish_result=publish,
                        )
                    )
                    if decision.complete:
                        await persist(COMPLETED)
                        await self._audit(
                            AuditEvent(
                                event_id=f"{params.execution_id}:APPROVAL_SHORT_CIRCUIT",
                                task_id=params.task_id,
                                execution_id=params.execution_id,
                                event_type="APPROVAL_SHORT_CIRCUIT",
                                stage="approval",
                                new_state=COMPLETED,
                                workflow_id=workflow_id,
                                decision="complete",
                                reason=f"ticket_terminal:{status_now.status}",
                            )
                        )
                        return replace(
                            outcome,
                            status=PR_MERGED,
                            terminal_reason="completed_from_ticket_status",
                            approval_status="approved",
                            pr_merged=True,
                            pr_close_status=COMPLETED,
                        )
            await persist(AWAITING_PR_APPROVAL)
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:PR_APPROVAL_REQUESTED",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="PR_APPROVAL_REQUESTED",
                    stage="approval",
                    new_state=AWAITING_PR_APPROVAL,
                    workflow_id=workflow_id,
                    reason=str(outcome.pr_number),
                )
            )

            suspension = Suspension(
                reason=SuspendReason.AWAITING_REVIEW,
                resume_on=ResumeOn.HUMAN_APPROVAL,
                stage="approval",
                parked_build_id=_running_build(params.build_id),
            )
            await self.await_resume(suspension)
            approval = self._pr_approval
            self._pr_approval = None
            approver = approval.approver if approval else ""
            approved = bool(approval and approval.approved)

            await workflow.execute_activity(
                record_pr_approval,
                RecordApprovalRequest(
                    repo=params.repo,
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    number=outcome.pr_number,
                    approved=approved,
                    approver=approver,
                    sequence=promotion_base + _APPROVAL_OFFSET,
                    issue_key=params.issue_key,
                    project=_project_from_issue(params.issue_key),
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            await self._audit(
                AuditEvent(
                    event_id=f"{params.execution_id}:PR_APPROVAL_RECORDED",
                    task_id=params.task_id,
                    execution_id=params.execution_id,
                    event_type="PR_APPROVAL_RECORDED",
                    stage="approval",
                    new_state=AWAITING_PR_APPROVAL,
                    workflow_id=workflow_id,
                    decision="approved" if approved else "rejected",
                    reason=approver,
                )
            )

            if not approved:
                await persist(CANCELLED)
                await self._audit(
                    AuditEvent(
                        event_id=f"{params.execution_id}:PROMOTION_CANCELLED",
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        event_type="PROMOTION_CANCELLED",
                        stage="approval",
                        new_state=CANCELLED,
                        workflow_id=workflow_id,
                        decision="cancel",
                        reason="approval_rejected",
                    )
                )
                await self._terminal_alert(
                    params,
                    workflow_id,
                    reason=PROMOTION_CANCELLED,
                    stage="approval",
                    detail="approval_rejected",
                    remedy=approval_rejected_remedy(params.issue_key),
                )
                return replace(
                    outcome,
                    status=PROMOTION_CANCELLED,
                    terminal_reason="approval_rejected",
                    approval_status="rejected",
                    approver=approver,
                )

        if params.issue_key:
            recheck: RecheckResult = await workflow.execute_activity(
                recheck_issue,
                RecheckRequest(
                    issue_key=params.issue_key,
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    stored_payload=dict(params.stored_issue),
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            if recheck.requires_pause:
                await persist(CANCELLED)
                await self._audit(
                    AuditEvent(
                        event_id=f"{params.execution_id}:ISSUE_RECHECK_PAUSED",
                        task_id=params.task_id,
                        execution_id=params.execution_id,
                        event_type="ISSUE_RECHECK_PAUSED",
                        stage="approval",
                        new_state=CANCELLED,
                        workflow_id=workflow_id,
                        decision="pause",
                        reason=recheck.reason,
                    )
                )
                await self._terminal_alert(
                    params,
                    workflow_id,
                    reason=PROMOTION_CANCELLED,
                    stage="approval",
                    detail=recheck.reason or recheck.category,
                    remedy=issue_recheck_remedy(recheck.category, issue_key=params.issue_key),
                )
                return replace(
                    outcome,
                    status=PROMOTION_CANCELLED,
                    terminal_reason=recheck.category,
                    approval_status="approved",
                    approver=approver,
                )

        await self._sign_authorship(
            params,
            kind="code",
            artifact=commit_sha or self._base_sha,
            commit=commit_sha,
            force=True,
        )
        await self._verify_authorship()

        ready: PromotePrResult = await workflow.execute_activity(
            promote_pr,
            PromotePrRequest(
                repo=params.repo,
                task_id=params.task_id,
                execution_id=params.execution_id,
                number=outcome.pr_number,
                sequence=promotion_base + _PROMOTE_OFFSET,
                summary=self._pr_body,
            ),
            start_to_close_timeout=short,
            retry_policy=retry,
        )
        await persist(PR_CREATED)
        if params.issue_key:
            await workflow.execute_activity(
                apply_task_status,
                ApplyStatusRequest(
                    issue_key=params.issue_key,
                    stage="ready_for_review",
                    execution_id=params.execution_id,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:PR_CREATED",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type="PR_CREATED",
                stage="promotion",
                new_state=PR_CREATED,
                workflow_id=workflow_id,
                decision="promote",
                reason=str(ready.number),
                artifact_hashes={"pr_url": ready.url},
            )
        )
        promoted = replace(
            outcome,
            status=PR_PROMOTED,
            terminal_reason="promoted",
            approval_status="approved",
            approver=approver,
            promoted=True,
            pr_url=ready.url or outcome.pr_url,
        )
        if not params.await_pr_close:
            await persist(COMPLETED)
            return promoted
        return await self._await_pr_close(params, promoted, workflow_id)

    async def _await_pr_close(
        self,
        params: DraftPullRequestInput,
        outcome: DraftPullRequestOutput,
        workflow_id: str,
    ) -> DraftPullRequestOutput:
        retry = RetryPolicy(maximum_attempts=3)
        short = timedelta(seconds=30)

        async def persist(state: str) -> None:
            await workflow.execute_activity(
                persist_execution_state,
                ExecutionState(
                    execution_id=params.execution_id,
                    task_id=params.task_id,
                    state=state,
                    workflow_id=workflow_id,
                    repository=params.repo or None,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            if state == COMPLETED:
                self._claim_completed = True

        await persist(AWAITING_PR_CLOSE)
        await self.await_resume(
            Suspension(
                reason=SuspendReason.AWAITING_PR_CLOSE,
                resume_on=ResumeOn.PR_CLOSED,
                stage="pr_close",
                detail=str(outcome.pr_number),
            )
        )
        closed = self._pr_closed
        self._pr_closed = None
        merged = bool(closed and closed.merged)

        publish = PublishResult(
            repo=params.repo,
            branch=outcome.branch,
            completion_signal_id=str(outcome.pr_number),
        )
        decision = evaluate_completion(
            CompletionInputs(
                ticket_status_terminal=merged,
                source_control_terminal=merged,
                status_provenance_authenticated=True,
                gates_passed=True,
                expected_branch=outcome.branch,
                expected_completion_signal_id=str(outcome.pr_number),
                publish_result=publish,
            )
        )
        complete = decision.complete
        terminal_state = COMPLETED if complete else CANCELLED
        close_status = PR_MERGED if complete else PR_CLOSED_UNMERGED
        await persist(terminal_state)
        if complete and params.issue_key:
            await workflow.execute_activity(
                apply_task_status,
                ApplyStatusRequest(
                    issue_key=params.issue_key,
                    stage="terminal",
                    execution_id=params.execution_id,
                ),
                start_to_close_timeout=short,
                retry_policy=retry,
            )
            if params.run_dependency_detection:
                await workflow.execute_activity(
                    signal_dependency_ready,
                    SignalDependencyReadyRequest(
                        blocking_task_id=params.task_id,
                        blocking_issue_key=params.issue_key,
                    ),
                    start_to_close_timeout=short,
                    retry_policy=retry,
                )
        await self._audit(
            AuditEvent(
                event_id=f"{params.execution_id}:{close_status.upper()}",
                task_id=params.task_id,
                execution_id=params.execution_id,
                event_type=close_status.upper(),
                stage="pr_close",
                new_state=terminal_state,
                workflow_id=workflow_id,
                decision="merged" if complete else "closed",
                reason=decision.precedence_applied or decision.reason,
            )
        )
        return replace(
            outcome,
            status=close_status,
            terminal_reason=close_status,
            pr_merged=complete,
            pr_close_status=terminal_state,
        )

    async def _audit(self, event: AuditEvent) -> None:
        await workflow.execute_activity(
            record_audit_event,
            event,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
