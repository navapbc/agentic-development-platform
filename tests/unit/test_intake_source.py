"""Unit tests for the intake source flag and the per-source intake schedule."""

from __future__ import annotations

from datetime import timedelta

import pytest
import scripts.intake as intake
from scripts.intake import (
    IntakeSourceMismatch,
    install_schedule,
    intake_schedule_id,
    resolve_intake_source,
)
from temporalio.service import RPCError, RPCStatusCode
from tests.support import hermetic_settings


class _Handle:
    def __init__(self, client: _Client, schedule_id: str) -> None:
        self._client = client
        self._id = schedule_id

    async def delete(self) -> None:
        if self._id in self._client.failing:
            raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
        if self._id not in self._client.schedules:
            raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
        self._client.schedules.discard(self._id)
        self._client.deleted.append(self._id)


class _Client:
    def __init__(self, *existing: str, failing: tuple[str, ...] = ()) -> None:
        self.schedules = set(existing)
        self.failing = set(failing)
        self.created: list[tuple[str, str]] = []
        self.policies: list = []
        self.states: list = []
        self.deleted: list[str] = []

    def get_schedule_handle(self, schedule_id: str) -> _Handle:
        return _Handle(self, schedule_id)

    async def create_schedule(self, schedule_id: str, schedule) -> None:
        if schedule_id in self.schedules:
            raise RuntimeError("schedule already exists")
        self.schedules.add(schedule_id)
        self.created.append((schedule_id, schedule.action.id))
        self.policies.append(schedule.policy)
        self.states.append(schedule.state)


@pytest.fixture
def rebar_settings(monkeypatch):
    settings = hermetic_settings(ticket_backend="rebar")
    monkeypatch.setattr(intake, "get_settings", lambda: settings)
    return settings


def test_schedule_id_names_the_source():
    settings = hermetic_settings()
    assert intake_schedule_id(settings, "rebar") == "rebar-intake"
    assert intake_schedule_id(settings, "jira") == "jira-intake"


def test_schedule_id_honors_an_explicit_override():
    settings = hermetic_settings(intake_schedule_id="custom-intake")
    assert intake_schedule_id(settings, "rebar") == "custom-intake"


def test_source_defaults_to_the_ticket_backend():
    assert resolve_intake_source(None, hermetic_settings(ticket_backend="rebar")) == "rebar"
    assert resolve_intake_source(None, hermetic_settings()) == "jira"


def test_source_matching_the_ticket_backend_is_accepted():
    assert resolve_intake_source("REBAR", hermetic_settings(ticket_backend="rebar")) == "rebar"


def test_source_other_than_the_ticket_backend_is_refused():
    with pytest.raises(IntakeSourceMismatch) as excinfo:
        resolve_intake_source("jira", hermetic_settings(ticket_backend="rebar"))
    assert "TICKET_BACKEND is rebar" in str(excinfo.value)


async def test_install_creates_the_source_schedule(rebar_settings):
    client = _Client()
    assert await install_schedule("rebar", client=client) == 0
    assert client.created == [("rebar-intake", "rebar-intake-run")]
    assert client.schedules == {"rebar-intake"}


async def test_a_missed_run_starts_at_most_once_after_temporal_returns(rebar_settings):
    client = _Client()
    await install_schedule("rebar", client=client)
    interval = timedelta(seconds=rebar_settings.intake_schedule_interval_seconds)
    assert client.policies[0].catchup_window == interval


async def test_install_replaces_an_existing_source_schedule(rebar_settings):
    client = _Client("rebar-intake")
    await install_schedule("rebar", client=client)
    assert client.deleted == ["rebar-intake"]
    assert client.schedules == {"rebar-intake"}


async def test_install_removes_the_inactive_source_schedule(rebar_settings, capsys):
    client = _Client("jira-intake")
    await install_schedule("rebar", client=client)
    assert client.schedules == {"rebar-intake"}
    assert "removed schedule 'jira-intake'" in capsys.readouterr().out


async def test_install_propagates_an_error_other_than_not_found(rebar_settings):
    client = _Client("jira-intake", failing=("jira-intake",))
    with pytest.raises(RPCError):
        await install_schedule("rebar", client=client)


