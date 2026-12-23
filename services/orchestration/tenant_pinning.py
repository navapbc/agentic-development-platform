"""Pin each run's activities to its tenant config bundle and bind the run's repository.

The first activity of a run, record_manifest, records the identity of the bundle active when it
runs. This interceptor reads that identity once per run and has every later activity of the run
read that bundle's copy, so a bundle published while the run is in flight changes nothing the
run reads. A Redo pins the bundle active at the Redo under a new pin epoch, which the workflow
sends as a header on every activity and child workflow it starts after the Redo. The activities
that decide a Redo read the active bundle, so they run when the run's pinned bundle can no longer
be fetched, as for a local bundle directory edited before the worker restarted. The activities
that record, alert, and settle a run's state fall back to the active bundle when the pinned one
cannot be fetched, so such a run still records its decisions and failure. An activity of
a run that has not recorded its manifest, such as intake, reads the bundle active when it
starts, for its whole duration. The repository named in the activity input is bound for the
activity, so profile lookups resolve that repository's runtime profile. The image digests recorded
for the run's pin epoch are bound beside its bundle, so every pod the activity builds pulls them.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from temporalio import workflow
from temporalio.converter import PayloadConverter
from temporalio.exceptions import ApplicationError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    ExecuteWorkflowInput,
    StartActivityInput,
    StartChildWorkflowInput,
    StartLocalActivityInput,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
    WorkflowOutboundInterceptor,
)
from temporalio.worker import Interceptor as WorkerInterceptor

from services.integration.credentials import ConfigError
from services.integration.image_resolution import bound_digests
from services.integration.runtime_profiles import bound_repository
from services.integration.tenant_config import (
    BundleIdentity,
    BundleUnavailableError,
    TenantConfig,
    configure,
    pinned,
)
from services.orchestration.temporal_activities.redo import admit_approval, adopt_redo, redo_offer

if TYPE_CHECKING:
    from services.coordination.manifest import RecordedPin

log = logging.getLogger(__name__)

Lookup = Callable[[str, int], Awaitable["RecordedPin | None"]]
_CACHE_SIZE = 512
TENANT_MISMATCH = "TenantMismatch"
PIN_EPOCH_HEADER = "adp-pin-epoch"
PIN_EPOCH_ATTRIBUTE = "_pin_epoch"
"""The attribute of a workflow instance that holds the pin epoch its activities read."""
_ACTIVE_BUNDLE_ACTIVITIES = frozenset({redo_offer, adopt_redo, admit_approval})
_BOOKKEEPING_ACTIVITIES = frozenset(
    {
        "record_audit_event",
        "persist_execution_state",
        "alert_human_intervention",
        "settle_park_posts",
        "refresh_park_buttons",
        "delete_run_model_key",
    }
)


def _activity_name(fn: Any) -> str:
    definition = getattr(fn, "__temporal_activity_definition", None)
    return definition.name if definition is not None else ""


def _value(holder: Any, name: str) -> str:
    value = holder.get(name) if isinstance(holder, dict) else getattr(holder, name, "")
    return str(value) if value else ""


def _field(args: Sequence[Any], name: str) -> str:
    """Return the first value of name in the activity input, at the top level or in its context."""
    for arg in args:
        context = arg.get("context") if isinstance(arg, dict) else getattr(arg, "context", None)
        for holder in (arg, context):
            if holder is not None and (value := _value(holder, name)):
                return value
    return ""


def _execution_id(args: Sequence[Any]) -> str:
    return _field(args, "execution_id")


def _header_epoch(headers: Any) -> int:
    payload = (headers or {}).get(PIN_EPOCH_HEADER)
    if payload is None:
        return 0
    try:
        return int(PayloadConverter.default.from_payload(payload, int))
    except Exception:  # noqa: BLE001  an unreadable header reads the run's first pin
        return 0


async def _recorded_pin(execution_id: str, epoch: int) -> RecordedPin | None:
    from services.coordination.manifest import recorded_pin

    return await recorded_pin(execution_id, epoch=epoch)


@dataclass(frozen=True)
class RunPin:
    identity: BundleIdentity | None
    image_digests: Mapping[str, str]


class TenantConfigInterceptor(WorkerInterceptor):
    def __init__(self, config: TenantConfig, lookup: Lookup = _recorded_pin) -> None:
        self.config = config
        self._lookup = lookup
        self._pins: OrderedDict[tuple[str, int], RunPin] = OrderedDict()

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _PinnedActivityInbound(next, self)

    async def run_pin(self, execution_id: str, epoch: int = 0) -> RunPin | None:
        if not execution_id:
            return None
        key = (execution_id, epoch)
        if key in self._pins:
            self._pins.move_to_end(key)
            return self._pins[key]
        recorded = await self._lookup(execution_id, epoch)
        if recorded is None:
            return None
        pin = RunPin(BundleIdentity.from_pin(recorded), dict(recorded.image_digests))
        self._pins[key] = pin
        while len(self._pins) > _CACHE_SIZE:
            self._pins.popitem(last=False)
        return pin


class _PinnedActivityInbound(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, owner: TenantConfigInterceptor) -> None:
        super().__init__(next)
        self._owner = owner

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        config = self._owner.config
        pin = None
        if input.fn not in _ACTIVE_BUNDLE_ACTIVITIES:
            pin = await self._owner.run_pin(_execution_id(input.args), _header_epoch(input.headers))
        identity = pin.identity if pin is not None else None
        digests = pin.image_digests if pin is not None else {}
        if identity is None:
            identity, path = config.active, config.active_path
        else:
            try:
                path = await asyncio.to_thread(config.path_for, identity)
            except BundleUnavailableError:
                name = _activity_name(input.fn)
                if name not in _BOOKKEEPING_ACTIVITIES:
                    raise
                log.warning(
                    "bundle %s pinned by run %s is unavailable, so %s reads the active bundle",
                    identity.id,
                    _execution_id(input.args),
                    name,
                )
                identity, path = config.active, config.active_path
            except ConfigError as exc:
                raise ApplicationError(str(exc), type=TENANT_MISMATCH, non_retryable=True) from exc
        with (
            pinned(path, identity),
            bound_repository(_field(input.args, "repo")),
            bound_digests(digests),
        ):
            return await super().execute_activity(input)


class PinEpochInterceptor(WorkerInterceptor):
    """Send a workflow's pin epoch on the activities and child workflows it starts.

    A child workflow passes the epoch it was started with on to what it starts in turn.
    """

    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[WorkflowInboundInterceptor]:
        return _PinEpochWorkflowInbound


class _PinEpochWorkflowInbound(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        self._outbound = _PinEpochWorkflowOutbound(outbound)
        super().init(self._outbound)

    async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
        self._outbound.inherited = _header_epoch(input.headers)
        return await super().execute_workflow(input)


class _PinEpochWorkflowOutbound(WorkflowOutboundInterceptor):
    inherited = 0

    def _headers(self, headers: Any) -> Any:
        epoch = max(self.inherited, int(getattr(workflow.instance(), PIN_EPOCH_ATTRIBUTE, 0) or 0))
        if not epoch:
            return headers
        return {**(headers or {}), PIN_EPOCH_HEADER: PayloadConverter.default.to_payload(epoch)}

    def start_activity(self, input: StartActivityInput) -> Any:
        input.headers = self._headers(input.headers)
        return super().start_activity(input)

    def start_local_activity(self, input: StartLocalActivityInput) -> Any:
        input.headers = self._headers(input.headers)
        return super().start_local_activity(input)

    async def start_child_workflow(self, input: StartChildWorkflowInput) -> Any:
        input.headers = self._headers(input.headers)
        return await super().start_child_workflow(input)


def _alert_rejected(identity: BundleIdentity, reason: str) -> None:
    from services.orchestration.notifications import AlertMessage, deliver_alert

    deliver_alert(
        AlertMessage(
            subject=f"Config bundle {identity.id} of tenant {identity.tenant} was refused",
            body=(
                f"The workers refused config bundle {identity.id} of tenant {identity.tenant}. "
                "A worker that holds a valid bundle of the tenant keeps it active, and a worker "
                f"that holds none does not start until a valid bundle replaces this one.\n{reason}"
            ),
            issue_key="",
        )
    )


async def install_tenant_schedules(client: Any, settings: Any) -> None:
    """Register this tenant's intake and reap schedules on its task queue."""
    from scripts.intake import install_schedule as install_intake_schedule
    from scripts.intake import resolve_intake_source
    from scripts.reap import install_schedule as install_reap_schedule

    await install_reap_schedule(client)
    await install_intake_schedule(resolve_intake_source(None, settings), client)


def start_tenant_config(settings: Any, baseline: BundleIdentity | None = None) -> TenantConfig:
    """Load the worker's tenant config, refusing to start without a tenant or a valid bundle.

    ``baseline`` is the bundle the tenant last activated, which the first bundle must not drop
    escalation.yaml from.
    """
    if not settings.tenant:
        raise ConfigError(
            "TENANT is not set. Every activity worker serves one tenant, and there is no default."
        )
    return configure(settings, on_rejected=_alert_rejected, baseline=baseline)


async def refresh_tenant_config(
    config: TenantConfig,
    interval_seconds: float,
    after: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Check the tenant's source for a new bundle every interval, forever.

    ``after`` runs after each check that read the source, so it sees the bundle the check left
    active.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(config.refresh)
        except Exception:  # noqa: BLE001  a failed check keeps the active bundle
            log.warning(
                "could not refresh the config bundle of tenant %s", config.tenant, exc_info=True
            )
            continue
        if after is not None:
            await after()
