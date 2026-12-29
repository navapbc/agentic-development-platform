"""Hermetic tests for LLM gateway Langfuse metadata and usage reconciliation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from observability import (
    attributes as attrs,
)
from observability import (
    configure_tracing,
    force_flush,
    langfuse_request_metadata,
    reconcile_usage,
    reset_for_testing,
    token_cost_usd,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tests.support import (
    RUN_MODEL_KEY,
    SERVICE_MODEL_KEY,
    broker_model_keys,
    capture_evidence,
)

_LITELLM_CONFIG = (
    Path(__file__).resolve().parents[2] / "config" / "platform" / "litellm-config.yaml"
)


def test_metadata_carries_execution_stage_and_version() -> None:
    metadata = langfuse_request_metadata(
        execution_id="exec-1",
        task_id="TASK-1",
        stage="plan",
        prompt_version="v3",
    )
    assert metadata["generation_name"] == "plan"
    assert metadata["version"] == "v3"
    assert metadata["session_id"] == "exec-1"
    assert metadata["trace_metadata"] == {"execution_id": "exec-1", "task_id": "TASK-1"}
    assert "execution_id:exec-1" in metadata["tags"]
    assert "stage:plan" in metadata["tags"]


def test_metadata_is_empty_without_identifiers() -> None:
    assert langfuse_request_metadata() == {}


def test_reconcile_usage_matches_and_reports_diffs() -> None:
    generations = [
        {"prompt_tokens": 10, "completion_tokens": 5, "cost_usd": 0.01},
        {"prompt_tokens": 20, "completion_tokens": 7, "cost_usd": 0.02},
    ]
    ok = reconcile_usage(generations, prompt_tokens=30, completion_tokens=12, cost_usd=0.03)
    assert ok.ok is True

    off = reconcile_usage(generations, prompt_tokens=29, completion_tokens=12, cost_usd=0.03)
    assert off.ok is False
    assert off.prompt_token_diff == 1


def test_litellm_config_enables_the_langfuse_callback() -> None:
    config = yaml.safe_load(_LITELLM_CONFIG.read_text())
    assert "langfuse_otel" in config["litellm_settings"]["callbacks"]


class _FakeResponse:
    def __init__(self, data: dict, status_code: int = 200) -> None:
        self._data = data
        self.status_code = status_code
        self.text = ""

    def json(self) -> dict:
        return self._data


class _Httpx:
    """The httpx module as the activity sees it, with the gateway client replaced, so the broker
    client keeps the module's own."""

    def __init__(self, client) -> None:
        self.AsyncClient = client

    def __getattr__(self, name: str):
        return getattr(httpx, name)


class _FakeClient:
    def __init__(self, captured: dict, data: dict) -> None:
        self._captured = captured
        self._data = data

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False

    async def post(self, url: str, json: dict, headers: dict) -> _FakeResponse:
        self._captured["json"] = json
        self._captured["headers"] = headers
        return _FakeResponse(self._data)


@pytest.fixture(autouse=True)
def _tenant_broker(monkeypatch) -> list[tuple[str, dict]]:
    requests: list[tuple[str, dict]] = []
    broker_model_keys(monkeypatch, requests)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("execution_id", "key", "broker_request"),
    [
        ("exec-7", RUN_MODEL_KEY, ("/v1/run-keys", {"execution_id": "exec-7"})),
        (None, SERVICE_MODEL_KEY, ("/v1/service-key", {})),
    ],
)
async def test_invoke_model_presents_the_run_key_with_an_execution_and_the_service_key_without(
    monkeypatch, _tenant_broker, execution_id, key, broker_request
) -> None:
    from services.orchestration.temporal_activities import bedrock

    captured: dict = {}
    answer = {"choices": [{"message": {"content": "ok"}}], "model": "m", "usage": {}}
    monkeypatch.setattr(bedrock, "httpx", _Httpx(lambda **_: _FakeClient(captured, answer)))
    capture_evidence(monkeypatch)

    await bedrock.invoke_model(
        bedrock.ModelRequest(logical_model="planning-model", prompt="hi", execution_id=execution_id)
    )

    assert captured["headers"] == {"Authorization": f"Bearer {key}"}
    assert _tenant_broker == [broker_request]


