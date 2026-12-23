"""Temporal worker entry point."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import weakref
from datetime import timedelta
from pathlib import Path
from typing import Any

from observability import (
    configure_logging,
    configure_metrics,
    configure_tracing,
    install_litellm_header_propagation,
    instrument_llm_tracing,
    temporal_interceptors,
)
from scripts.config import configured_log_level, get_settings
from temporalio.client import Client
from temporalio.worker import Worker

from services import temporal_client
from services.orchestration.activity_heartbeat import ActivityHeartbeatInterceptor
from services.orchestration.task_queues import (
    PLATFORM_NAMESPACE,
    WorkflowNamespaces,
    process_namespace,
)
from services.orchestration.temporal_activities import (
    alert_human_intervention,
    analyze_ci_failure,
    apply_ci_repair,
    apply_task_status,
    capture_base_head,
    check_dependency_cycle,
    claim_work_unit,
    classify_test_failures,
    clear_suspension,
    commit_and_push,
    count_tick,
    create_draft_pr,
    delete_run_model_key,
    detect_dependency,
    evaluate_gate,
    evaluate_promotion,
    finalize_work_claim,
    find_open_pr,
    gather_repo_context,
    intake_jira_issue,
    invoke_model,
    link_pr_to_issue,
    load_gate_plan,
    mark_task_parked,
    period_alert_thread,
    persist_execution_state,
    prepare_dependencies,
    promote_pr,
    read_run_budget,
    read_tenant_budget,
    read_ticket_status,
    reap_orphans,
    recheck_issue,
    reconcile_intake_pass,
    record_audit_event,
    record_dependency_link,
    record_manifest,
    record_plan_evidence,
    record_pr_approval,
    record_suspension,
    record_usage_metrics,
    refresh_park_buttons,
    reset_task_coordination,
    resolve_conflicts,
    resync_branch,
    review_code,
    review_plan,
    review_security,
    run_checks,
    run_implementation_stage,
    scan_change,
    settle_park_posts,
    sign_authorship,
    signal_dependency_ready,
    synchronize_branch,
    unmark_task_parked,
    validate_tenant,
    verify_acceptance,
    verify_authorship_merge,
)
from services.orchestration.temporal_activities.alert_action import (
    apply_alert_action,
    renew_alert_action,
)
from services.orchestration.temporal_activities.redo import (
    admit_approval,
    adopt_redo,
    redo_offer,
)
from services.orchestration.temporal_workflows.implementation import (
    STAGE_ACTIVITY_TIMEOUT_SECONDS,
)
from services.orchestration.tenant_pinning import PinEpochInterceptor
from services.orchestration.worker_versioning import deployment_config, set_current_version
from services.orchestration.workflow_registry import WORKFLOWS, workflow_runner
from services.review.verifier import (
    ReviewVerificationWorkflow,
    deliver_review_verification,
    request_review_verification,
    verify_review_verdict,
)

logging.basicConfig(level=configured_log_level())
log = logging.getLogger("workflow-worker")

WORKER_ROLE_ALL = "all"
WORKER_ROLE_WORKFLOW = "workflow"
WORKER_ROLE_ACTIVITY = "activity"
WORKER_ROLE_REVIEW = "review"
_WORKER_ROLES = frozenset(
    {WORKER_ROLE_ALL, WORKER_ROLE_WORKFLOW, WORKER_ROLE_ACTIVITY, WORKER_ROLE_REVIEW}
)

_REVIEW_ACTIVITIES = [
    evaluate_gate,
    review_plan,
    review_code,
    review_security,
    verify_acceptance,
]

_ACTIVITIES = [
    invoke_model,
    persist_execution_state,
    record_audit_event,
    record_usage_metrics,
    gather_repo_context,
    record_plan_evidence,
    count_tick,
    evaluate_gate,
    claim_work_unit,
    finalize_work_claim,
    run_implementation_stage,
    synchronize_branch,
    resolve_conflicts,
    recheck_issue,
    find_open_pr,
    prepare_dependencies,
    resync_branch,
    commit_and_push,
    create_draft_pr,
    link_pr_to_issue,
    mark_task_parked,
    unmark_task_parked,
    apply_task_status,
    read_ticket_status,
    record_dependency_link,
    detect_dependency,
    signal_dependency_ready,
    capture_base_head,
    check_dependency_cycle,
    record_pr_approval,
    promote_pr,
    reap_orphans,
    reset_task_coordination,
    record_suspension,
    clear_suspension,
    run_checks,
    analyze_ci_failure,
    apply_ci_repair,
    alert_human_intervention,
    refresh_park_buttons,
    settle_park_posts,
    scan_change,
    evaluate_promotion,
    load_gate_plan,
    classify_test_failures,
    record_manifest,
    reconcile_intake_pass,
    intake_jira_issue,
    sign_authorship,
    verify_authorship_merge,
    delete_run_model_key,
    read_tenant_budget,
    period_alert_thread,
    validate_tenant,
    apply_alert_action,
    renew_alert_action,
    redo_offer,
    adopt_redo,
    admit_approval,
]


# The workflow worker runs these as local activities in its own platform process, and polls no
# activity queue, since each tenant's queue belongs to the tenant's activity worker.
_WORKFLOW_LOCAL_ACTIVITIES = [read_run_budget, request_review_verification]

# Only the worker in the platform namespace runs the verification of tenant review verdicts, so
# no tenant can start it.
_PLATFORM_WORKFLOWS = [ReviewVerificationWorkflow]
_PLATFORM_LOCAL_ACTIVITIES = [verify_review_verdict, deliver_review_verification]


def _all_activities() -> list:
    seen: set[int] = set()
    combined = []
    for activity in [*_ACTIVITIES, *_REVIEW_ACTIVITIES, *_WORKFLOW_LOCAL_ACTIVITIES]:
        if id(activity) not in seen:
            seen.add(id(activity))
            combined.append(activity)
    return combined


ACTIVITY_SHUTDOWN_GRACE = timedelta(seconds=STAGE_ACTIVITY_TIMEOUT_SECONDS)


def _resolve_role() -> str:
    role = os.environ.get("WORKER_ROLE", WORKER_ROLE_ALL).strip().lower()
    if role not in _WORKER_ROLES:
        raise SystemExit(f"invalid WORKER_ROLE {role!r}; expected one of {sorted(_WORKER_ROLES)}")
    return role


_failed_workers: weakref.WeakSet[Worker] = weakref.WeakSet()


def worker_alive(worker: Worker) -> bool:
    """Whether `worker` still polls.

    A worker whose poll fails fatally keeps `is_running` until its shutdown ends, and that
    shutdown waits on its running activities, which an activity that does not end holds open, so
    the failure alone ends the worker's heartbeat.
    """
    return worker.is_running and worker not in _failed_workers


def build_worker(client: Client, task_queue: str, role: str) -> Worker:
    built: list[Worker] = []

    async def record_fatal_error(error: BaseException) -> None:
        log.error("the worker on task queue %s failed and stops polling: %s", task_queue, error)
        _failed_workers.update(built)

    worker = Worker(
        client,
        task_queue=task_queue,
        on_fatal_error=record_fatal_error,
        **_worker_options(client, role),
    )
    built.append(worker)
    return worker


def _worker_options(client: Client, role: str) -> dict[str, Any]:
    runner = workflow_runner()
    settings = get_settings()
    versioning: dict[str, Any] = {}
    if settings.worker_versioning_enabled:
        versioning = {"deployment_config": deployment_config(settings)}
    heartbeat = ActivityHeartbeatInterceptor()
    pin_epoch = PinEpochInterceptor()
    if role == WORKER_ROLE_WORKFLOW:
        platform = client.namespace == PLATFORM_NAMESPACE
        return dict(
            workflows=[*WORKFLOWS, *(_PLATFORM_WORKFLOWS if platform else [])],
            activities=[
                *_WORKFLOW_LOCAL_ACTIVITIES,
                *(_PLATFORM_LOCAL_ACTIVITIES if platform else []),
            ],
            no_remote_activities=True,
            workflow_runner=runner,
            interceptors=[heartbeat, pin_epoch],
            **versioning,
        )
    attribution = _tenant_attribution(role, settings)
    if role == WORKER_ROLE_ACTIVITY:
        return dict(
            activities=_ACTIVITIES,
            interceptors=[heartbeat, attribution, *_tenant_interceptors()],
            graceful_shutdown_timeout=ACTIVITY_SHUTDOWN_GRACE,
            **versioning,
        )
    if role == WORKER_ROLE_REVIEW:
        return dict(
            activities=_REVIEW_ACTIVITIES,
            interceptors=[heartbeat, attribution, *_tenant_interceptors()],
            graceful_shutdown_timeout=ACTIVITY_SHUTDOWN_GRACE,
            **versioning,
        )
    return dict(
        workflows=WORKFLOWS,
        activities=_all_activities(),
        workflow_runner=runner,
        interceptors=[heartbeat, pin_epoch, attribution, *_tenant_interceptors()],
        graceful_shutdown_timeout=ACTIVITY_SHUTDOWN_GRACE,
        **versioning,
    )


def _tenant_attribution(role: str, settings: Any) -> Any:
    from services.orchestration.tenant_attribution import (
        TenantAttributionInterceptor,
        recorded_execution_tenant,
    )

    if role == WORKER_ROLE_REVIEW:
        return TenantAttributionInterceptor(settings.tenant, lookup=recorded_execution_tenant)
    return TenantAttributionInterceptor(settings.tenant)


def _task_queues(role: str, settings: Any) -> list[str]:
    """Return the queues of an activity, review, or all-in-one worker.

    A review worker without a tenant is refused.
    """
    from services.integration.credentials import ConfigError
    from services.orchestration.task_queues import review_task_queue, run_task_queue

    if role != WORKER_ROLE_REVIEW:
        return [run_task_queue(settings)]
    if not settings.tenant:
        raise ConfigError(
            "TENANT is not set. Every review worker serves the review queue of one tenant, and "
            "there is no default."
        )
    return [review_task_queue(settings, settings.tenant)]


class NamespaceWorkers:
    """The workflow worker's worker in each namespace that WorkflowNamespaces names.

    reconcile starts a worker in each namespace that has none, stops the worker of each namespace
    the tenant registry no longer lists, and starts again the worker of a namespace whose worker
    failed, so one tenant's namespace never stops the others. The heartbeat and the SIGTERM
    handler read `workers` when they run, so they cover every worker added to it.
    """

    def __init__(self, client: Client, settings: Any, namespaces: WorkflowNamespaces) -> None:
        self._client = client
        self._settings = settings
        self._namespaces = namespaces
        self.workers: list[Worker] = []
        self._running: dict[str, tuple[Worker, asyncio.Task[None]]] = {}
        self._stopping = False

    async def reconcile(self) -> None:
        self._collect_finished()
        if self._stopping:
            return
        wanted = await asyncio.to_thread(self._namespaces.current)
        for namespace, queue in wanted.items():
            if namespace not in self._running:
                self._start(namespace, queue)
        for namespace in [name for name in self._running if name not in wanted]:
            await self._stop(namespace)

    async def serve(self, interval: float) -> None:
        """Reconcile every interval until the workers are shut down.

        A failed worker leaves `workers` as soon as it fails, so the heartbeat reports the
        workers still running, and it starts again at the next reconcile.
        """
        loop = asyncio.get_running_loop()
        next_reconcile = loop.time() + interval
        while True:
            self._collect_finished()
            pending = [task for _, task in self._running.values() if not task.done()]
            if self._stopping and not pending:
                return
            timeout = max(0.0, next_reconcile - loop.time())
            if pending:
                await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            else:
                await asyncio.sleep(timeout)
            if loop.time() >= next_reconcile:
                await self.reconcile()
                next_reconcile = loop.time() + interval

    def _start(self, namespace: str, queue: str) -> None:
        client = temporal_client.for_namespace(self._client, namespace)
        worker = build_worker(client, queue, WORKER_ROLE_WORKFLOW)
        version = (
            set_current_version(client, self._settings, [queue])
            if self._settings.worker_versioning_enabled
            else None
        )
        self.workers.append(worker)
        self._running[namespace] = (worker, asyncio.create_task(_serve_worker(worker, version)))
        log.info("workflow worker started in namespace %s on task queue %s", namespace, queue)

    async def _stop(self, namespace: str) -> None:
        worker, task = self._running.pop(namespace)
        self.workers.remove(worker)
        await worker.shutdown()
        await asyncio.gather(task, return_exceptions=True)
        log.info("workflow worker stopped in namespace %s, which the registry removed", namespace)

    def _collect_finished(self) -> None:
        """Drop each failed worker so the next reconcile starts it again.

        A worker that returns without an error was shut down, which only SIGTERM does to a worker
        that is still listed, so the pool starts no worker after it.
        """
        for namespace, (worker, task) in list(self._running.items()):
            if not task.done():
                continue
            if task.cancelled() or task.exception() is None:
                self._stopping = True
                continue
            log.error(
                "the workflow worker in namespace %s failed and starts again: %s",
                namespace,
                task.exception(),
            )
            del self._running[namespace]
            self.workers.remove(worker)


async def _serve_worker(worker: Worker, version: Any) -> None:
    async with asyncio.TaskGroup() as group:
        group.create_task(worker.run())
        if version is not None:
            group.create_task(version)


def _tenant_interceptors() -> list[Any]:
    from services.integration.tenant_config import active_tenant_config
    from services.orchestration.tenant_pinning import TenantConfigInterceptor

    config = active_tenant_config()
    return [] if config is None else [TenantConfigInterceptor(config)]


async def _scrub_workspace_credentials(workspace_root: str) -> None:
    """Clear the credential releases before the per-invocation helper left in every checkout.

    A workspace is keyed by execution id and nothing deletes it, so the scrub that runs when a
    workspace is materialized again never reaches most of them.
    """
    from services.orchestration.workspace_scrub import scrub_workspace_credentials

    receipt = await asyncio.to_thread(scrub_workspace_credentials, Path(workspace_root))
    if receipt.rewritten:
        log.warning(
            "removed userinfo from the remote URLs of %d of %d workspace checkouts under %s",
            len(receipt.rewritten),
            receipt.scanned,
            workspace_root,
        )
    if receipt.failed:
        log.error(
            "could not remove userinfo from the remote URLs of %d workspace checkouts: %s",
            len(receipt.failed),
            ", ".join(receipt.failed),
        )


def _worker_runners(
    client: Client, settings: Any, role: str, workers: list[Worker], queues: list[str]
) -> list[Any]:
    """Run the workers, and let only a worker that polls workflow queues move the current version.

    An activity or review worker can start on a build before any workflow worker polls it, and
    making that build current would route new executions to a workflow queue nobody polls.
    """
    runners: list[Any] = [worker.run() for worker in workers]
    if settings.worker_versioning_enabled and role in (WORKER_ROLE_WORKFLOW, WORKER_ROLE_ALL):
        runners.append(set_current_version(client, settings, queues))
    return runners


def _shut_down_on_sigterm(workers: list[Worker]) -> None:
    """Stop polling on SIGTERM and let the running activities finish before the process exits.

    Each worker waits up to its graceful shutdown timeout for its running activities and cancels
    those still running after it. Python's default SIGTERM action ends the process at once, which
    leaves a rebar store write lock that an activity holds on the shared volume until rebar's age
    ceiling expires.
    """
    loop = asyncio.get_running_loop()
    shutdowns: set[asyncio.Task[None]] = set()

    def shut_down() -> None:
        log.info("received SIGTERM, shutting down %d workers", len(workers))
        for worker in workers:
            task = loop.create_task(worker.shutdown())
            shutdowns.add(task)
            task.add_done_callback(shutdowns.discard)

    loop.add_signal_handler(signal.SIGTERM, shut_down)


async def _start_current_slot_services(
    client: Client, settings: Any, role: str
) -> tuple[Any, asyncio.Task[None] | None]:
    """Install the tenant schedules and start Socket Mode and the approver group refresh.

    Returns the Socket Mode client and the refresh task. A worker in the drain slot serves only the
    runs pinned to its build, so it starts none of them and the current slot keeps sole ownership
    of the schedules and the Slack interactions.
    """
    from scripts.tenant_render import DRAIN_SLOT, SLOT_ENV

    if (
        role not in (WORKER_ROLE_ACTIVITY, WORKER_ROLE_ALL)
        or os.environ.get(SLOT_ENV) == DRAIN_SLOT
    ):
        return None, None
    from services.integration.slack.approver_groups import start_approver_group_refresh
    from services.integration.slack.socket_client import start_socket_mode
    from services.orchestration.tenant_pinning import install_tenant_schedules

    await install_tenant_schedules(client, settings)
    socket_mode = await start_socket_mode(settings, client)
    _start_release_sweep(client, settings)
    _start_bundle_watch(client, settings)
    _start_image_watch(client, settings)
    return socket_mode, start_approver_group_refresh(settings)


_BACKGROUND: set[asyncio.Task[None]] = set()


def _start_release_sweep(client: Client, settings: Any) -> None:
    from services.orchestration.release_sweep import run_release_sweep

    task = asyncio.create_task(run_release_sweep(client, settings))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def _start_bundle_watch(client: Client, settings: Any) -> None:
    from services.integration.tenant_config import active_tenant_config
    from services.orchestration.release_sweep import watch_bundle_activations

    def active_bundle() -> str:
        config = active_tenant_config()
        return config.active.id if config is not None and config.active is not None else ""

    task = asyncio.create_task(
        watch_bundle_activations(
            client, settings, active_bundle, interval=settings.tenant_config_refresh_seconds
        )
    )
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def _start_image_watch(client: Client, settings: Any) -> None:
    from services.orchestration.release_sweep import watch_image_tags

    task = asyncio.create_task(
        watch_image_tags(client, settings, interval=settings.image_watch_seconds)
    )
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def main() -> None:
    settings = get_settings()
    role = _resolve_role()
    namespaces = WorkflowNamespaces(settings) if role == WORKER_ROLE_WORKFLOW else None
    queues = [] if namespaces is not None else _task_queues(role, settings)
    service_name = f"workflow-worker.{role}"
    configure_tracing(service_name)
    configure_metrics(service_name)
    configure_logging(service_name)
    instrument_llm_tracing()
    install_litellm_header_propagation(settings.rebar_llm_base_url)
    from scripts.aws_clients import configure_aws_fips

    configure_aws_fips(settings)
    from database.schema_guard import wait_for_platform_schema

    await wait_for_platform_schema(settings.database_url)
    log.info(
        "connecting to Temporal at %s (ns=%s)",
        settings.temporal_host,
        process_namespace(settings),
    )
    client = await temporal_client.connect(
        settings.temporal_host,
        settings,
        interceptors=temporal_interceptors(),
    )

    if role in (WORKER_ROLE_REVIEW, WORKER_ROLE_ALL):
        from services.orchestration.review_signing import (
            audit_review_trust_root,
            review_signing_preflight,
        )

        review_signing_preflight(settings)
        change = await audit_review_trust_root(settings)
        if change is not None:
            log.info("recorded review trust-root change: %s", change)

    tenant_refresh_task = None
    index_checkout_task = None
    if role in (WORKER_ROLE_ACTIVITY, WORKER_ROLE_REVIEW, WORKER_ROLE_ALL):
        from services.orchestration.escalation_changes import (
            build_escalation_reporter,
            recorded_baseline,
        )
        from services.orchestration.tenant_pinning import (
            refresh_tenant_config,
            start_tenant_config,
        )

        tenant_config = start_tenant_config(
            settings, baseline=await recorded_baseline(settings.tenant)
        )
        report_escalation = None
        if role in (WORKER_ROLE_ACTIVITY, WORKER_ROLE_ALL):
            reporter = build_escalation_reporter(settings, tenant_config)
            await reporter.report_safely()
            report_escalation = reporter.report_safely
        active_bundle = tenant_config.active
        log.info(
            "serving tenant %s on config bundle %s",
            tenant_config.tenant,
            active_bundle.id if active_bundle else "none",
        )
        tenant_refresh_task = asyncio.create_task(
            refresh_tenant_config(
                tenant_config,
                settings.tenant_config_refresh_seconds,
                after=report_escalation,
            )
        )
    if role in (WORKER_ROLE_ACTIVITY, WORKER_ROLE_ALL):
        from services.integration.tickets.store_remote import tickets_store_preflight
        from services.orchestration.authorship import authorship_signing_preflight
        from services.orchestration.index_checkouts import keep_index_checkouts
        from services.orchestration.platform_escalation import platform_escalation_preflight

        platform_escalation_preflight()
        index_checkout_task = asyncio.create_task(keep_index_checkouts(settings))
        tickets_store_preflight(settings)
        authorship_signing_preflight(settings)
        await _scrub_workspace_credentials(settings.execution_workspace_root)

    if role in (WORKER_ROLE_ACTIVITY, WORKER_ROLE_REVIEW, WORKER_ROLE_ALL):
        from services.review.evidence import evidence_object_store_preflight

        evidence_object_store_preflight(settings)

    pool = None
    if namespaces is not None:
        pool = NamespaceWorkers(client, settings, namespaces)
        await pool.reconcile()
    workers = pool.workers if pool is not None else [build_worker(client, q, role) for q in queues]
    if role == WORKER_ROLE_ALL:
        from services.orchestration.task_queues import review_task_queue

        tenant_review_queue = review_task_queue(settings, settings.tenant)
        workers.append(build_worker(client, tenant_review_queue, WORKER_ROLE_REVIEW))
        queues.append(tenant_review_queue)

    log.info(
        "worker started on task queues %s (role=%s, build=%s)",
        queues,
        role,
        settings.agent_build_id,
    )
    heartbeat_task = None
    if settings.health_heartbeat_file:
        from services.healthcheck import heartbeat

        heartbeat_task = asyncio.create_task(
            heartbeat(
                Path(settings.health_heartbeat_file),
                interval=settings.health_heartbeat_interval_seconds,
                alive=lambda: all(worker_alive(worker) for worker in workers),
            )
        )
    watch_task = None
    if settings.aws_credentials_file:
        from services.aws_credentials import watch_credentials

        watch_task = asyncio.create_task(
            watch_credentials(
                Path(settings.aws_credentials_file),
                warn_seconds=settings.aws_credentials_warn_seconds,
            )
        )
    socket_mode, approver_group_task = await _start_current_slot_services(client, settings, role)
    runners = (
        [pool.serve(settings.tenant_config_refresh_seconds)]
        if pool is not None
        else _worker_runners(client, settings, role, workers, queues)
    )
    _shut_down_on_sigterm(workers)
    try:
        await asyncio.gather(*runners)
    finally:
        for task in (
            heartbeat_task,
            watch_task,
            tenant_refresh_task,
            index_checkout_task,
            approver_group_task,
        ):
            if task is not None:
                task.cancel()
        if socket_mode is not None:
            socket_mode.close()


if __name__ == "__main__":
    asyncio.run(main())
