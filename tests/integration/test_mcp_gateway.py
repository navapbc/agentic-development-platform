"""MCP Gateway: serves exactly the read tools and refuses anything outside the catalog."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from typing import cast

import httpx
import pytest
from adapters.interfaces.git_host import CodeHit, FileContent, GitHost, PRComment, PRFeedback
from mcp import Client
from services.coordination.idempotency import SideEffectLedger
from services.coordination.sequencing import SequenceGate
from services.integration.github.mediator import GitHubMediator
from services.integration.jira.credentials import UnconfiguredProjectError
from services.integration.mcp_gateway import server as gateway
from services.integration.mcp_gateway.server import HEALTH_PATHS, build_app, build_server
from services.integration.mcp_gateway.tools import (
    READ_TOOL_NAMES,
    ReadOnlyToolset,
    UnconfiguredIssueReader,
)
from starlette.testclient import TestClient


class _FakeJira:
    def get_issue(self, issue_key: str) -> dict:
        return {
            "key": issue_key,
            "fields": {
                "summary": "Do the thing",
                "labels": [],
                "description": None,
                "issuetype": {"name": "Task"},
                "status": {"name": "To Do"},
                "priority": {"name": "Medium"},
            },
        }


class _FakeGitHub:
    async def read_file(self, repo: str, path: str, ref: str) -> FileContent:
        return FileContent(path=path, text="print('hi')", ref=ref)

    async def search_code(self, repo: str, query: str, ref: str = "") -> list[CodeHit]:
        return [CodeHit(path="a.py", line=1, text=query)]

    async def read_pr_feedback(self, repo: str, number: int) -> PRFeedback:
        return PRFeedback(
            repo=repo, number=number, state="open", comments=(PRComment(author="rev", body="lgtm"),)
        )


class _FakeEvidence:
    async def get_artifact(self, artifact_id: str) -> dict:
        return {"artifact_id": artifact_id, "execution_id": "exec-1", "metadata": {"k": "v"}}

    async def get_security_findings(self, execution_id: str) -> dict:
        return {"finding_count": 1, "findings": [{"rule": "x"}]}


async def _fake_context(repo: str, commit: str, focus: str) -> dict:
    return {"repo": repo, "commit": commit, "focus": focus, "package": {}}


def _toolset() -> ReadOnlyToolset:
    return ReadOnlyToolset(
        jira=_FakeJira(),
        github=_FakeGitHub(),
        evidence=_FakeEvidence(),
        context_fetch=_fake_context,
        acceptance_field="customfield_accept",
    )


def _result_dict(result) -> dict:
    return json.loads(result.content[0].text)


TOKEN = "gateway-token-for-tests"


def _initialize(client: TestClient, host: str = "localhost", token: str | None = TOKEN):
    headers = {"Accept": "application/json, text/event-stream", "Host": host}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1"},
            },
        },
        headers=headers,
    )


async def test_gateway_serves_exactly_the_read_tools():
    async with Client(build_server(_toolset())) as session:
        listed = await session.list_tools()

    names = {tool.name for tool in listed.tools}
    assert names == set(READ_TOOL_NAMES)
    assert len(listed.tools) == len(READ_TOOL_NAMES)


async def test_gateway_read_tools_return_results():
    async with Client(build_server(_toolset())) as session:
        task = _result_dict(await session.call_tool("jira_get_task", {"issue_key": "T-1"}))
        assert task["key"] == "T-1"

        compared = _result_dict(
            await session.call_tool(
                "jira_compare_snapshot", {"issue_key": "T-1", "stored_payload": {}}
            )
        )
        assert "category" in compared
        assert "requires_pause" in compared

        file_content = _result_dict(
            await session.call_tool(
                "github_read_file", {"repo": "agentic-demo-service", "path": "a.py", "ref": "main"}
            )
        )
        assert file_content["path"] == "a.py"

        hits = _result_dict(
            await session.call_tool(
                "github_search_code", {"repo": "agentic-demo-service", "query": "todo"}
            )
        )
        assert hits["hits"][0]["text"] == "todo"

        feedback = _result_dict(
            await session.call_tool(
                "github_read_pr_feedback", {"repo": "agentic-demo-service", "number": 5}
            )
        )
        assert feedback["comments"][0]["author"] == "rev"

        findings = _result_dict(
            await session.call_tool("security_get_findings", {"execution_id": "exec-1"})
        )
        assert findings["finding_count"] == 1

        artifact = _result_dict(
            await session.call_tool("evidence_read_artifact", {"artifact_id": "art-1"})
        )
        assert artifact["artifact_id"] == "art-1"

        package = _result_dict(
            await session.call_tool(
                "repo_get_context_package", {"repo": "agentic-demo-service", "focus": "auth"}
            )
        )
        assert package["focus"] == "auth"


async def test_gateway_refuses_a_tool_outside_the_catalog():
    async with Client(build_server(_toolset())) as session:
        result = await session.call_tool(
            "promote_pr", {"repo": "agentic-demo-service", "number": 5}
        )

    assert result.is_error is True


def _error_text(result) -> str:
    assert result.is_error is True
    return result.content[0].text


class _UnconfiguredProjectJira:
    def get_issue(self, issue_key: str) -> dict:
        raise UnconfiguredProjectError(issue_key.split("-")[0])


class _FailingEvidence(_FakeEvidence):
    async def get_artifact(self, artifact_id: str) -> dict:
        raise RuntimeError("connection to db-internal.example:5432 refused")


async def test_a_tenant_without_jira_yaml_sees_why_the_jira_read_was_refused():
    toolset = replace(_toolset(), jira=UnconfiguredIssueReader("tenant-a"))

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool("jira_get_task", {"issue_key": "T-1"})

    assert "has no jira.yaml" in _error_text(result)


async def test_an_issue_in_an_unconfigured_project_names_the_project_in_the_refusal():
    toolset = replace(_toolset(), jira=_UnconfiguredProjectJira())

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool("jira_get_task", {"issue_key": "OTHER-1"})

    assert "no complete Jira source (site, token, board) for project: OTHER" in _error_text(result)


async def test_a_repository_outside_the_allowlist_names_the_repository_in_the_refusal():
    mediator = GitHubMediator(
        backend=cast(GitHost, _FakeGitHub()),
        ledger=cast(SideEffectLedger, None),
        gate=cast(SequenceGate, None),
        allowed_repos=frozenset({"agentic-demo-service"}),
    )
    toolset = replace(_toolset(), github=mediator)

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(
            "github_read_file", {"repo": "other-repo", "path": "a.py", "ref": "main"}
        )

    assert "repository not allowlisted: other-repo" in _error_text(result)


async def test_an_unexpected_failure_withholds_the_exception_text():
    toolset = replace(_toolset(), evidence=_FailingEvidence())

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool("evidence_read_artifact", {"artifact_id": "art-1"})

    text = _error_text(result)
    assert "evidence_read_artifact" in text
    assert "db-internal" not in text


def _status_error(
    status: int, body: dict | None = None, *, text: str = "", headers: dict | None = None
) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://internal.example/api")
    if text:
        response = httpx.Response(status, text=text, headers=headers, request=request)
    else:
        response = httpx.Response(status, json=body or {}, headers=headers, request=request)
    return httpx.HTTPStatusError(
        f"{status} from internal.example", request=request, response=response
    )


class _MissingGitHub(_FakeGitHub):
    async def read_file(self, repo: str, path: str, ref: str) -> FileContent:
        raise _status_error(404)

    async def read_pr_feedback(self, repo: str, number: int) -> PRFeedback:
        raise _status_error(404)


@pytest.mark.parametrize(
    ("tool", "arguments", "reason"),
    [
        (
            "github_read_file",
            {"repo": "svc", "path": "missing.py", "ref": "main"},
            "missing.py does not exist in svc at main",
        ),
        (
            "github_read_pr_feedback",
            {"repo": "svc", "number": 7},
            "pull request 7 does not exist in svc",
        ),
    ],
)
async def test_a_github_read_of_something_missing_names_what_is_missing(tool, arguments, reason):
    toolset = replace(_toolset(), github=_MissingGitHub())

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(tool, arguments)

    text = _error_text(result)
    assert reason in text
    assert "internal.example" not in text


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (403, {"error": "repo not allowlisted"}, "repository not allowlisted: svc"),
        (
            503,
            {"error": "repository intelligence has no index for svc"},
            "repository intelligence has no index for svc",
        ),
        (400, {"error": "repo and focus are required"}, "repo and focus are required"),
    ],
)
async def test_a_refused_context_package_states_the_refusal(status, body, reason):
    async def refused(repo: str, commit: str, focus: str) -> dict:
        raise _status_error(status, body)

    toolset = replace(_toolset(), context_fetch=refused)

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(
            "repo_get_context_package", {"repo": "svc", "focus": "auth"}
        )

    text = _error_text(result)
    assert reason in text
    assert "internal.example" not in text


async def test_an_unexpected_status_from_a_read_stays_opaque():
    async def failing(repo: str, commit: str, focus: str) -> dict:
        raise _status_error(500)

    toolset = replace(_toolset(), context_fetch=failing)

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(
            "repo_get_context_package", {"repo": "svc", "focus": "auth"}
        )

    text = _error_text(result)
    assert "repo_get_context_package" in text
    assert "internal.example" not in text
    assert "500" not in text


class _LimitedGitHub(_FakeGitHub):
    def __init__(self, error: httpx.HTTPStatusError) -> None:
        self._error = error

    async def read_file(self, repo: str, path: str, ref: str) -> FileContent:
        raise self._error

    async def search_code(self, repo: str, query: str, ref: str = "") -> list[CodeHit]:
        raise self._error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (_status_error(429, headers={"retry-after": "30"}), "retry after 30 seconds"),
        (
            _status_error(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}),
            "retry after 1970-01-01T00:00:00+00:00",
        ),
        (_status_error(403, headers={"retry-after": "60"}), "retry after 60 seconds"),
    ],
    ids=["too many requests", "primary limit", "secondary limit"],
)
async def test_a_rate_limited_github_read_says_when_to_retry(error, reason):
    toolset = replace(_toolset(), github=_LimitedGitHub(error))

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(
            "github_read_file", {"repo": "svc", "path": "a.py", "ref": "main"}
        )

    text = _error_text(result)
    assert "GitHub rate limited the request" in text
    assert reason in text


async def test_a_search_github_rejects_names_the_search():
    toolset = replace(_toolset(), github=_LimitedGitHub(_status_error(422)))

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool("github_search_code", {"repo": "svc", "query": "a b("})

    assert "GitHub could not search svc for a b(" in _error_text(result)


async def test_a_context_refusal_without_a_json_body_names_only_the_status():
    async def refused(repo: str, commit: str, focus: str) -> dict:
        raise _status_error(503, text="<html>upstream internal.example down</html>")

    toolset = replace(_toolset(), context_fetch=refused)

    async with Client(build_server(toolset)) as session:
        result = await session.call_tool(
            "repo_get_context_package", {"repo": "svc", "focus": "auth"}
        )

    text = _error_text(result)
    assert "repository intelligence answered 503" in text
    assert "internal.example" not in text


async def test_the_registered_tools_keep_the_input_schema_of_the_catalog_methods():
    async with Client(build_server(_toolset())) as session:
        listed = await session.list_tools()

    schemas = {tool.name: tool.input_schema for tool in listed.tools}
    assert schemas["github_search_code"]["required"] == ["repo", "query"]
    assert schemas["repo_get_context_package"]["properties"]["commit"]["default"] == ""


def test_gateway_health_paths_answer_an_alb_target_health_check_without_a_token():
    app = build_app(build_server(_toolset()), TOKEN)
    pod_address = {"Host": "10.0.1.23:8150"}

    with TestClient(app) as client:
        responses = {path: client.get(path, headers=pod_address) for path in HEALTH_PATHS}
        unknown = client.get("/not-a-route", headers=pod_address)

    for path, response in responses.items():
        assert response.status_code == 200, path
        assert response.json() == {"status": "ok", "service": "mcp-gateway"}
    assert unknown.status_code == 401


def test_gateway_checks_the_host_header_against_the_configured_list_when_bound_to_all_interfaces():
    app = build_app(
        build_server(_toolset()),
        TOKEN,
        host="0.0.0.0",
        allowed_hosts=["mcp.internal.example:443"],
    )

    with TestClient(app) as client:
        refused = _initialize(client, "rebind.example:443")
        accepted = _initialize(client, "mcp.internal.example:443")
        health = client.get("/health", headers={"Host": "10.0.1.23:8150"})

    assert refused.status_code == 421
    assert accepted.status_code == 200
    assert health.status_code == 200


def test_gateway_leaves_the_host_header_unchecked_when_no_allowed_hosts_are_configured():
    app = build_app(build_server(_toolset()), TOKEN, host="0.0.0.0", allowed_hosts=[])

    with TestClient(app) as client:
        response = _initialize(client, "anything.example")

    assert response.status_code == 200


class _CountingToolset:
    """Wraps the fake toolset so a test can see whether any tool ran."""

    def __init__(self) -> None:
        self.calls = 0
        self._inner = _toolset()

    def __getattr__(self, name: str):
        tool = getattr(self._inner, name)

        async def counted(*args, **kwargs):
            self.calls += 1
            return await tool(*args, **kwargs)

        counted.__name__ = tool.__name__
        counted.__doc__ = tool.__doc__
        counted.__signature__ = inspect.signature(tool)
        return counted


@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer wrong-token", "Basic Z2F0ZXdheS10b2tlbg==", f"Bearer {TOKEN}x", "Bearer "],
)
def test_a_request_without_the_token_is_refused_and_invokes_no_tool(authorization):
    toolset = _CountingToolset()
    app = build_app(
        build_server(cast(ReadOnlyToolset, toolset)), TOKEN, host="0.0.0.0", allowed_hosts=[]
    )
    headers = {"Accept": "application/json, text/event-stream", "Host": "localhost"}
    if authorization is not None:
        headers["Authorization"] = authorization

    with TestClient(app) as client:
        listed = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
        called = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "jira_get_task", "arguments": {"issue_key": "T-1"}},
            },
            headers=headers,
        )

    assert listed.status_code == 401
    assert called.status_code == 401
    assert listed.headers["WWW-Authenticate"] == "Bearer"
    assert toolset.calls == 0


def test_a_request_with_the_token_lists_and_invokes_the_tools():
    toolset = _CountingToolset()
    app = build_app(
        build_server(cast(ReadOnlyToolset, toolset)), TOKEN, host="0.0.0.0", allowed_hosts=[]
    )
    headers = {
        "Accept": "application/json, text/event-stream",
        "Host": "localhost",
        "Authorization": f"Bearer {TOKEN}",
    }

    with TestClient(app) as client:
        initialized = _initialize(client)
        session = {**headers, "mcp-session-id": initialized.headers["mcp-session-id"]}
        client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=session,
        )
        listed = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=session
        )
        called = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "jira_get_task", "arguments": {"issue_key": "T-1"}},
            },
            headers=session,
        )

    assert initialized.status_code == 200
    assert listed.status_code == 200
    assert all(name in listed.text for name in READ_TOOL_NAMES)
    assert called.status_code == 200
    assert '"isError":false' in called.text.replace(" ", "")
    assert toolset.calls == 1


def test_the_gateway_refuses_to_start_without_a_token(monkeypatch):
    monkeypatch.setattr(gateway, "get_settings", lambda: type("S", (), {"mcp_gateway_token": ""})())

    with pytest.raises(SystemExit, match="MCP_GATEWAY_TOKEN.*\\.env.*inv k8s-deploy"):
        gateway.main()


def test_the_gate_refuses_to_wrap_the_app_without_a_token():
    with pytest.raises(ValueError, match="MCP_GATEWAY_TOKEN"):
        build_app(build_server(_toolset()), "")