@pytest.mark.asyncio
async def test_invoke_model_sends_metadata_and_stamps_the_span(monkeypatch) -> None:
    from services.orchestration.temporal_activities import bedrock

    reset_for_testing()
    memory = InMemorySpanExporter()
    assert configure_tracing("gateway-test", exporter=memory) is True

    captured: dict = {}
    response_data = {
        "choices": [{"message": {"content": "ok"}}],
        "model": "bedrock/claude-x",
        "usage": {"prompt_tokens": 11, "completion_tokens": 4},
    }
    monkeypatch.setattr(bedrock, "httpx", _Httpx(lambda **_: _FakeClient(captured, response_data)))
    capture_evidence(monkeypatch)

    result = await bedrock.invoke_model(
        bedrock.ModelRequest(
            logical_model="planning-model",
            prompt="hello",
            execution_id="exec-9",
            task_id="TASK-9",
            stage="plan",
            prompt_version="v2",
        )
    )
    assert result.model_id == "bedrock/claude-x"

    metadata = captured["json"]["metadata"]
    assert metadata["session_id"] == "exec-9"
    assert metadata["generation_name"] == "plan"
    assert metadata["version"] == "v2"

    force_flush()
    span = next(s for s in memory.get_finished_spans() if s.name == "llm.invoke")
    assert span.attributes is not None
    assert span.attributes[attrs.EXECUTION_ID] == "exec-9"
    assert span.attributes[attrs.STAGE] == "plan"
    assert span.attributes[attrs.GEN_AI_RESPONSE_MODEL] == "bedrock/claude-x"
    assert span.attributes[attrs.GEN_AI_USAGE_INPUT_TOKENS] == 11
    reset_for_testing()


@pytest.mark.asyncio
async def test_invoke_model_refuses_an_answer_cut_off_at_max_tokens(monkeypatch) -> None:
    from services.orchestration.temporal_activities import bedrock
    from temporalio.exceptions import ApplicationError

    response_data = {
        "choices": [{"message": {"content": "# Plan\n\n1. **"}, "finish_reason": "length"}],
        "model": "bedrock/claude-x",
        "usage": {"prompt_tokens": 60, "completion_tokens": 2048},
    }
    monkeypatch.setattr(bedrock, "httpx", _Httpx(lambda **_: _FakeClient({}, response_data)))
    capture_evidence(monkeypatch)

    with pytest.raises(ApplicationError, match="max_tokens 2048") as raised:
        await bedrock.invoke_model(
            bedrock.ModelRequest(
                logical_model="planning-model", prompt="plan", max_tokens=2048, stage="plan"
            )
        )

    assert raised.value.non_retryable
    assert raised.value.type == "ModelOutputTruncated"
    assert "Raise PLAN_MAX_TOKENS in services/orchestration/temporal_workflows/review.py" in str(
        raised.value
    )


@pytest.mark.asyncio
async def test_invoke_model_resolves_a_system_prompt(monkeypatch) -> None:
    from services.orchestration.temporal_activities import bedrock
    from services.prompts import StaticPromptStore, set_store

    set_store(StaticPromptStore())
    reset_for_testing()
    memory = InMemorySpanExporter()
    assert configure_tracing("gateway-system-prompt", exporter=memory) is True

    captured: dict = {}
    response_data = {
        "choices": [{"message": {"content": "ok"}}],
        "model": "bedrock/claude-x",
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    monkeypatch.setattr(bedrock, "httpx", _Httpx(lambda **_: _FakeClient(captured, response_data)))
    capture_evidence(monkeypatch)

    await bedrock.invoke_model(
        bedrock.ModelRequest(
            logical_model="planning-model",
            prompt="Task T-1.",
            execution_id="exec-p",
            task_id="TASK-p",
            stage="plan",
            system_prompt_name="planning",
        )
    )

    messages = captured["json"]["messages"]
    assert messages[0]["role"] == "system"
    assert "change plan" in messages[0]["content"]
    assert messages[1]["role"] == "user"
    assert captured["json"]["metadata"]["version"] == "planning/v1"

    force_flush()
    span = next(s for s in memory.get_finished_spans() if s.name == "llm.invoke")
    assert span.attributes is not None
    assert span.attributes[attrs.PROMPT_VERSION] == "planning/v1"
    set_store(None)
    reset_for_testing()


def _refusing_gateway(monkeypatch, error: Exception):
    from services.orchestration.temporal_activities import bedrock

    class _RefusingClient(_FakeClient):
        async def post(self, url: str, json: dict, headers: dict) -> _FakeResponse:
            raise error

    monkeypatch.setattr(bedrock, "httpx", _Httpx(lambda **_: _RefusingClient({}, {})))
    monkeypatch.setattr(
        bedrock,
        "get_settings",
        lambda: SimpleNamespace(litellm_base_url="http://localhost:4000"),
    )
    return bedrock


@pytest.mark.asyncio
async def test_invoke_model_names_the_gateway_when_its_answer_breaks_off(monkeypatch) -> None:
    import httpx
    from temporalio.exceptions import ApplicationError

    bedrock = _refusing_gateway(monkeypatch, httpx.ReadError("connection reset by peer"))

    with pytest.raises(ApplicationError) as caught:
        await bedrock.invoke_model(
            bedrock.ModelRequest(logical_model="planning-model", prompt="hello")
        )

    message = str(caught.value)
    assert "LiteLLM model gateway" in message
    assert "http://localhost:4000" in message
    assert "inv local-up" in message
    assert "connection reset by peer" in message
    assert caught.value.type == "LiteLLMUnreachable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        "[Errno 61] Connection refused",
        "[Errno 8] nodename nor servname provided, or not known",
    ],
)
async def test_invoke_model_fails_at_once_when_it_cannot_connect_to_the_gateway(
    monkeypatch, error: str
) -> None:
    import httpx
    from services.orchestration.model_path import model_unavailable_hop
    from temporalio.exceptions import ApplicationError

    bedrock = _refusing_gateway(monkeypatch, httpx.ConnectError(error))

    with pytest.raises(ApplicationError) as caught:
        await bedrock.invoke_model(
            bedrock.ModelRequest(logical_model="planning-model", prompt="hello")
        )

    assert caught.value.type == "ModelUnavailable"
    assert caught.value.non_retryable is True
    assert model_unavailable_hop(caught.value) == "litellm"
    assert "http://localhost:4000" in str(caught.value)
    assert error in str(caught.value)


