from __future__ import annotations

import pytest
from scripts import replay_parked
from scripts.config import get_settings
from services.orchestration.worker_versioning import ReplayFailure

BUILD = "0.3.0.20261201000000"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):
    resolved = get_settings().model_copy(
        update={"worker_versioning_enabled": True, "agent_build_id": BUILD}
    )
    monkeypatch.setattr(replay_parked, "get_settings", lambda: resolved)
    return resolved


def _connect(monkeypatch: pytest.MonkeyPatch, failures=None, error: Exception | None = None):
    async def connect(hostport, settings):
        if error is not None:
            raise error
        return object()

    async def unreplayable(client, settings, build):
        return failures or []

    monkeypatch.setattr(replay_parked.temporal_client, "connect", connect)
    monkeypatch.setattr(replay_parked, "unreplayable_parked_runs", unreplayable)


def test_every_parked_run_replaying_exits_zero(monkeypatch, settings, capsys) -> None:
    _connect(monkeypatch)

    assert replay_parked.main([]) == 0
    assert f"every parked run replays on build {BUILD}" in capsys.readouterr().out


def test_a_parked_run_that_fails_replay_is_named_and_exits_non_zero(
    monkeypatch, settings, capsys
) -> None:
    _connect(
        monkeypatch,
        [ReplayFailure("adp-ADSER-37", "0.3.0.20261130000000", "Nondeterminism\nmore detail")],
    )

    assert replay_parked.main([]) == replay_parked.UNREPLAYABLE_EXIT_CODE
    out = capsys.readouterr().out
    assert "  adp-ADSER-37 0.3.0.20261130000000 Nondeterminism" in out
    assert "more detail" not in out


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
