"""Exit codes of the pinned-execution report the deploy step reads."""

from __future__ import annotations

from typing import cast

import pytest
from scripts import pinned_executions, release_namespaces
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

NAMESPACE_MISSING = RPCError("namespace not found", RPCStatusCode.NOT_FOUND, b"")
NAMESPACE_UNAVAILABLE = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")


async def _none(build_id: str) -> list[str]:
    return []


async def _two(build_id: str) -> list[str]:
    return ["draft-pr-ADP-1", "draft-pr-ADP-2"]


def test_a_build_without_pinned_executions_exits_zero(monkeypatch, capsys) -> None:
    monkeypatch.setattr(pinned_executions, "_pinned", _none)

    assert pinned_executions.main(["0.3.0.1"]) == 0
    assert "no running execution is pinned to 0.3.0.1" in capsys.readouterr().out


def test_a_build_with_pinned_executions_lists_them(monkeypatch, capsys) -> None:
    monkeypatch.setattr(pinned_executions, "_pinned", _two)

    assert pinned_executions.main(["0.3.0.1"]) == pinned_executions.PINNED_EXIT_CODE
    assert "draft-pr-ADP-2" in capsys.readouterr().out


def _checks(*results: list[str]):
    remaining = list(results)
    sleeps: list[float] = []

    async def query() -> list[str]:
        return remaining.pop(0)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return query, sleep, sleeps


async def test_a_run_that_finishes_before_the_next_check_needs_no_drain() -> None:
    query, sleep, _ = _checks(["intake-beta-run-1"], [])

    assert await pinned_executions.settled(query, sleep=sleep) == []


async def test_a_run_seen_by_two_consecutive_checks_is_pinned() -> None:
    query, sleep, sleeps = _checks(
        ["draft-pr-ADP-1", "intake-beta-run-1"], ["draft-pr-ADP-1"], ["draft-pr-ADP-1"]
    )

    assert await pinned_executions.settled(query, sleep=sleep) == ["draft-pr-ADP-1"]
    assert len(sleeps) == 2


async def test_no_pinned_run_returns_without_waiting() -> None:
    query, sleep, sleeps = _checks([])

    assert await pinned_executions.settled(query, sleep=sleep) == []
    assert sleeps == []


async def test_the_limit_returns_the_runs_the_last_two_checks_share() -> None:
    query, sleep, _ = _checks(["a", "b"], ["a", "c"], ["a", "d"])

    assert await pinned_executions.settled(
        query, sleep=sleep, poll_seconds=5, limit_seconds=10
    ) == ["a"]


async def test_the_limit_returns_the_last_check_when_the_last_two_share_no_run() -> None:
    query, sleep, _ = _checks(["a"], ["b"], ["c"])

    assert await pinned_executions.settled(
        query, sleep=sleep, poll_seconds=5, limit_seconds=10
    ) == ["c"]


async def test_every_pinned_execution_is_listed() -> None:
    from types import SimpleNamespace

    from services.orchestration.worker_versioning import pinned_executions as list_pinned

    class _Client:
        async def list_workflows(self, query):
            for index in range(25):
                yield SimpleNamespace(id=f"draft-pr-ADP-{index}", task_queue="agent-platform-adp")

    assert len(await list_pinned(cast(Client, _Client()), "agent-platform", "0.3.0.1")) == 25


def _namespaces(monkeypatch, pinned: dict[str, dict[str, str] | RPCError]) -> list[str]:
    connected: list[str] = []

    async def connect(target, settings, *, namespace=None, **options):
        assert namespace is not None
        connected.append(namespace)
        return namespace

    async def queues(client, deployment, build_id):
        queues_or_error = pinned[client]
        if isinstance(queues_or_error, RPCError):
            raise queues_or_error
        return queues_or_error

    tenants = [name.removeprefix("tenant-") for name in pinned if name != "platform"]
    monkeypatch.setattr(pinned_executions.temporal_client, "connect", connect)
    monkeypatch.setattr(pinned_executions, "pinned_execution_queues", queues)
    monkeypatch.setattr(release_namespaces, "registry_tenants", lambda settings: tenants)
    return connected


async def test_pinned_runs_are_listed_from_the_platform_and_each_tenant_namespace(
    monkeypatch,
) -> None:
    connected = _namespaces(
        monkeypatch,
        {
            "platform": {"intake-1": "agent-platform"},
            "tenant-adp": {"run-adp": "agent-platform-adp"},
            "tenant-beta": {},
        },
    )

    entries = await pinned_executions._pinned("0.3.0.1")

    assert connected == ["platform", "tenant-adp", "tenant-beta"]
    assert sorted(entries) == ["intake-1 agent-platform", "run-adp agent-platform-adp"]


async def test_a_tenant_namespace_that_does_not_exist_is_skipped(monkeypatch, capsys) -> None:
    _namespaces(
        monkeypatch,
        {
            "platform": {"intake-1": "agent-platform"},
            "tenant-new": NAMESPACE_MISSING,
            "tenant-adp": {"run-adp": "agent-platform-adp"},
        },
    )

    entries = await pinned_executions._pinned("0.3.0.1")

    assert sorted(entries) == ["intake-1 agent-platform", "run-adp agent-platform-adp"]
    assert "skipping the namespace tenant-new" in capsys.readouterr().out


@pytest.mark.parametrize(
    "pinned",
    [
        {"platform": {}, "tenant-adp": NAMESPACE_UNAVAILABLE},
        {"platform": NAMESPACE_MISSING, "tenant-adp": {}},
    ],
    ids=["tenant-unavailable", "platform-missing"],
)
async def test_other_namespace_errors_fail_the_check(monkeypatch, pinned) -> None:
    _namespaces(monkeypatch, pinned)

    with pytest.raises(RPCError):
        await pinned_executions._pinned("0.3.0.1")
