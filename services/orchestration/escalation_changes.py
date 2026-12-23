"""Report a change to where a tenant's alerts go when its workers activate a new config bundle.

Each worker records the bundle it activates as the tenant's last activation, so a worker that
restarts compares against it and refuses a bundle that drops escalation.yaml. A change to the
watched escalation fields writes one audit event and alerts the platform administrators and the
tenant's previous Slack channel once, however many workers activate the bundle.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import structlog

from services.coordination.idempotency import SideEffectLedger, SideEffectRef
from services.integration.tenant_config import BundleIdentity, TenantConfig, pinned

ESCALATION_CONFIG_CHANGED = "ESCALATION_CONFIG_CHANGED"
ESCALATION_CHANGE_ALERT_TITLE = "Tenant alert destinations changed"
WATCHED_SLACK_FIELDS = (
    "channel",
    "organization_id",
    "app",
    "api_base_url",
    "content",
    "allowlist",
    "workspace_url",
)
ESCALATION_CHANGE_NEXT_STEP = (
    "Confirm with the tenant that it published this change. If nobody did, publish the earlier "
    "escalation.yaml with inv tenant-config-publish and review who can write the tenant's bundle."
)

log = structlog.get_logger("escalation_changes")


def escalation_fields(directory: Path) -> dict[str, Any] | None:
    """Return the watched fields of the bundle's escalation.yaml, or None when it holds none."""
    from services.integration.credentials import env_config_path, load_env_config
    from services.orchestration.escalation import ESCALATION_CONFIG

    with pinned(directory):
        if not env_config_path(ESCALATION_CONFIG).is_file():
            return None
        raw = load_env_config(ESCALATION_CONFIG)
    slack = raw.get("slack")
    slack = slack if isinstance(slack, Mapping) else {}
    return {
        "channels": raw.get("channels"),
        "slack": {name: slack.get(name) for name in WATCHED_SLACK_FIELDS},
    }


def changed_fields(old: dict[str, Any] | None, new: dict[str, Any] | None) -> list[str]:
    """Return the watched fields whose value differs, with escalation.yaml itself when added."""
    if old is None or new is None:
        return [] if old == new else ["escalation.yaml"]
    names = ["channels"] if old.get("channels") != new.get("channels") else []
    old_slack, new_slack = old.get("slack") or {}, new.get("slack") or {}
    return names + [
        f"slack.{name}"
        for name in WATCHED_SLACK_FIELDS
        if old_slack.get(name) != new_slack.get(name)
    ]


@dataclass(frozen=True)
class Activation:
    identity: BundleIdentity
    escalation: dict[str, Any] | None
    recorded_at: str = ""
    """When the tenant's workers recorded this activation, which tells a repeated change apart."""


@dataclass(frozen=True)
class EscalationChange:
    tenant: str
    old: Activation
    new: Activation

    @property
    def fields(self) -> list[str]:
        return changed_fields(self.old.escalation, self.new.escalation)


class Activations(Protocol):
    async def last(self, tenant: str) -> Activation | None: ...

    async def record(self, tenant: str, activation: Activation) -> None: ...


class PostgresActivations:
    def __init__(self) -> None:
        self._engine: Any = None

    def _get_engine(self) -> Any:
        if self._engine is None:
            from database.engine import shared_platform_engine

            self._engine = shared_platform_engine()
        return self._engine

    async def last(self, tenant: str) -> Activation | None:
        from database.models.schema import tenant_bundle_activations as table
        from sqlalchemy import select

        stmt = select(table.c.bundle, table.c.escalation, table.c.activated_at).where(
            table.c.tenant == tenant
        )
        async with self._get_engine().connect() as conn:
            row = (await conn.execute(stmt)).first()
        if row is None:
            return None
        return Activation(
            BundleIdentity.from_manifest(tenant, row.bundle),
            row.escalation,
            row.activated_at.isoformat(),
        )

    async def record(self, tenant: str, activation: Activation) -> None:
        from database.models.schema import tenant_bundle_activations as table
        from sqlalchemy import func
        from sqlalchemy.dialects.postgresql import insert

        values = {
            "bundle": activation.identity.to_manifest(),
            "escalation": activation.escalation,
        }
        stmt = (
            insert(table)
            .values(tenant=tenant, **values)
            .on_conflict_do_update(
                index_elements=[table.c.tenant], set_={**values, "activated_at": func.now()}
            )
        )
        async with self._get_engine().begin() as conn:
            await conn.execute(stmt)


async def recorded_baseline(tenant: str, activations: Activations | None = None) -> Any:
    """Return the bundle the tenant last activated, which a starting worker compares against."""
    last = await (activations or PostgresActivations()).last(tenant)
    return last.identity if last is not None else None


def escalation_change_key(change: EscalationChange) -> str:
    return f"{change.old.identity.id}:{change.new.identity.id}:{change.old.recorded_at}"


def escalation_change_ref(change: EscalationChange, recipient: str) -> SideEffectRef:
    return SideEffectRef(
        task_id=f"escalation-change@{change.tenant}",
        execution_id="",
        operation=f"escalation_change_{recipient}_alert",
        target=escalation_change_key(change),
    )


class AlertUndelivered(RuntimeError):
    """An alert whose destination is configured reached none of it, so the ledger releases it."""


