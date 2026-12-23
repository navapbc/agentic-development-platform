"""rebar LLM configuration for the review gates.

The proxied path routes through the LiteLLM gateway with the run's key, and every tenant
process takes it. The native path points rebar at Bedrock directly, with the model set to
the tier's provider-qualified primary so rebar builds its own model object, and only a
platform process without a TENANT, such as the review evaluation harness, may take it,
because a tenant holds no Bedrock grant. That object carries a ``BedrockModelProfile``,
which is what enables rebar's own Anthropic prompt cache points. On the proxied path
LiteLLM adds the cache points for the review tiers. The model-class config
(``REBAR_LLM_CONFIG_FILE``) declares no fallback leg, so a tier that cannot reach
Claude fails once rebar exhausts its retry budget rather than answering from a
different model family.
"""

from __future__ import annotations

from rebar.llm.config import LLMConfig
from scripts.config import Settings, get_settings

from services.model_gateway.llm_config import llm_config_for
from services.model_gateway.review_tiers import review_primary_ref

REVIEW_TIERS = ("review-model", "security-review-model", "evaluation-model")


def review_llm_config(
    tier: str, settings: Settings | None = None, *, api_key: str = ""
) -> LLMConfig:
    """Return the tier's config. The proxied path presents ``api_key``, the run's key."""
    resolved = settings or get_settings()
    if not resolved.rebar_review_native:
        return llm_config_for(tier, resolved, api_key=api_key)
    if resolved.tenant.strip():
        raise ValueError(
            f"REBAR_REVIEW_NATIVE is true for tenant {resolved.tenant.strip()}, and a tenant "
            "reviews only through LiteLLM with the run's key. Set REBAR_REVIEW_NATIVE=false for "
            "the tenant's review worker."
        )
    return LLMConfig(
        runner="pydantic_ai",
        model=review_primary_ref(tier),
        model_provider="bedrock",
        bedrock_region_name=resolved.aws_region,
        max_tokens=resolved.rebar_llm_max_tokens,
        temperature=resolved.rebar_llm_temperature,
    )
