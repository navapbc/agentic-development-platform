"""Exit codes of the pinned-execution report the deploy step reads."""

from __future__ import annotations

from scripts import pinned_executions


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
