"""Tests for the LiteLLM admin client, the team limits it applies, and the key usage it reads."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from services.integration.litellm_admin import (
    RUN_MODEL_BUDGET_EXCEEDED,
    TENANT_MODEL_BUDGET_EXCEEDED,
    LiteLLMAdminClient,
    LiteLLMAdminError,
    TeamLimits,
    apply_team_limits,
    classify_budget_refusal,
    derive_run_model_key,
    key_usage,
    revoke_run_model_key,
)
from tests.support import hermetic_settings

_MASTER = "sk-master-secret"


class _FakeLiteLLM:
    """An in-memory LiteLLM admin API that answers like the v1.109 proxy with a database."""

    def __init__(self) -> None:
        self.keys: dict[str, dict] = {}
        self.deleted: dict[str, dict] = {}
        self.teams: dict[str, dict] = {}
        self.spend_logs: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.failures: list[int] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {_MASTER}"
        body = json.loads(request.content) if request.content else {}
        params = dict(request.url.params)
        self.calls.append((request.method, request.url.path, body or params))
        if self.failures:
            return httpx.Response(self.failures.pop(0), json={"error": "busy"})
        route = (request.method, request.url.path)
        if route == ("POST", "/v2/key/info"):
            assert not request.url.query
            keys = body["keys"]
            found = [self.keys[key] for key in keys if key in self.keys]
            return httpx.Response(200, json={"key": keys, "info": found})
        if route == ("POST", "/key/generate"):
            if body["key"] in self.keys:
                return httpx.Response(400, json={"error": "duplicate key"})
            self.keys[body["key"]] = {**body, "spend": 0.0, "status": "active"}
            return httpx.Response(200, json={"key": body["key"]})
        if route == ("POST", "/key/update"):
            self.keys[body["key"]].update(body)
            return httpx.Response(200, json=body)
        if route == ("POST", "/key/delete"):
            key = body["keys"][0]
            if key not in self.keys:
                return httpx.Response(404, json={"detail": f"no key {key}"})
            self.deleted[key] = self.keys.pop(key)
            return httpx.Response(200, json={"deleted_keys": [key]})
        if route == ("GET", "/team/info"):
            team = self.teams.get(params["team_id"])
            if team is None:
                return httpx.Response(404, json={"detail": "team not found"})
            return httpx.Response(200, json={"team_id": params["team_id"], "team_info": team})
        if route == ("POST", "/team/new"):
            if body["team_id"] in self.teams:
                return httpx.Response(400, json={"error": "team already exists"})
            self.teams[body["team_id"]] = {**body, "spend": 0.0}
            return httpx.Response(200, json=body)
        if route == ("POST", "/team/update"):
            self.teams[body["team_id"]].update(body)
            return httpx.Response(200, json=body)
        if route == ("GET", "/spend/logs"):
            return httpx.Response(200, json=self.spend_logs.get(params["api_key"], []))
        return httpx.Response(404, json={"detail": "no route"})

    def routes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.calls]


async def _no_sleep(seconds: float) -> None:
    return None


@pytest.fixture
def server() -> _FakeLiteLLM:
    return _FakeLiteLLM()


@pytest.fixture
def client(server: _FakeLiteLLM) -> LiteLLMAdminClient:
    return LiteLLMAdminClient(
        "http://litellm:4000",
        _MASTER,
        transport=httpx.MockTransport(server.handle),
        sleep=_no_sleep,
    )


def _settings(**overrides):
    values = {
        "tenant": "acme",
        "litellm_master_key": _MASTER,
        "run_model_budget_usd": 4.5,
        "run_model_access_ttl_seconds": 3600,
    }
    values.update(overrides)
    return hermetic_settings(**values)


def test_the_run_key_is_stable_per_execution_and_distinct_across_executions():
    first = derive_run_model_key(_MASTER, "exec-1")

    assert first == derive_run_model_key(_MASTER, "exec-1")
    assert first != derive_run_model_key(_MASTER, "exec-2")
    assert first != derive_run_model_key("sk-other-master", "exec-1")
    assert first.startswith("sk-run-")
    assert len(first) >= 16
    assert first != _MASTER
    assert _MASTER not in first


async def test_deleting_a_key_that_is_gone_succeeds(server, client):
    assert await revoke_run_model_key("exec-9", settings=_settings(), client=client) is False


async def test_busy_answers_are_retried(server, client):
    server.failures = [429, 503]

    assert await client.team_info("acme") is None
    assert len(server.calls) == 3


async def test_retries_give_up_with_an_error(server, client):
    server.failures = [503, 503, 503]

    with pytest.raises(LiteLLMAdminError) as failed:
        await client.team_info("acme")

    assert failed.value.status == 503


async def test_an_unreachable_proxy_is_retried_then_reported():
    attempts: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        raise httpx.ConnectError("connection refused", request=request)

    client = LiteLLMAdminClient(
        "http://litellm:4000", _MASTER, transport=httpx.MockTransport(refuse), sleep=_no_sleep
    )

    with pytest.raises(LiteLLMAdminError, match="could not be reached"):
        await client.key_info("sk-run-x")
    assert len(attempts) == 3


async def test_the_key_lookup_carries_the_key_in_the_body_and_not_the_url(server, client):
    key = derive_run_model_key(_MASTER, "exec-1")
    server.keys[key] = {"key": key, "key_alias": "run-exec-1", "spend": 0.0}

    info = await client.key_info(key)

    assert info is not None
    assert info["key_alias"] == "run-exec-1"
    assert server.calls == [("POST", "/v2/key/info", {"keys": [key]})]


async def test_an_unknown_key_reads_as_absent(server, client):
    assert await client.key_info("sk-run-unknown-value") is None


async def test_errors_never_carry_the_master_key_or_the_run_key():
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=f"bad {_MASTER} {request.content.decode()}")

    client = LiteLLMAdminClient(
        "http://litellm:4000", _MASTER, transport=httpx.MockTransport(echo), sleep=_no_sleep
    )

    with pytest.raises(LiteLLMAdminError) as failed:
        await client.update_key(key="sk-run-secret-value", duration="60s")

    assert _MASTER not in str(failed.value)
    assert "sk-run-secret-value" not in str(failed.value)


async def test_the_team_is_created_with_the_configured_limits(server, client):
    limits = TeamLimits(max_budget=100.0, budget_duration="30d", rpm_limit=60, tpm_limit=0)

    await apply_team_limits(client, "acme", limits)

    team = server.teams["acme"]
    assert team["max_budget"] == 100.0
    assert team["budget_duration"] == "30d"
    assert team["rpm_limit"] == 60
    assert "tpm_limit" not in team


async def test_an_existing_team_is_brought_to_the_configured_limits(server, client):
    server.teams["acme"] = {"team_id": "acme", "max_budget": 5.0, "spend": 0.0}

    await apply_team_limits(client, "acme", TeamLimits(max_budget=50.0, budget_duration="7d"))

    assert server.teams["acme"]["max_budget"] == 50.0
    assert ("POST", "/team/new") not in server.routes()


def _team_updates(server: _FakeLiteLLM) -> list[dict]:
    return [body for method, path, body in server.calls if path == "/team/update"]


async def test_a_team_already_at_the_configured_limits_is_not_updated(server, client):
    server.teams["acme"] = {
        "team_id": "acme",
        "max_budget": 100.0,
        "budget_duration": "30d",
        "rpm_limit": 60,
        "tpm_limit": None,
        "spend": 0.0,
    }

    await apply_team_limits(
        client, "acme", TeamLimits(max_budget=100.0, budget_duration="30d", rpm_limit=60)
    )

    assert _team_updates(server) == []


async def test_a_changed_budget_is_sent_without_the_unchanged_duration(server, client):
    server.teams["acme"] = {
        "team_id": "acme",
        "max_budget": 100.0,
        "budget_duration": "30d",
        "spend": 0.0,
    }

    await apply_team_limits(client, "acme", TeamLimits(max_budget=150.0, budget_duration="30d"))

    assert _team_updates(server) == [{"team_id": "acme", "max_budget": 150.0}]


async def test_a_budget_set_back_to_zero_clears_the_budget_and_its_duration(server, client):
    server.teams["acme"] = {
        "team_id": "acme",
        "max_budget": 100.0,
        "budget_duration": "30d",
        "rpm_limit": 60,
        "spend": 0.0,
    }

    await apply_team_limits(client, "acme", TeamLimits(budget_duration="30d", rpm_limit=60))

    assert _team_updates(server) == [
        {"team_id": "acme", "max_budget": None, "budget_duration": None}
    ]
    assert server.teams["acme"]["max_budget"] is None
    assert server.teams["acme"]["budget_duration"] is None


async def test_a_rate_limit_set_back_to_zero_is_cleared(server, client):
    server.teams["acme"] = {"team_id": "acme", "rpm_limit": 60, "tpm_limit": 1000, "spend": 0.0}

    await apply_team_limits(client, "acme", TeamLimits(tpm_limit=1000))

    assert _team_updates(server) == [{"team_id": "acme", "rpm_limit": None}]


@pytest.mark.parametrize(
    ("failure_text", "reason"),
    [
        (
            "litellm.BadRequestError: Litellm_proxyException - Budget has been exceeded! "
            "Key=run-exec-1 (sk-...) Current cost: 0.1113832, Max budget: 0.005",
            RUN_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "Budget has been exceeded! Key=run-exec-1 Current cost: 0.0024, "
            "Estimated request cost: 0.109, Max budget: 0.005",
            RUN_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "ExceededBudget: Key over 1d budget. Spend=$0.0100, Limit=$0.01",
            RUN_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "Budget has been exceeded! Team=acme Current cost: 20.5, Max budget: 20.0",
            TENANT_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "Budget has been exceeded! Team=acme Current cost: 19.9, "
            "Estimated request cost: 0.4, Max budget: 20.0",
            TENANT_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "ExceededBudget: Team=acme over 30d budget. Spend=$20.0000, Limit=$20.00",
            TENANT_MODEL_BUDGET_EXCEEDED,
        ),
        (
            "Budget has been exceeded! User=u-1 in Team=acme Current cost: 3.0, Max budget: 2.0",
            "",
        ),
        ("Budget has been exceeded! TeamMember=u-1 Current cost: 3.0, Max budget: 2.0", ""),
        ("ExceededBudget: User=u-1 over budget. Spend=3.0, Budget=2.0", ""),
        ("Error code: 422 - {'detail': 'Unprocessable Entity'}", ""),
        ("", ""),
    ],
)
def test_a_refusal_message_names_the_budget(failure_text, reason):
    assert classify_budget_refusal(failure_text) == reason


async def test_key_usage_counts_the_answered_requests_the_proxy_logged_for_the_key(server, client):
    key = derive_run_model_key(_MASTER, "exec-1")
    token = hashlib.sha256(key.encode()).hexdigest()
    server.keys[key] = {"key": key, "spend": 0.30}
    cached = {"usage_object": {"prompt_tokens_details": {"cached_tokens": 40}}}
    server.spend_logs[token] = [
        {"spend": 0.25, "total_tokens": 100, "status": "success", "metadata": cached},
        {"spend": 0.10, "total_tokens": 50, "status": None, "metadata": {}},
        {"spend": 0.0, "total_tokens": 0, "status": "failure", "metadata": {}},
    ]

    usage = await key_usage(client, key)

    assert (usage.llm_calls, usage.tokens, usage.cache_read_tokens) == (2, 150, 40)
    assert usage.spend == pytest.approx(0.35)
    lookups = [(path, body) for _, path, body in server.calls if path == "/spend/logs"]
    assert lookups == [("/spend/logs", {"api_key": token})]