class EscalationChangeReporter:
    """Compare the worker's active bundle with the tenant's last activation and report a change."""

    def __init__(
        self,
        *,
        config: TenantConfig,
        activations: Activations,
        notify: Callable[[EscalationChange], Awaitable[bool]],
    ) -> None:
        """``notify`` returns whether the change's alerts are settled, which they are not while
        another worker still sends one."""
        self._config = config
        self._activations = activations
        self._notify = notify

    async def report(self) -> None:
        active, path = self._config.active, self._config.active_path
        latest = self._config.latest
        if active is None or path is None or latest is None or latest.id != active.id:
            return
        tenant = self._config.tenant
        last = await self._activations.last(tenant)
        if last is not None and last.identity.id == active.id:
            return
        current = Activation(active, escalation_fields(path))
        if last is not None:
            change = EscalationChange(tenant, last, current)
            if change.fields and not await self._notify(change):
                return
        await self._activations.record(tenant, current)

    async def report_safely(self) -> None:
        try:
            await self.report()
        except Exception:  # noqa: BLE001
            log.warning(
                "escalation_change_report_failed", tenant=self._config.tenant, exc_info=True
            )


def _shown(value: Any) -> str:
    if value is None:
        return "unset"
    if isinstance(value, list | tuple):
        return ", ".join(str(item) for item in value) or "none"
    if isinstance(value, Mapping):
        return "; ".join(f"{key} {_shown(item)}" for key, item in sorted(value.items())) or "none"
    return str(value)


def _value(escalation: dict[str, Any] | None, name: str) -> Any:
    if escalation is None:
        return "no escalation.yaml"
    if name == "channels":
        return escalation.get("channels")
    return (escalation.get("slack") or {}).get(name.removeprefix("slack."))


def escalation_change_message(change: EscalationChange) -> Any:
    from services.integration.slack.messages import labeled_blocks
    from services.orchestration.notifications import AlertMessage

    changes = "\n".join(
        f"{name} from {_shown(_value(change.old.escalation, name))} to "
        f"{_shown(_value(change.new.escalation, name))}"
        for name in change.fields
    )
    lines = [
        ("Tenant", change.tenant),
        ("Bundles", f"from {change.old.identity.id} to {change.new.identity.id}"),
        ("Changed", changes),
        ("Next step", ESCALATION_CHANGE_NEXT_STEP),
    ]
    body = "\n".join(f"{label}: {value}" for label, value in lines if value)
    return AlertMessage(
        subject=f"[ADP] {ESCALATION_CHANGE_ALERT_TITLE} for {change.tenant}",
        body=body,
        issue_key="",
        slack_text=f"{ESCALATION_CHANGE_ALERT_TITLE} for {change.tenant}",
        slack_blocks=labeled_blocks(ESCALATION_CHANGE_ALERT_TITLE, lines, []),
    )


async def notify_escalation_change(
    change: EscalationChange, *, settings: Any, config: TenantConfig, ledger: SideEffectLedger
) -> bool:
    """Write the change's audit event, then alert the administrators and the previous channel.

    Each alert runs once through the ledger, and one that reaches none of its configured
    destinations raises, so the next pass sends it again. Return whether both are settled.
    """
    from services.integration.credentials import ConfigError
    from services.orchestration.escalation import EMAIL, JIRA
    from services.orchestration.notifications import (
        deliver_admin_alert,
        deliver_alert,
        tenant_slack,
    )
    from services.orchestration.platform_escalation import process_admin_destination
    from services.orchestration.temporal_activities.persistence import (
        AuditEvent,
        record_audit_event,
    )

    old, new = change.old.identity.id, change.new.identity.id
    await record_audit_event(
        AuditEvent(
            event_id=f"escalation-change:{change.tenant}:{escalation_change_key(change)}",
            task_id="",
            execution_id=f"tenant:{change.tenant}",
            event_type=ESCALATION_CONFIG_CHANGED,
            reason=", ".join(change.fields),
            artifact_hashes={"old": change.old.escalation, "new": change.new.escalation},
            correlation_ids={"tenant": change.tenant, "old_bundle": old, "new_bundle": new},
        )
    )
    message = escalation_change_message(change)

    async def alert_admins() -> dict[str, Any]:
        if process_admin_destination() is None:
            return {"delivered": []}
        delivered = await asyncio.to_thread(deliver_admin_alert, message, settings)
        if not delivered:
            raise AlertUndelivered("the change alert reached no administrator")
        return {"delivered": delivered}

    async def alert_previous_channel() -> dict[str, Any]:
        try:
            previous = await asyncio.to_thread(config.path_for, change.old.identity)
        except ConfigError:
            log.warning(
                "previous_bundle_unreadable", tenant=change.tenant, bundle=old, exc_info=True
            )
            return {"delivered": [], "unreadable": True}
        with pinned(previous, change.old.identity):
            if tenant_slack(settings) is None:
                return {"delivered": []}
            delivered = await asyncio.to_thread(
                deliver_alert, message, settings, skip=frozenset({JIRA, EMAIL})
            )
        if not delivered:
            raise AlertUndelivered("the change alert reached no channel of the replaced bundle")
        return {"delivered": delivered}

    outcomes = [
        await ledger.run_once(escalation_change_ref(change, "admin"), alert_admins),
        await ledger.run_once(escalation_change_ref(change, "previous"), alert_previous_channel),
    ]
    return not any(outcome.in_flight for outcome in outcomes)


def build_escalation_reporter(settings: Any, config: TenantConfig) -> EscalationChangeReporter:
    from services.coordination.idempotency import PostgresSideEffectLedger

    ledger = PostgresSideEffectLedger()

    async def _notify(change: EscalationChange) -> bool:
        return await notify_escalation_change(
            change, settings=settings, config=config, ledger=ledger
        )

    return EscalationChangeReporter(
        config=config, activations=PostgresActivations(), notify=_notify
    )
