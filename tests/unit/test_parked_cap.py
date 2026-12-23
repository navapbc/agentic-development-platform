from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from services.coordination.idempotency import InMemorySideEffectLedger
from services.orchestration.notifications import SlackPostRef
from services.orchestration.parked_cap import (
    ParkedRun,
    ParkedRunCap,
    build_parked_cap,
    park_link,
    parked_cap_message,
    parked_cap_reason,
)


class _Runs:
    def __init__(self, count: int) -> None:
        self.count = count
        self.lists = 0

    async def list_parked_runs(self) -> list[ParkedRun]:
        self.lists += 1
        return [ParkedRun(f"exec-{n}", f"ADSER-{n}", f"wf-{n}") for n in range(self.count)]


class _Episodes:
    def __init__(self) -> None:
        self.open_episodes: dict[str, str] = {}
        self.opened = 0

    async def open(self, tenant: str) -> str:
        if tenant not in self.open_episodes:
            self.opened += 1
            self.open_episodes[tenant] = f"episode-{self.opened}"
        return self.open_episodes[tenant]

    async def close(self, tenant: str) -> None:
        self.open_episodes.pop(tenant, None)


class _Tenant:
    def __init__(self, parked: int, *, cap: int = 2) -> None:
        self.runs = _Runs(parked)
        self.episodes = _Episodes()
        self.ledger = InMemorySideEffectLedger()
        self.cap = cap
        self.alerts: list[list[str]] = []
        self.fail_alert = False

    async def _alert(self, parked, cap):
        if self.fail_alert:
            raise RuntimeError("slack down")
        self.alerts.append([run.task_id for run in parked])
        return {}

    async def intake_pass(self) -> str:
        cap = ParkedRunCap(
            tenant="adp",
            cap=self.cap,
            runs=self.runs,
            episodes=self.episodes,
            ledger=self.ledger,
            alert=self._alert,
        )
        return await cap.admit()


async def test_parked_runs_below_the_cap_admit_intake_without_an_alert():
    tenant = _Tenant(parked=1)

    assert await tenant.intake_pass() == ""
    assert tenant.alerts == []


async def test_reaching_the_cap_defers_intake_and_alerts_once_per_episode():
    tenant = _Tenant(parked=2)

    assert await tenant.intake_pass() == parked_cap_reason(2, 2)
    assert await tenant.intake_pass() == parked_cap_reason(2, 2)
    tenant.runs.count = 3
    await tenant.intake_pass()

    assert tenant.alerts == [["ADSER-0", "ADSER-1"]]


async def test_dropping_below_the_cap_and_reaching_it_again_alerts_again():
    tenant = _Tenant(parked=2)
    await tenant.intake_pass()

    tenant.runs.count = 1
    assert await tenant.intake_pass() == ""
    tenant.runs.count = 2
    await tenant.intake_pass()

    assert len(tenant.alerts) == 2


async def test_a_failed_alert_still_defers_and_retries_on_the_next_pass():
    tenant = _Tenant(parked=2)
    tenant.fail_alert = True

    assert await tenant.intake_pass() == parked_cap_reason(2, 2)
    tenant.fail_alert = False
    await tenant.intake_pass()

    assert len(tenant.alerts) == 1


async def test_a_pass_lists_the_parked_runs_once_for_every_candidate():
    tenant = _Tenant(parked=2)
    cap = ParkedRunCap(
        tenant="adp",
        cap=2,
        runs=tenant.runs,
        episodes=tenant.episodes,
        ledger=tenant.ledger,
        alert=tenant._alert,
    )

    await cap.admit()
    await cap.admit()

    assert tenant.runs.lists == 1


def test_the_alert_lists_each_parked_run_with_its_park_post_link():
    since = datetime(2026, 12, 14, 6, 30, tzinfo=UTC)
    parked = [ParkedRun("exec-1", "ADSER-37", "wf-1", since), ParkedRun("exec-2", "ADSER-38", "")]
    link = park_link(SlackPostRef(channel="C123", ts="1765693800.000100"), "slack.com")

    message = parked_cap_message("adp", parked, 2, {"exec-1": link})

    assert link == "https://slack.com/archives/C123/p1765693800000100"
    assert "Parked runs: 2 of MAX_PARKED_RUNS 2" in message.body
    assert f"ADSER-37 parked since 2026-12-14 06:30 UTC {link}" in message.body
    assert "ADSER-38" in message.body


@pytest.mark.parametrize(("tenant", "cap"), [("", 8), ("adp", 0)])
def test_no_cap_is_built_without_a_tenant_or_with_the_cap_off(tenant, cap):
    settings = SimpleNamespace(tenant=tenant, max_parked_runs=cap)

    assert build_parked_cap(settings, InMemorySideEffectLedger()) is None
