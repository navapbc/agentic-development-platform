"""Shared rebar LLMConfig builder pointed at the LiteLLM gateway.

The caller names the key the gateway admits, a run's key or the tenant's service key, which the
tenant broker issues.
"""

from __future__ import annotations

from rebar.llm.config import LLMConfig
from scripts.config import Settings, get_settings


def llm_config_for(model: str, settings: Settings | None = None, *, api_key: str) -> LLMConfig:
    resolved = settings or get_settings()
    return LLMConfig(
        runner="pydantic_ai",
        model=model,
        model_provider=resolved.rebar_llm_model_provider,
        base_url=resolved.rebar_llm_base_url,
        api_key=api_key,
        max_tokens=resolved.rebar_llm_max_tokens,
        temperature=resolved.rebar_llm_temperature,
    )
