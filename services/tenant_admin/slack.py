"""The management plane's client of the Slack posting service.

The management plane reaches the posting service at SLACK_POSTING_URL, its management listener,
with a token of the management workload for the posting service audience. On ECS that is an AWS
outbound web identity token whose subject is the tenant-admin task role, and in the local stack a
local issuer token. It posts to the administrator channel, posts to a tenant's channel, and edits
and replies to a tenant's post in that tenant's channel by naming the tenant.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx
from scripts.config import Settings

from services.http_front_door import bearer_header
from services.slack_poster import (
    ADMIN_AUDIENCE,
    DEADLINE_HEADER,
    MESSAGES_PATH,
    OWNER_PROOF_FIELD,
    SERVICE_ACCOUNT_AUDIENCE,
    TENANT_FIELD,
    UPDATE_PATH,
)
from services.tenant_admin import WORKLOAD

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5.0


def management_token(local_issuer_key: str, audience: str) -> Callable[[], str]:
    """Return the management workload's token source for ``audience``, the local issuer when its
    key is set and the AWS outbound web identity issuer otherwise."""
    if local_issuer_key:
        from services.identity.local_issuer import LocalIssuer

        issuer = LocalIssuer(local_issuer_key)
        return lambda: issuer.token(WORKLOAD, audience)
    from services.temporal_client import WebIdentityToken

    return WebIdentityToken(audience).token


class ManagementSlack:
    """Post, edit, and reply through the posting service's management listener."""

    def __init__(
        self,
        base_url: str,
        token: Callable[[], str],
        *,
        verify: str | bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = client or httpx.Client(verify=verify, follow_redirects=False)

    @classmethod
    def from_settings(cls, settings: Settings, local_issuer_key: str) -> ManagementSlack | None:
        if not settings.slack_posting_url:
            return None
        return cls(
            settings.slack_posting_url,
            management_token(local_issuer_key, SERVICE_ACCOUNT_AUDIENCE),
            verify=settings.slack_posting_ca_file or True,
        )

    def _send(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        headers = {**bearer_header(self._token()), DEADLINE_HEADER: str(int(TIMEOUT_SECONDS))}
        try:
            response = self._client.post(
                self._base_url + path, json=body, headers=headers, timeout=TIMEOUT_SECONDS
            )
        except httpx.HTTPError as exc:
            log.warning("the Slack posting service is unreachable (%s)", type(exc).__name__)
            return None
        if response.status_code != 200:
            log.warning(
                "the Slack posting service refused %s with HTTP %d", path, response.status_code
            )
            return None
        try:
            answer = response.json()
        except ValueError:
            return {}
        return answer if isinstance(answer, dict) else {}

    def _body(self, post: Any, text: str, blocks: list[dict[str, Any]] | None, tenant: str) -> dict:
        body: dict[str, Any] = {"text": text}
        if blocks is not None:
            body["blocks"] = blocks
        if post is not None and post.admin:
            body["audience"] = ADMIN_AUDIENCE
            if post.owner_token:
                body[OWNER_PROOF_FIELD] = post.owner_token
        elif tenant:
            body[TENANT_FIELD] = tenant
        return body

    async def post_admin(
        self, *, text: str, blocks: list[dict[str, Any]]
    ) -> tuple[str, str] | None:
        """Post to the administrator channel and return the post's ts and owner token."""
        body = {"text": text, "blocks": blocks, "audience": ADMIN_AUDIENCE}
        answer = await asyncio.to_thread(self._send, MESSAGES_PATH, body)
        ts = str((answer or {}).get("ts") or "")
        if not ts:
            return None
        return ts, str((answer or {}).get(OWNER_PROOF_FIELD) or "")

    async def post(self, tenant: str, text: str) -> None:
        """Post the text to the tenant's channel."""
        await asyncio.to_thread(self._send, MESSAGES_PATH, {"text": text, TENANT_FIELD: tenant})

    async def update(
        self, post: Any, *, text: str, blocks: list[dict[str, Any]], tenant: str = ""
    ) -> bool:
        body = self._body(post, text, blocks, tenant) | {"ts": post.ts}
        return await asyncio.to_thread(self._send, UPDATE_PATH, body) is not None

    async def reply(self, post: Any, *, text: str, tenant: str = "") -> bool:
        body = self._body(post, text, None, tenant) | {"thread_ts": post.ts}
        return await asyncio.to_thread(self._send, MESSAGES_PATH, body) is not None
