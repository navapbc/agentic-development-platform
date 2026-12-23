"""A tenant process obtains its model keys and reads its budget stop through the tenant broker."""

from __future__ import annotations

import pytest
from services.integration import model_keys
from services.integration.litellm_admin import (
    RUN_MODEL_BUDGET_EXCEEDED,
    TENANT_MODEL_BUDGET_EXCEEDED,
)
from tests.support import RUN_MODEL_KEY, broker_model_keys


class _RecordedSleep:
    def __init__(self) -> None:
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)


async def test_a_run_key_is_issued_once_and_held_for_the_cache_window(monkeypatch):
    requests: list[tuple[str, dict]] = []
    broker_model_keys(monkeypatch, requests)

    first = await model_keys.run_key("exec-1")
    second = await model_keys.run_key("exec-1")

    assert first == second == RUN_MODEL_KEY
    assert requests == [("/v1/run-keys", {"execution_id": "exec-1"})]


@pytest.mark.parametrize(
    ("budget", "reason"),
    [
        (
            {"team": {"spend": 1.0, "max_budget": 100.0}, "run": {"spend": 4.5, "max_budget": 4.5}},
            RUN_MODEL_BUDGET_EXCEEDED,
        ),
        (
            {
                "team": {"spend": 100.0, "max_budget": 100.0},
                "run": {"spend": 1.0, "max_budget": 4.5},
            },
            TENANT_MODEL_BUDGET_EXCEEDED,
        ),
    ],
)
async def test_a_spent_budget_the_broker_reads_is_the_budget_stop(monkeypatch, budget, reason):
    requests: list[tuple[str, dict]] = []
    broker_model_keys(monkeypatch, requests, budget=budget)

    assert await model_keys.budget_stop("exec-1", "pod exited 2") == reason
    assert requests == [("/v1/budget", {"execution_id": "exec-1"})]


async def test_a_refusal_message_decides_without_asking_the_broker(monkeypatch):
    requests: list[tuple[str, dict]] = []
    broker_model_keys(monkeypatch, requests)

    reason = await model_keys.budget_stop(
        "exec-1", "Budget has been exceeded! Team=acme Current cost: 1.0, Max budget: 0.5"
    )

    assert reason == TENANT_MODEL_BUDGET_EXCEEDED
    assert requests == []


async def test_budget_left_is_read_again_until_the_spend_settles(monkeypatch):
    requests: list[tuple[str, dict]] = []
    budget = {"team": {"spend": 1.0, "max_budget": 100.0}, "run": {"spend": 1.0, "max_budget": 4.5}}
    broker_model_keys(monkeypatch, requests, budget=budget)
    sleep = _RecordedSleep()

    assert await model_keys.budget_stop("exec-1", sleep=sleep) == ""
    assert sleep.slept == [5.0, 5.0, 5.0, 5.0]
    assert len(requests) == 5


async def test_a_budget_the_broker_does_not_answer_is_no_budget_stop(monkeypatch):
    from services.tenant_broker.client import BrokerRefused

    class _Unreachable:
        async def budget(self, execution_id: str = ""):
            raise BrokerRefused(0, "unreachable", "the tenant broker is unreachable")

    monkeypatch.setattr(model_keys, "_broker", _Unreachable)
    sleep = _RecordedSleep()

    assert await model_keys.budget_stop("exec-1", "pod exited 2", sleep=sleep) == ""
    assert sleep.slept == []
