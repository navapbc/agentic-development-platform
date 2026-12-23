"""Short-lived tokens of the external registry's bot user, which the tenant broker issues.

In external mode the platform registries.yaml names the registry's mirror host and its read-only
bot user. The broker alone holds the bot user's token, as REGISTRY_BOT_TOKEN. For each request it
calls the Artifactory access token API, POST https://<mirror host>/access/api/v1/tokens, with the
bot token as the bearer, and answers a token of the bot user with the scope
applied-permissions/user that expires after REGISTRY_ACCESS_TTL_SECONDS, 900 by default. The
token's description names the tenant and the execution, so the registry's token list attributes
each token to its run.

The broker reads the platform registries.yaml and the settings on every request, so a changed
file applies without a restart.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx

from services.http_front_door import bearer_header
from services.integration.credentials import ConfigError, env_config_dir
from services.orchestration.gates import registry_mirrors

BOT_CREDENTIAL_SETTING = "REGISTRY_BOT_TOKEN"
TTL_SETTING = "REGISTRY_ACCESS_TTL_SECONDS"
DEFAULT_TTL_SECONDS = 900
TOKENS_PATH = "/access/api/v1/tokens"
SCOPE = "applied-permissions/user"
REQUEST_TIMEOUT_SECONDS = 15.0


class RegistryTokensNotConfigured(Exception):
    """The broker has no external registry or no bot token to issue a registry token with."""


class RegistryTokenError(Exception):
    """The registry answered the token request without a token."""


@dataclass(frozen=True)
class IssuedToken:
    token: str = field(repr=False)
    expires_in_seconds: int


@dataclass(frozen=True)
class RegistryTokens:
    base_url: str
    bot_token: str = field(repr=False)
    ttl_seconds: int
    client: httpx.Client

    def issue(self, tenant: str, execution_id: str) -> IssuedToken:
        """Mint a token of the bot user for the tenant's execution.

        Raises httpx.HTTPError when the registry is unreachable or refuses the request, and
        RegistryTokenError when its answer carries no token.
        """
        response = self.client.post(
            f"{self.base_url}{TOKENS_PATH}",
            headers=bearer_header(self.bot_token),
            data={
                "scope": SCOPE,
                "expires_in": str(self.ttl_seconds),
                "description": f"agentic-dev-platform tenant {tenant} execution {execution_id}",
            },
        )
        response.raise_for_status()
        try:
            answer = response.json()
        except ValueError:
            raise RegistryTokenError("the registry answered no JSON") from None
        token = answer.get("access_token") if isinstance(answer, dict) else None
        if not isinstance(token, str) or not token:
            raise RegistryTokenError("the registry answered no access_token")
        expires = answer.get("expires_in")
        if isinstance(expires, bool) or not isinstance(expires, int) or expires <= 0:
            expires = self.ttl_seconds
        return IssuedToken(token, expires)


def _ttl_seconds(environ: Mapping[str, str]) -> int:
    value = environ.get(TTL_SETTING, "").strip() or str(DEFAULT_TTL_SECONDS)
    try:
        seconds = int(value)
    except ValueError:
        seconds = 0
    if seconds <= 0:
        raise RegistryTokensNotConfigured(f"{TTL_SETTING} {value!r} is not a positive number")
    return seconds


def load_registry_tokens(
    client: httpx.Client, environ: Mapping[str, str] = os.environ
) -> RegistryTokens:
    """Return the issuer the platform registries.yaml and the broker's settings configure.

    Raises RegistryTokensNotConfigured outside external mode, without REGISTRY_BOT_TOKEN, and for
    a platform file that names more than one registry host.
    """
    platform = env_config_dir() / f"{registry_mirrors.CONFIG}.yaml"
    if not platform.is_file():
        raise RegistryTokensNotConfigured("the platform has no registries.yaml")
    try:
        config = registry_mirrors.parse_texts(platform.read_text(encoding="utf-8"), None)
    except (ConfigError, registry_mirrors.RegistryConfigError) as exc:
        raise RegistryTokensNotConfigured(
            f"the platform registries.yaml is refused. {exc}"
        ) from None
    if config.mode != registry_mirrors.EXTERNAL:
        raise RegistryTokensNotConfigured(
            f"{config.mode} mode authenticates with ECR, so the broker issues no registry token"
        )
    hosts = config.mirror_hosts or config.package_hosts
    if len(hosts) != 1:
        raise RegistryTokensNotConfigured(
            f"the platform registries.yaml names {len(hosts)} registry hosts, and the broker "
            "issues tokens from one"
        )
    bot_token = environ.get(BOT_CREDENTIAL_SETTING, "").strip()
    if not bot_token:
        raise RegistryTokensNotConfigured(f"the broker holds no {BOT_CREDENTIAL_SETTING}")
    return RegistryTokens(
        base_url=f"https://{hosts[0]}",
        bot_token=bot_token,
        ttl_seconds=_ttl_seconds(environ),
        client=client,
    )