def test_token_cost_discounts_cached_tokens():
    model = "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    total = 1_000_000
    full = token_cost_usd(model, total, 1000)
    cached = token_cost_usd(
        model, total, 1000, cache_read_tokens=950_000, cache_write_tokens=20_000
    )
    assert cached > 0.0
    assert cached < full / 3


def test_token_cost_prices_a_known_model():
    cost = token_cost_usd("bedrock/us.amazon.nova-lite-v1:0", 1000, 500)
    assert cost > 0.0


def test_token_cost_prices_a_native_provider_qualified_model():
    colon = token_cost_usd("bedrock:us.anthropic.claude-sonnet-4-5-20250929-v1:0", 1000, 500)
    slash = token_cost_usd("bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0", 1000, 500)
    assert colon > 0.0
    assert colon == slash


def test_litellm_model_id_normalizes_only_the_provider_separator():
    from observability.gateway import _litellm_model_id

    assert (
        _litellm_model_id("bedrock:us.anthropic.claude-sonnet-4-5-20250929-v1:0")
        == "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    )
    assert _litellm_model_id("review-model") == "review-model"
    assert _litellm_model_id("bedrock/us.amazon.nova-pro-v1:0") == "bedrock/us.amazon.nova-pro-v1:0"


def test_token_cost_zero_without_model_or_tokens():
    assert token_cost_usd(None, 1000, 500) == 0.0
    assert token_cost_usd("bedrock/us.amazon.nova-lite-v1:0", 0, 0) == 0.0


def test_token_cost_zero_for_unknown_model():
    assert token_cost_usd("not-a-real-model-xyz", 1000, 500) == 0.0


def test_review_gate_metadata_carries_usage():
    import asyncio

    from services.orchestration.gates.builtin import review_gate
    from services.orchestration.gates.contract import GateContext
    from services.orchestration.temporal_activities.review import ReviewOutcome

    async def fake_review(req):
        return ReviewOutcome(
            verdict="pass",
            attestation_hash="h",
            prompt_version="code-review/v1",
            model_id="bedrock/us.amazon.nova-lite-v1:0",
            prompt_tokens=100,
            completion_tokens=40,
            total_tokens=140,
            llm_calls=1,
            cost_usd=0.25,
        )

    gate = review_gate("code-review", fake_review)
    context = GateContext(task_id="TASK-1", execution_id="exec-1", repo="r", ref="sha")
    result = asyncio.run(gate.evaluate(context))
    assert result.metadata["total_tokens"] == 140
    assert result.metadata["llm_calls"] == 1
    assert result.metadata["cost_usd"] == 0.25
    assert result.metadata["model_id"] == "bedrock/us.amazon.nova-lite-v1:0"


def test_the_plan_stage_max_tokens_source_names_the_constant_the_plan_stage_sends() -> None:
    import ast
    import inspect

    from services.orchestration.temporal_activities.bedrock import STAGE_MAX_TOKENS_SOURCES
    from services.orchestration.temporal_workflows import review

    name, path = STAGE_MAX_TOKENS_SOURCES["plan"].split(" in ")
    assert review.__file__.endswith(path)
    plan_requests = [
        {keyword.arg: keyword.value for keyword in node.keywords}
        for node in ast.walk(ast.parse(inspect.getsource(review)))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "ModelRequest"
        and any(
            keyword.arg == "stage" and getattr(keyword.value, "value", "") == "plan"
            for keyword in node.keywords
        )
    ]

    assert plan_requests
    assert all(getattr(request.get("max_tokens"), "id", "") == name for request in plan_requests)
