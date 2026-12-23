"""Read-only MCP Gateway serving one tenant's verified read tools over streamable HTTP."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from scripts.config import get_settings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from services.integration.credentials import ConfigError
from services.integration.github.mediator import RepoNotAllowedError
from services.integration.jira.credentials import UnconfiguredProjectError
from services.integration.mcp_gateway.auth import AUTH_ENV_VAR, AUTH_REMEDY, BearerTokenGate
from services.integration.mcp_gateway.tools import (
    READ_TOOL_DESCRIPTIONS,
    READ_TOOL_NAMES,
    ReadOnlyToolset,
    ToolRefusal,
)

PORT = 8150
HEALTH_PATHS = ("/health", "/healthz", "/")
REFUSALS = (ConfigError, RepoNotAllowedError, ToolRefusal, UnconfiguredProjectError)


def build_server(toolset: ReadOnlyToolset | None = None) -> MCPServer:
    catalog = toolset or ReadOnlyToolset.from_settings()
    server = MCPServer(name="agentic-mcp-gateway")
    for name in READ_TOOL_NAMES:
        server.add_tool(
            _reporting_refusals(getattr(catalog, name)),
            name=name,
            description=READ_TOOL_DESCRIPTIONS[name],
        )
    _register_health_routes(server)
    return server


def _reporting_refusals(tool: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Return a refusal's reason to the client as a tool error.

    The SDK withholds the text of any other exception, so an internal failure discloses nothing.
    """

    @functools.wraps(tool)
    async def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return await tool(*args, **kwargs)
        except REFUSALS as exc:
            raise ToolError(str(exc)) from exc

    return call


def _transport_security(allowed_hosts: tuple[str, ...]) -> TransportSecuritySettings | None:
    """Build DNS rebinding protection for the configured hosts, or None for the SDK default.

    The SDK turns the protection on by itself only when the server binds a loopback address.
    The platform image binds 0.0.0.0, so a deployed gateway is protected only through this
    setting. The derived origins use https because both Ingress resources are HTTPS-only.
    """
    if not allowed_hosts:
        return None
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts),
        allowed_origins=[f"https://{host}" for host in allowed_hosts],
    )


def _register_health_routes(server: MCPServer) -> None:
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "mcp-gateway"})

    for path in HEALTH_PATHS:
        server.custom_route(path, methods=["GET"])(health)


def build_app(
    server: MCPServer,
    token: str,
    *,
    host: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
) -> ASGIApp:
    """Serve the streamable HTTP app behind the bearer-token gate, with the health paths open."""
    settings = get_settings()
    hosts = settings.mcp_allowed_host_values() if allowed_hosts is None else tuple(allowed_hosts)
    app = server.streamable_http_app(
        host=host or settings.bind_host, transport_security=_transport_security(hosts)
    )
    return BearerTokenGate(app, token, HEALTH_PATHS)


def main() -> None:
    import uvicorn

    from services.integration.tenant_config import configure

    settings = get_settings()
    token = settings.mcp_gateway_token
    if not token:
        raise SystemExit(f"the MCP gateway has no {AUTH_ENV_VAR}. {AUTH_REMEDY}")
    if not settings.tenant:
        raise SystemExit("the MCP gateway has no TENANT. Each gateway serves one tenant.")
    # The readers load the allowlisted projects and repositories once, so the gateway serves the
    # bundle active at its start until it restarts.
    configure(settings)
    server = build_server()
    uvicorn.run(
        build_app(server, token),
        host=settings.bind_host,
        port=PORT,
        log_level=server.settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
