"""Read-only tool catalog served by one tenant's MCP Gateway.

Each tenant runs its own gateway, which reads with that tenant's credentials, its allowlisted
Jira projects and repositories, the evidence of its own executions, and its own repository
intelligence token.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from adapters.interfaces.git_host import CodeHit, FileContent, PRFeedback
from scripts.config import Settings, get_settings

from services.integration.credentials import ConfigError
from services.integration.github.mediator import RepoNotAllowedError
from services.integration.jira.credentials import acceptance_field
from services.integration.jira.edits import classify_edit
from services.integration.jira.normalize import normalize_issue
from services.integration.mcp_gateway.evidence_reader import EvidenceReader, PostgresEvidenceReader

READ_TOOL_NAMES = (
    "jira_get_task",
    "jira_compare_snapshot",
    "github_read_file",
    "github_search_code",
    "github_read_pr_feedback",
    "security_get_findings",
    "evidence_read_artifact",
    "repo_get_context_package",
)

READ_TOOL_DESCRIPTIONS = {
    "jira_get_task": "Fetch a Jira issue payload by key.",
    "jira_compare_snapshot": "Classify how a Jira issue changed against a stored snapshot.",
    "github_read_file": "Read a file at a ref from an allowlisted repository.",
    "github_search_code": "Search code in an allowlisted repository.",
    "github_read_pr_feedback": "Read review comments and state for a pull request.",
    "security_get_findings": "Read stored security findings for an execution.",
    "evidence_read_artifact": "Read a persisted evidence artifact by id.",
    "repo_get_context_package": "Fetch a repository context package for a focus area.",
}


class ToolRefusal(Exception):
    """A read the gateway refuses with a reason the agent can act on."""


def _github_refusal(exc: httpx.HTTPStatusError, missing: str) -> ToolRefusal | None:
    """Name a GitHub answer the agent can act on, or return None to keep the failure opaque."""
    response = exc.response
    status = response.status_code
    if status in (httpx.codes.NOT_FOUND, httpx.codes.UNPROCESSABLE_ENTITY):
        return ToolRefusal(missing)
    retry_after = response.headers.get("retry-after", "")
    exhausted = response.headers.get("x-ratelimit-remaining") == "0"
    if status == httpx.codes.TOO_MANY_REQUESTS or (
        status == httpx.codes.FORBIDDEN and (exhausted or retry_after)
    ):
        if retry_after:
            return ToolRefusal(
                f"GitHub rate limited the request, so retry after {retry_after} seconds"
            )
        reset = response.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            at = datetime.fromtimestamp(int(reset), UTC).isoformat()
            return ToolRefusal(f"GitHub rate limited the request, so retry after {at}")
        return ToolRefusal("GitHub rate limited the request, so retry later")
    return None


def _service_error(response: httpx.Response) -> str:
    """Return the error repository intelligence states for a client, without its address."""
    try:
        return str(response.json()["error"])
    except ValueError, KeyError, TypeError:
        return f"repository intelligence answered {response.status_code}"


class IssueReader(Protocol):
    def get_issue(self, issue_key: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class UnconfiguredIssueReader:
    """The Jira reader of a tenant whose bundle holds no jira.yaml, which refuses every read."""

    tenant: str

    def get_issue(self, issue_key: str) -> dict[str, Any]:
        raise ConfigError(
            f"tenant {self.tenant} has no jira.yaml, so the gateway reads no Jira issue such as "
            f"{issue_key}"
        )


class RepoReader(Protocol):
    async def read_file(self, repo: str, path: str, ref: str) -> FileContent: ...

    async def search_code(self, repo: str, query: str, ref: str = "") -> list[CodeHit]: ...

    async def read_pr_feedback(self, repo: str, number: int) -> PRFeedback: ...


class ContextFetch(Protocol):
    async def __call__(self, repo: str, commit: str, focus: str) -> dict[str, Any]: ...


@dataclass
class ReadOnlyToolset:
    jira: IssueReader
    github: RepoReader
    evidence: EvidenceReader
    context_fetch: ContextFetch
    acceptance_field: str = ""
    tenant: str = ""

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> ReadOnlyToolset:
        """Build the readers of the tenant TENANT names, from the settings of its deployment.

        The deployment gives the gateway only its tenant's credentials and repository
        intelligence token, and the tenant's active config bundle supplies the allowlisted Jira
        projects and repositories. A tenant whose bundle holds no jira.yaml, such as a tenant on
        the rebar ticket backend, gets a Jira reader that refuses every read. The coordination
        service keeps the side effect ledger and sequence gate of the GitHub mediator for the
        tenant the gateway's token names.
        """
        from services.integration.github.factory import build_git_host
        from services.integration.github.mediator import GitHubMediator
        from services.integration.jira.adapter import ProjectRoutingJiraReader
        from services.integration.tenant_config import tenant_file
        from services.orchestration.coordination_client import (
            CoordinationClient,
            CoordinationLedger,
            CoordinationSequenceGate,
        )
        from services.orchestration.repo_intelligence_client import fetch_context_package

        resolved = settings or get_settings()
        if not resolved.tenant:
            raise ConfigError(
                "TENANT is not set. Each MCP gateway serves one tenant, and there is no default."
            )
        coordination = CoordinationClient()
        ledger = CoordinationLedger(coordination)
        gate = CoordinationSequenceGate(coordination)
        reads_jira = tenant_file("jira") is not None
        return cls(
            jira=(
                ProjectRoutingJiraReader(resolved)
                if reads_jira
                else UnconfiguredIssueReader(resolved.tenant)
            ),
            github=GitHubMediator.from_settings(build_git_host(resolved), ledger, gate, resolved),
            evidence=PostgresEvidenceReader(resolved.tenant),
            context_fetch=fetch_context_package,
            acceptance_field=acceptance_field() if reads_jira else "",
            tenant=resolved.tenant,
        )

    async def jira_get_task(self, issue_key: str) -> dict[str, Any]:
        return self.jira.get_issue(issue_key)

    async def jira_compare_snapshot(
        self, issue_key: str, stored_payload: dict[str, Any]
    ) -> dict[str, Any]:
        fresh = normalize_issue(
            self.jira.get_issue(issue_key), acceptance_field=self.acceptance_field
        ).to_dict()
        result = classify_edit(stored_payload, fresh)
        return {
            "category": result.category,
            "changed_fields": list(result.changed_fields),
            "requires_pause": result.requires_pause,
            "reason": result.reason,
            "fresh": fresh,
        }

    async def github_read_file(self, repo: str, path: str, ref: str) -> dict[str, Any]:
        try:
            return asdict(await self.github.read_file(repo, path, ref))
        except httpx.HTTPStatusError as exc:
            refusal = _github_refusal(exc, f"{path} does not exist in {repo} at {ref}")
            if refusal is None:
                raise
            raise refusal from exc

    async def github_search_code(self, repo: str, query: str, ref: str = "") -> dict[str, Any]:
        try:
            hits = await self.github.search_code(repo, query, ref)
        except httpx.HTTPStatusError as exc:
            refusal = _github_refusal(exc, f"GitHub could not search {repo} for {query}")
            if refusal is None:
                raise
            raise refusal from exc
        return {"hits": [asdict(hit) for hit in hits]}

    async def github_read_pr_feedback(self, repo: str, number: int) -> dict[str, Any]:
        try:
            return asdict(await self.github.read_pr_feedback(repo, number))
        except httpx.HTTPStatusError as exc:
            refusal = _github_refusal(exc, f"pull request {number} does not exist in {repo}")
            if refusal is None:
                raise
            raise refusal from exc

    async def security_get_findings(self, execution_id: str) -> dict[str, Any]:
        findings = await self.evidence.get_security_findings(execution_id)
        return findings or {}

    async def evidence_read_artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact = await self.evidence.get_artifact(artifact_id)
        return artifact or {}

    async def repo_get_context_package(
        self, repo: str, focus: str, commit: str = ""
    ) -> dict[str, Any]:
        try:
            return await self.context_fetch(repo, commit, focus)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == httpx.codes.FORBIDDEN:
                raise RepoNotAllowedError(repo) from exc
            if status in (httpx.codes.BAD_REQUEST, httpx.codes.SERVICE_UNAVAILABLE):
                raise ToolRefusal(_service_error(exc.response)) from exc
            raise