@pytest.fixture
def disables(monkeypatch):
    from services.orchestration.tenant_jobs import PostgresTenantPauses, TenantDisable

    marked: dict[str, TenantDisable] = {}

    async def disabled(self, tenant: str) -> TenantDisable | None:
        return marked.get(tenant)

    monkeypatch.setattr(PostgresTenantPauses, "disabled", disabled)
    return marked


@pytest.fixture
def tenant_settings(monkeypatch, disables):
    settings = hermetic_settings(ticket_backend="rebar", tenant="adp")
    monkeypatch.setattr(intake, "get_settings", lambda: settings)
    return settings


async def test_a_tenant_owns_its_schedule_on_its_queue_and_retires_the_untenanted_ones(
    tenant_settings,
):
    client = _Client("rebar-intake", "jira-intake", "jira-intake-adp", "rebar-intake-payments")

    await install_schedule("rebar", client=client)

    assert client.created == [("rebar-intake-adp", "rebar-intake-adp-run")]
    assert client.schedules == {"rebar-intake-adp", "rebar-intake-payments"}


async def test_the_tenant_schedule_starts_runs_on_the_tenant_queue(monkeypatch, tenant_settings):
    started = []

    class _Recording(_Client):
        async def create_schedule(self, schedule_id, schedule):
            started.append(schedule.action.task_queue)
            await super().create_schedule(schedule_id, schedule)

    await install_schedule("rebar", client=_Recording())

    assert started == [f"{tenant_settings.temporal_task_queue}-adp"]


async def test_the_deploy_retires_only_the_untenanted_schedules(monkeypatch, capsys):
    import scripts.schedules as schedules

    settings = hermetic_settings()
    monkeypatch.setattr(schedules, "get_settings", lambda: settings)
    client = _Client("jira-intake", settings.reap_schedule_id, "rebar-intake-adp")

    removed = await schedules.retire_untenanted(client)

    assert sorted(removed) == sorted(["jira-intake", settings.reap_schedule_id])
    assert client.schedules == {"rebar-intake-adp"}
    assert "removed the untenanted schedule 'jira-intake'" in capsys.readouterr().out


async def test_a_source_that_cannot_authenticate_installs_its_schedule_paused(
    monkeypatch, tenant_settings, capsys
):
    import services.integration.intake_readiness as readiness

    monkeypatch.setattr(readiness, "intake_blocker", lambda source, settings: "no token")
    client = _Client()

    await install_schedule("rebar", client=client)

    assert client.states[0].paused
    assert client.states[0].note == "paused because no token"
    assert "is paused because no token" in capsys.readouterr().out


async def test_a_source_that_authenticates_installs_its_schedule_running(tenant_settings):
    client = _Client()

    await install_schedule("rebar", client=client)

    assert not client.states[0].paused


async def test_a_worker_start_for_a_disabled_tenant_installs_its_schedule_paused(
    tenant_settings, disables
):
    from datetime import UTC, datetime

    from services.orchestration.tenant_jobs import TenantDisable

    disables["adp"] = TenantDisable("adp", "platform-admin", datetime(2026, 12, 14, tzinfo=UTC))
    client = _Client()

    await install_schedule("rebar", client=client)

    assert client.states[0].paused
    assert client.states[0].note == "paused because the platform administrators disabled tenant adp"


async def test_a_worker_start_for_a_disabled_tenant_installs_its_reap_schedule_paused(
    monkeypatch, disables
):
    from datetime import UTC, datetime

    import scripts.reap as reap
    from services.orchestration.tenant_jobs import TenantDisable

    settings = hermetic_settings(tenant="adp")
    monkeypatch.setattr(reap, "get_settings", lambda: settings)
    disables["adp"] = TenantDisable("adp", "platform-admin", datetime(2026, 12, 14, tzinfo=UTC))
    client = _Client()

    await reap.install_schedule(client=client)

    assert client.states[0].paused
    assert client.states[0].note == "paused because the platform administrators disabled tenant adp"
