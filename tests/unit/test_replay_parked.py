from __future__ import annotations

import pytest
from scripts import replay_parked
from scripts.config import get_settings
from services.orchestration.worker_versioning import ReplayFailure
from temporalio.service import RPCError, RPCStatusCode

BUILD = "0.3.0.20261201000000"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):
    resolved = get_settings().model_copy(
        update={"worker_versioning_enabled": True, "agent_build_id": BUILD}
    )
    monkeypatch.setattr(replay_parked, "get_settings", lambda: resolved)
    return resolved


def _connect(
    monkeypatch: pytest.MonkeyPatch,
    failures: dict[str, list[ReplayFailure] | Exception] | None = None,
    error: Exception | None = None,
) -> list[str]:
    """Serve each namespace's replay failures, the platform's and those of tenants adp and beta."""
    by_namespace = failures if failures is not None else {}
    namespaces = ["platform", "tenant-adp", "tenant-beta"]
    connected: list[str] = []

    async def connect(hostport, settings, *, namespace: str = ""):
        if error is not None:
            raise error
        connected.append(namespace)
        return namespace

    async def unreplayable(client, settings, build):
        found = by_namespace.get(client, [])
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(replay_parked, "release_namespaces", lambda settings: namespaces)
    monkeypatch.setattr(replay_parked.temporal_client, "connect", connect)
    monkeypatch.setattr(replay_parked, "unreplayable_parked_runs", unreplayable)
    return connected


def test_every_parked_run_replaying_exits_zero(monkeypatch, settings, capsys) -> None:
    _connect(monkeypatch)

    assert replay_parked.main([]) == 0
    assert f"every parked run replays on build {BUILD}" in capsys.readouterr().out


def test_a_parked_run_that_fails_replay_is_named_and_exits_non_zero(
    monkeypatch, settings, capsys
) -> None:
    _connect(
        monkeypatch,
        {
            "platform": [
                ReplayFailure("intake-1", "0.3.0.20261130000000", "Nondeterminism\nmore detail")
            ]
        },
    )

    assert replay_parked.main([]) == replay_parked.UNREPLAYABLE_EXIT_CODE
    out = capsys.readouterr().out
    assert "  platform intake-1 0.3.0.20261130000000 Nondeterminism" in out
    assert "more detail" not in out


def test_a_tenant_run_that_fails_replay_refuses_the_release(monkeypatch, settings, capsys) -> None:
    connected = _connect(
        monkeypatch,
        {"tenant-adp": [ReplayFailure("adp-ADSER-37", "0.3.0.20261130000000", "Nondeterminism")]},
    )

    assert replay_parked.main([]) == replay_parked.UNREPLAYABLE_EXIT_CODE
    assert connected == ["platform", "tenant-adp", "tenant-beta"]
    assert (
        "  tenant-adp adp-ADSER-37 0.3.0.20261130000000 Nondeterminism" in capsys.readouterr().out
    )


def test_a_tenant_namespace_that_does_not_exist_is_skipped(monkeypatch, settings, capsys) -> None:
    _connect(
        monkeypatch,
        {"tenant-beta": RPCError("namespace tenant-beta not found", RPCStatusCode.NOT_FOUND, b"")},
    )

    assert replay_parked.main([]) == 0
    assert "skipping the namespace tenant-beta" in capsys.readouterr().out


def test_a_missing_platform_namespace_fails_closed(monkeypatch, settings, capsys) -> None:
    _connect(
        monkeypatch,
        {"platform": RPCError("namespace platform not found", RPCStatusCode.NOT_FOUND, b"")},
    )

    assert replay_parked.main([]) == replay_parked.UNREACHABLE_EXIT_CODE
    assert "namespace platform not found" in capsys.readouterr().out


def test_an_unreachable_temporal_fails_closed(monkeypatch, settings, capsys) -> None:
    _connect(monkeypatch, error=RuntimeError("connection refused"))

    assert replay_parked.main([]) == replay_parked.UNREACHABLE_EXIT_CODE
    assert "connection refused" in capsys.readouterr().out


def test_a_process_without_a_build_id_fails_closed(monkeypatch, settings, capsys) -> None:
    _connect(monkeypatch)
    monkeypatch.setattr(
        replay_parked, "get_settings", lambda: settings.model_copy(update={"agent_build_id": ""})
    )

    assert replay_parked.main([]) == replay_parked.UNREACHABLE_EXIT_CODE
    assert "no build ID" in capsys.readouterr().out
