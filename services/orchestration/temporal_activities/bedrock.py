"""Temporal activity that calls Bedrock through the LiteLLM gateway.

A call with an execution id presents the run's key, and any other call, alias resolution among
them, presents the tenant's service key. The tenant broker issues both.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import structlog
from observability import (
    current_tenant,
    langfuse_request_metadata,
    record_generation,
    stage_span,
)
from scripts.config import get_settings
from temporalio import activity
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from services.orchestration.model_path import (
    classify_gateway_answer,
    classify_transport_error,
    model_unavailable_error,
)
from services.prompts import load_prompt

log = structlog.get_logger("model_gateway")

# The gateway retries a throttled or failed Claude call against Claude before it answers here,
# so this budget sits on top of that and covers the gateway itself being unreachable.
MODEL_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
    maximum_attempts=6,
)

_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
TRUNCATED_FINISH_REASON = "length"
# Keyed by ModelRequest.stage. Each value names where that stage's max_tokens is set.
STAGE_MAX_TOKENS_SOURCES = {
    "plan": "PLAN_MAX_TOKENS in services/orchestration/temporal_workflows/review.py",
}


@dataclass
class ModelRequest:
    logical_model: str
    prompt: str
    max_tokens: int = 256
    execution_id: str | None = None
    task_id: str | None = None
    stage: str | None = None
    prompt_version: str | None = None
    system_prompt_name: str | None = None


@dataclass
class ModelResponse:
    logical_model: str
    content: str
    model_id: str | None = None


async def model_auth_headers(execution_id: str | None) -> dict[str, str]:
    """Return the Authorization header of the run's key, or of the tenant's service key without a
    run. A key the broker refuses fails the call, retried unless the broker refused the request."""
    from services.http_front_door import bearer_header
    from services.integration import model_keys
    from services.tenant_broker.client import BrokerRefused

    try:
        key = await model_keys.model_key(execution_id)
    except BrokerRefused as exc:
        raise ApplicationError(
            f"the tenant broker issued no model key: {exc}",
            type="ModelKeyRefused",
            non_retryable=400 <= exc.status < 500,
        ) from None
    return bearer_header(key)


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    detail = f"litellm returned {resp.status_code}: {resp.text[:500]}"
    hop = classify_gateway_answer(resp.text)
    if hop is not None:
        raise model_unavailable_error(hop, detail)
    if resp.status_code in _RETRYABLE_STATUS:
        raise ApplicationError(detail, type="LiteLLMTransient")
    raise ApplicationError(detail, type="LiteLLMRejected", non_retryable=True)


def _unreachable_gateway_error(base_url: str, exc: httpx.TransportError) -> ApplicationError:
    """Name the gateway and the command that starts it, which a transport error never does."""
    return ApplicationError(
        f"the LiteLLM model gateway at {base_url} could not be reached. "
        f"{exc.__class__.__name__} {exc}. Start the local stack with inv local-up, then check "
        "docker compose ps litellm. If the gateway is up, check the Bedrock connectivity tunnel "
        "with inv tunnel-status",
        type="LiteLLMUnreachable",
    )


async def _persist_prompt_evidence(
    req: ModelRequest, *, prompt_version: str | None, model_id: str | None
) -> None:
    """Record a reference to the prompt a model call used, not the prompt text itself."""
    if not req.execution_id:
        return
    from services.review.evidence import PROMPT_REFERENCE_COMPONENT, persist_artifact_evidence

    prompt_digest = hashlib.sha256(req.prompt.encode("utf-8")).hexdigest()
    await persist_artifact_evidence(
        execution_id=req.execution_id,
        source_component=PROMPT_REFERENCE_COMPONENT,
        body={
            "execution_id": req.execution_id,
            "logical_model": req.logical_model,
            "stage": req.stage or "",
            "system_prompt_name": req.system_prompt_name or "",
            "prompt_version": prompt_version or "",
            "prompt_sha256": prompt_digest,
        },
        metadata={
            "task_id": req.task_id or "",
            "stage": req.stage or "",
            "logical_model": req.logical_model,
            "model_id": model_id or "",
            "system_prompt_name": req.system_prompt_name or "",
            "prompt_version": prompt_version or "",
            "prompt_sha256": prompt_digest,
        },
    )


@activity.defn
async def invoke_model(req: ModelRequest) -> ModelResponse:
    settings = get_settings()
    headers = await model_auth_headers(req.execution_id)
    messages: list[dict[str, str]] = []
    prompt_version = req.prompt_version
    if req.system_prompt_name:
        loaded = load_prompt(req.system_prompt_name)
        messages.append({"role": "system", "content": loaded.text})
        prompt_version = loaded.version
    messages.append({"role": "user", "content": req.prompt})
    payload: dict[str, object] = {
        "model": req.logical_model,
        "messages": messages,
        "max_tokens": req.max_tokens,
    }
    metadata = langfuse_request_metadata(
        execution_id=req.execution_id,
        task_id=req.task_id,
        stage=req.stage,
        prompt_version=prompt_version,
        tenant=current_tenant(),
    )
    if metadata:
        payload["metadata"] = metadata
    with stage_span(
        "llm.invoke",
        stage=req.stage or "model",
        execution_id=req.execution_id,
        task_id=req.task_id,
        prompt_version=prompt_version,
    ) as span:
        async with httpx.AsyncClient(base_url=settings.litellm_base_url, timeout=120.0) as client:
            try:
                resp = await client.post("/v1/chat/completions", json=payload, headers=headers)
            except httpx.TransportError as exc:
                hop = classify_transport_error(exc)
                if hop is not None:
                    raise model_unavailable_error(
                        hop, f"{settings.litellm_base_url} {exc.__class__.__name__} {exc}"
                    ) from exc
                raise _unreachable_gateway_error(settings.litellm_base_url, exc) from exc
            _raise_for_status(resp)
            data = resp.json()

        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content", "")
        model_id = data.get("model")
        usage = data.get("usage") or {}
        record_generation(
            span,
            request_model=req.logical_model,
            response_model=model_id,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        )
    if choice.get("finish_reason") == TRUNCATED_FINISH_REASON:
        source = STAGE_MAX_TOKENS_SOURCES.get(req.stage or "", "the max_tokens of the call")
        raise ApplicationError(
            f"{req.logical_model} stopped at max_tokens {req.max_tokens} during stage "
            f"{req.stage or 'model'}, so its answer is incomplete and is not used. Raise "
            f"{source}, which also holds the model's thinking.",
            type="ModelOutputTruncated",
            non_retryable=True,
        )
    try:
        await _persist_prompt_evidence(req, prompt_version=prompt_version, model_id=model_id)
    except Exception as exc:
        # The completion is already billed at this point. Failing here would retry the whole
        # activity under MODEL_RETRY_POLICY and pay for the same call again.
        log.warning(
            "prompt_reference_not_recorded",
            execution_id=req.execution_id,
            logical_model=req.logical_model,
            stage=req.stage or "",
            error=str(exc),
        )
    return ModelResponse(
        logical_model=req.logical_model,
        content=content,
        model_id=model_id,
    )


# The connect timeout is well inside the 30 seconds the manifest activity has, so an unreachable
# LiteLLM fails as a model path outage the run parks on rather than as an activity timeout.
_MODEL_INFO_TIMEOUT = httpx.Timeout(20.0, connect=5.0)


async def resolve_logical_models(
    logical_models: Iterable[str],
    *,
    settings: Any | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, str]:
    resolved = settings or get_settings()
    wanted = list(dict.fromkeys(logical_models))
    headers = await model_auth_headers(None)
    try:
        async with httpx.AsyncClient(
            base_url=resolved.litellm_base_url, timeout=_MODEL_INFO_TIMEOUT, transport=transport
        ) as client:
            resp = await client.get("/model/info", headers=headers)
    except httpx.TransportError as exc:
        hop = classify_transport_error(exc)
        if hop is None:
            raise
        raise model_unavailable_error(hop, f"GET /model/info: {exc!r}") from exc
    resp.raise_for_status()
    body = resp.json()

    concrete: dict[str, str] = {}
    for entry in body.get("data") or ():
        name = str(entry.get("model_name") or "")
        params = entry.get("litellm_params") or {}
        target = str(params.get("model") or "")
        if name and target:
            concrete[name] = target
    return {name: concrete[name] for name in wanted if name in concrete}
