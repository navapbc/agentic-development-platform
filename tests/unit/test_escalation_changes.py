from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from services.coordination.idempotency import InMemorySideEffectLedger
from services.integration.credentials import load_env_config
from services.integration.tenant_config import BundleIdentity, TenantConfig
from services.orchestration import notifications, platform_escalation
from services.orchestration.escalation_changes import (
    ESCALATION_CONFIG_CHANGED,
    Activation,
    EscalationChangeReporter,
    escalation_fields,
    notify_escalation_change,
)
from services.orchestration.temporal_activities import persistence
from tests.support import configure_tenant


def _escalation(channel: str) -> str:
    return f"config_version: 1\nchannels: [slack]\nslack:\n  channel: {channel}\n  app: shared\n"


class _Activations:
    def __init__(self) -> None:
        self.rows: dict[str, Activation] = {}
        self.recorded = 0

    async def last(self, tenant: str) -> Activation | None:
        return self.rows.get(tenant)

    async def record(self, tenant: str, activation: Activation) -> None:
        self.recorded += 1
        self.rows[tenant] = replace(activation, recorded_at=f"t{self.recorded}")


class _Tenant:
    """Two published bundles of tenant adp and the workers that activate the second one."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str) -> None:
        configure_tenant(monkeypatch, root / "env")
        self.old_dir, self.new_dir = root / "old", root / "new"
        self.old = BundleIdentity("adp", "s3", {"escalation": "v1"})
        self.new = BundleIdentity("adp", "s3", {"escalation": "v2"})
        for directory, text in ((self.old_dir, old), (self.new_dir, new)):
            directory.mkdir()
            (directory / "escalation.yaml").write_text(text)
        self.activations = _Activations()
        self.ledger = InMemorySideEffectLedger()
        self.config = SimpleNamespace(
            tenant="adp",
            active=self.new,
            latest=self.new,
            active_path=self.new_dir,
            path_for=lambda identity: self.old_dir if identity == self.old else self.new_dir,
        )
        self.audits: list = []
        self.admin_alerts: list = []
        self.previous_channel_alerts: list[str] = []
        self.poster_up = True

        async def audit(event):
            self.audits.append(event)
            return event.event_id

        def previous_channel(message, settings, skip=frozenset()):
            self.previous_channel_alerts.append(load_env_config("escalation")["slack"]["channel"])
            return ["slack"]

        def admins(message, settings):
            if not self.poster_up:
                return []
            self.admin_alerts.append(message)
            return ["admin_slack"]

        monkeypatch.setattr(persistence, "record_audit_event", audit)
        monkeypatch.setattr(notifications, "deliver_admin_alert", admins)
        monkeypatch.setattr(notifications, "deliver_alert", previous_channel)
        monkeypatch.setattr(notifications, "tenant_slack", lambda settings: object())
        monkeypatch.setattr(platform_escalation, "process_admin_destination", lambda: object())

    def last_activated(self, identity: BundleIdentity, directory: Path) -> None:
        self.activations.rows["adp"] = Activation(
            identity, escalation_fields(directory), recorded_at="t0"
        )

    def activate(self, identity: BundleIdentity, directory: Path) -> None:
        self.config.active = self.config.latest = identity
        self.config.active_path = directory

    def worker(self) -> EscalationChangeReporter:
        async def notify(change):
            return await notify_escalation_change(
                change,
                settings=SimpleNamespace(),
                config=cast(TenantConfig, self.config),
                ledger=self.ledger,
            )

        return EscalationChangeReporter(
            config=cast(TenantConfig, self.config), activations=self.activations, notify=notify
        )


async def test_a_channel_change_writes_the_audit_event_and_alerts_the_admins_and_the_old_channel(
    tmp_path, monkeypatch
):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-OLD"), _escalation("C-NEW"))
    tenant.last_activated(tenant.old, tenant.old_dir)

    await tenant.worker().report()
    await tenant.worker().report()

    [audit] = tenant.audits
    assert audit.event_type == ESCALATION_CONFIG_CHANGED
    assert audit.reason == "slack.channel"
    assert audit.artifact_hashes["old"]["slack"]["channel"] == "C-OLD"
    assert audit.artifact_hashes["new"]["slack"]["channel"] == "C-NEW"
    assert (audit.correlation_ids["old_bundle"], audit.correlation_ids["new_bundle"]) == (
        tenant.old.id,
        tenant.new.id,
    )
    [admin_alert] = tenant.admin_alerts
    assert "slack.channel from C-OLD to C-NEW" in admin_alert.body
    assert tenant.previous_channel_alerts == ["C-OLD"]
    assert tenant.activations.rows["adp"].identity == tenant.new


@pytest.mark.parametrize("earlier", ["unchanged", "none"])
async def test_an_activation_that_moves_no_alert_destination_sends_nothing(
    tmp_path, monkeypatch, earlier
):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-SAME"), _escalation("C-SAME"))
    if earlier == "unchanged":
        tenant.last_activated(tenant.old, tenant.old_dir)

    await tenant.worker().report()

    assert tenant.audits == [] and tenant.admin_alerts == []
    assert tenant.activations.rows["adp"].identity == tenant.new


async def test_a_change_made_again_after_a_revert_is_reported_again(tmp_path, monkeypatch):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-OLD"), _escalation("C-NEW"))
    tenant.last_activated(tenant.old, tenant.old_dir)

    await tenant.worker().report()
    tenant.activate(tenant.old, tenant.old_dir)
    await tenant.worker().report()
    tenant.activate(tenant.new, tenant.new_dir)
    await tenant.worker().report()

    assert [audit.reason for audit in tenant.audits] == ["slack.channel"] * 3
    assert len({audit.event_id for audit in tenant.audits}) == 3
    assert tenant.previous_channel_alerts == ["C-OLD", "C-NEW", "C-OLD"]


async def test_a_worker_holding_an_older_bundle_than_its_source_reports_nothing(
    tmp_path, monkeypatch
):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-NEW"), _escalation("C-OLD"))
    tenant.last_activated(tenant.old, tenant.old_dir)
    tenant.config.latest = BundleIdentity("adp", "s3", {"escalation": "v3"})

    await tenant.worker().report()

    assert tenant.audits == []
    assert tenant.activations.rows["adp"].identity == tenant.old


async def test_a_failed_report_is_retried_on_the_next_pass(tmp_path, monkeypatch):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-OLD"), _escalation("C-NEW"))
    tenant.last_activated(tenant.old, tenant.old_dir)
    failing = EscalationChangeReporter(
        config=cast(TenantConfig, tenant.config), activations=tenant.activations, notify=_raise
    )

    await failing.report_safely()
    await tenant.worker().report()

    assert len(tenant.audits) == 1
    assert tenant.activations.rows["adp"].identity == tenant.new


async def test_an_alert_that_reaches_no_administrator_is_sent_again_on_the_next_pass(
    tmp_path, monkeypatch
):
    tenant = _Tenant(tmp_path, monkeypatch, _escalation("C-OLD"), _escalation("C-NEW"))
    tenant.last_activated(tenant.old, tenant.old_dir)
    tenant.poster_up = False

    await tenant.worker().report_safely()
    assert tenant.activations.rows["adp"].identity == tenant.old
    tenant.poster_up = True
    await tenant.worker().report()

    assert len(tenant.admin_alerts) == 1
    assert tenant.previous_channel_alerts == ["C-OLD"]
    assert tenant.activations.rows["adp"].identity == tenant.new


async def _raise(change):
    raise RuntimeError("the database is unreachable")
