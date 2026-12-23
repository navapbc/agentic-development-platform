"""Unit tests for the manifest input resolvers."""

from __future__ import annotations

import httpx
import pytest
from services.orchestration.temporal_activities.bedrock import resolve_logical_models
from services.orchestration.temporal_activities.review import review_prompt_versions
from tests.support import SERVICE_MODEL_KEY, broker_model_keys


def test_prompt_versions_map_enabled_review_gates():
    versions = review_prompt_versions(
        ["code-review", "security-review", "acceptance", "semgrep", "trivy"]
    )

    assert versions == {
        "code-review": "code-review/v1",
        "security-review": "security-review/v1",
        "acceptance": "acceptance-verification/v2",
    }


def test_prompt_versions_ignore_unknown_gate_names():
    assert review_prompt_versions(["semgrep", "trivy"]) == {}


class _Settings:
    litellm_base_url = "http://litellm:4000"


@pytest.fixture(autouse=True)
def _tenant_broker(monkeypatch):
    broker_model_keys(monkeypatch)


async def test_resolve_logical_models_maps_logical_to_concrete():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/model/info"
        assert request.headers["Authorization"] == f"Bearer {SERVICE_MODEL_KEY}"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "planning-model",
                        "litellm_params": {"model": "bedrock/claude-plan"},
                    },
                    {
                        "model_name": "coding-model",
                        "litellm_params": {"model": "bedrock/claude-code"},
                    },
                    {
                        "model_name": "unused-model",
                        "litellm_params": {"model": "bedrock/other"},
                    },
                ]
            },
        )

    resolved = await resolve_logical_models(
        ["planning-model", "coding-model"],
        settings=_Settings(),
        transport=httpx.MockTransport(handler),
    )

    assert resolved == {
        "planning-model": "bedrock/claude-plan",
        "coding-model": "bedrock/claude-code",
    }


async def test_resolve_logical_models_skips_unmapped_names():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    resolved = await resolve_logical_models(
        ["planning-model"], settings=_Settings(), transport=httpx.MockTransport(handler)
    )

    assert resolved == {}


async def test_an_unreachable_litellm_fails_the_model_lookup_as_a_litellm_model_path_outage():
    import httpx
    from services.orchestration.model_path import model_unavailable_hop

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    with pytest.raises(Exception) as raised:
        await resolve_logical_models(
            ["planning"], settings=_Settings(), transport=httpx.MockTransport(refuse)
        )

    assert model_unavailable_hop(raised.value) == "litellm"
