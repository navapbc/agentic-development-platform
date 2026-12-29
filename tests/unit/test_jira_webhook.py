"""Hermetic tests for the inbound Jira webhook feeding the shared intake path."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from services.coordination.idempotency import InMemorySideEffectLedger
from services.integration.integrations import HYBRID, POLLING, WEBHOOK
from services.integration.jira import DATACENTER
from services.integration.jira.snapshot import TaskSnapshot, snapshot_id_for
from services.operator_remedy import Remedy
from services.orchestration.intake_reconciler import (
    IntakeContext,
    IntakeStart,
    reconcile_intake,
)
from services.orchestration.webhook.inbound import handle_inbound
from services.orchestration.webhook.jira_events import JiraIntakeHandler
from tests.support import ModelPathStub, capture_alerts, hermetic_settings, model_path_gate

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "webhooks"
_ALLOWED_PROJECTS = frozenset({"ADSER"})
_ALLOWED_REPOS = frozenset({"agentic-demo-service"})
_SECRET = "s3cr3t"


def _signature(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


@dataclass(frozen=True)
class _Cred:
    default_repo: str
    auth_mode: str = DATACENTER


class _Resolver:
    def __init__(self, default_repo: str = "agentic-demo-service") -> None:
        self._cred = _Cred(default_repo=default_repo)

    def resolve(self, project: str) -> _Cred | None:
        return self._cred if project in _ALLOWED_PROJECTS else None


class _Starter:
    def __init__(self) -> None:
        self.starts: list[IntakeStart] = []

    async def start(self, start: IntakeStart) -> str:
        self.starts.append(start)
        return f"wf-{start.issue_key}-{start.repo}"


class _Alerter:
    def __init__(self) -> None:
        self.alerts: list[tuple[str, str, str]] = []
        self.remedies: list[Remedy] = []

    async def unroutable(
        self, *, issue_key: str, project: str, reason: str, remedy: Remedy
    ) -> None:
        self.alerts.append((issue_key, project, reason))
        self.remedies.append(remedy)


class _Seeder:
    def __init__(self) -> None:
        self.seeded: list[tuple[str, str, str]] = []
        self.abandoned: list[tuple[str, str]] = []

    async def seed(self, *, execution_id: str, task_id: str, repo: str) -> None:
        self.seeded.append((execution_id, task_id, repo))

    async def abandon(self, *, execution_id: str, reason: str) -> None:
        self.abandoned.append((execution_id, reason))


class _RecordingStore:
    def __init__(self) -> None:
        self.by_execution: dict[str, list[TaskSnapshot]] = {}

    async def persist(self, candidate) -> TaskSnapshot:
        history = self.by_execution.setdefault(candidate.execution_id, [])
        version = history[-1].version + 1 if history else 1
        snapshot = TaskSnapshot(
            snapshot_id=snapshot_id_for(candidate.execution_id, version),
            execution_id=candidate.execution_id,
            task_id=candidate.task_id,
            jira_project=candidate.jira_project,
            jira_source=candidate.jira_source,
            version=version,
            content_hash=candidate.content_hash,
            payload=candidate.payload,
        )
        history.append(snapshot)
        return snapshot


@dataclass
class _World:
    ledger: InMemorySideEffectLedger
    starter: _Starter
    alerter: _Alerter
    seeder: _Seeder
    store: _RecordingStore
    resolver: Any


def _world(default_repo: str = "agentic-demo-service") -> _World:
    return _World(
        ledger=InMemorySideEffectLedger(),
        starter=_Starter(),
        alerter=_Alerter(),
        seeder=_Seeder(),
        store=_RecordingStore(),
        resolver=_Resolver(default_repo),
    )


def _context(world: _World) -> IntakeContext:
    return IntakeContext(
        starter=world.starter,
        alerter=world.alerter,
        ledger=world.ledger,
        execution_seeder=world.seeder,
        snapshot_store=world.store,
        github_allow=_ALLOWED_REPOS,
        field_id="",
        settings=hermetic_settings(),
    )


def _handler(world: _World, *, secret: str = _SECRET) -> JiraIntakeHandler:
    return JiraIntakeHandler(
        tenant="adp", secret=secret, jira_resolver=world.resolver, context=_context(world)
    )


async def _post(world: _World, *, body: bytes, mode: str, headers=None, secret: str = _SECRET):
    return await handle_inbound(
        body,
        headers if headers is not None else {"X-Hub-Signature": _signature(body, secret)},
        handler=_handler(world, secret=secret),
        allowed=_ALLOWED_PROJECTS,
        ledger=world.ledger,
        mode=lambda tenant: mode,
    )


async def _poll(world: _World, *, issue: dict):
    class _ReadSource:
        async def list_candidate_issues(self, project: str) -> list[dict]:
            return [dict(issue)] if project in _ALLOWED_PROJECTS else []

    return await reconcile_intake(
        read_source=_ReadSource(),
        starter=world.starter,
        alerter=world.alerter,
        ledger=world.ledger,
        execution_seeder=world.seeder,
        settings=hermetic_settings(),
        jira_resolver=world.resolver,
        snapshot_store=world.store,
    )


@pytest.fixture(autouse=True)
def _hermetic_config(monkeypatch):
    monkeypatch.setattr(
        "services.orchestration.intake_reconciler.jira_allowed_projects",
        lambda: set(_ALLOWED_PROJECTS),
    )
    monkeypatch.setattr(
        "services.orchestration.intake_reconciler.source_control_repos",
        lambda settings=None: set(_ALLOWED_REPOS),
    )
    monkeypatch.setattr(
        "services.orchestration.intake_reconciler.ci_only_repos",
        lambda settings=None: frozenset(),
    )
    monkeypatch.setattr(
        "services.orchestration.intake_reconciler.acceptance_field",
        lambda: "",
    )
    monkeypatch.setattr(
        "services.integration.jira.snapshot.allowed_projects",
        lambda: set(_ALLOWED_PROJECTS),
    )
    monkeypatch.setattr(
        "services.integration.jira.snapshot.acceptance_field",
        lambda: "",
    )


async def test_posted_webhook_starts_one_execution():
    world = _world()
    code, payload = await _post(
        world, body=_fixture("jira_datacenter_issue_created.json"), mode=WEBHOOK
    )
    assert code == 200
    assert payload["started"] == 1
    assert [(s.issue_key, s.repo) for s in world.starter.starts] == [
        ("ADSER-42", "agentic-demo-service")
    ]


async def test_duplicate_delivery_is_a_noop():
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    first_code, _ = await _post(world, body=body, mode=WEBHOOK)
    second_code, second = await _post(world, body=body, mode=WEBHOOK)
    assert first_code == 200
    assert second_code == 200
    assert second["duplicate"] is True
    assert len(world.starter.starts) == 1


async def test_unverified_payload_is_refused():
    world = _world()
    code, payload = await _post(
        world,
        body=_fixture("jira_datacenter_issue_created.json"),
        mode=WEBHOOK,
        headers={"X-Hub-Signature": "sha256=deadbeef"},
    )
    assert code == 401
    assert world.starter.starts == []


async def test_valid_signature_is_accepted():
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    code, payload = await _post(
        world, body=body, mode=WEBHOOK, headers={"X-Hub-Signature": _signature(body)}
    )
    assert code == 200
    assert payload["started"] == 1


async def test_polling_mode_disables_webhook_and_poller_still_starts():
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    code, payload = await _post(world, body=body, mode=POLLING)
    assert code == 202
    assert world.starter.starts == []

    issue = json.loads(body)["issue"]
    await _poll(world, issue=issue)
    assert [(s.issue_key, s.repo) for s in world.starter.starts] == [
        ("ADSER-42", "agentic-demo-service")
    ]


async def test_webhook_then_poll_starts_one_execution():
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    await _post(world, body=body, mode=HYBRID)
    await _poll(world, issue=json.loads(body)["issue"])
    assert len(world.starter.starts) == 1


async def test_poll_then_webhook_starts_one_execution():
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    await _poll(world, issue=json.loads(body)["issue"])
    code, payload = await _post(world, body=body, mode=HYBRID)
    assert code == 200
    assert payload["started"] == 0
    assert len(world.starter.starts) == 1


async def test_cloud_adf_webhook_starts_and_normalizes_description():
    world = _world()
    code, payload = await _post(world, body=_fixture("jira_cloud_issue_created.json"), mode=WEBHOOK)
    assert code == 200
    assert payload["started"] == 1
    assert [(s.issue_key, s.repo) for s in world.starter.starts] == [
        ("ADSER-50", "agentic-demo-service")
    ]
    snapshot = world.store.by_execution[world.starter.starts[0].execution_id][0]
    expected = "Add a GET /health endpoint that returns 200 with a body of ok."
    assert snapshot.payload["description"] == expected


async def test_a_poll_during_an_in_flight_start_defers_instead_of_starting_twice(monkeypatch):
    world = _world()
    issue = json.loads(_fixture("jira_datacenter_issue_created.json"))["issue"]
    overlapping: list[Any] = []
    start = world.starter.start

    async def start_with_an_overlapping_pass(request: IntakeStart) -> str:
        overlapping.append(await _poll(world, issue=issue))
        return await start(request)

    monkeypatch.setattr(world.starter, "start", start_with_an_overlapping_pass)
    await _poll(world, issue=issue)

    assert overlapping[0].deferred == ["ADSER-42"]
    assert overlapping[0].started == []
    assert len(world.starter.starts) == 1


async def test_a_delivery_during_its_own_in_flight_dispatch_is_told_to_retry(monkeypatch):
    world = _world()
    body = _fixture("jira_datacenter_issue_created.json")
    redelivered: list[tuple[int, dict]] = []
    start = world.starter.start

    async def start_with_a_redelivery(request: IntakeStart) -> str:
        redelivered.append(await _post(world, body=body, mode=WEBHOOK))
        return await start(request)

    monkeypatch.setattr(world.starter, "start", start_with_a_redelivery)
    code, _ = await _post(world, body=body, mode=WEBHOOK)

    assert code == 200
    assert redelivered[0][0] == 409
    assert len(world.starter.starts) == 1


async def test_a_webhook_pickup_on_an_unhealthy_model_path_defers_until_a_poll(monkeypatch):
    alerts = capture_alerts(monkeypatch)
    world = _world()
    path = ModelPathStub("litellm")
    gate = model_path_gate(path, ledger=world.ledger)
    body = _fixture("jira_datacenter_issue_created.json")
    handler = JiraIntakeHandler(
        tenant="adp",
        secret=_SECRET,
        jira_resolver=world.resolver,
        context=replace(_context(world), model_path=gate),
    )

    code, payload = await handle_inbound(
        body,
        {"X-Hub-Signature": _signature(body)},
        handler=handler,
        allowed=_ALLOWED_PROJECTS,
        ledger=world.ledger,
        mode=lambda tenant: WEBHOOK,
    )

    assert code == 200
    assert (payload["started"], payload["deferred"]) == (0, 1)
    assert world.starter.starts == []
    assert len(alerts) == 1

    path.hop = ""
    path.next_pass()
    await reconcile_intake(
        read_source=_SingleIssue(json.loads(body)["issue"]),
        starter=world.starter,
        alerter=world.alerter,
        ledger=world.ledger,
        execution_seeder=world.seeder,
        settings=hermetic_settings(),
        jira_resolver=world.resolver,
        snapshot_store=world.store,
        model_path=gate,
    )

    assert [start.issue_key for start in world.starter.starts] == ["ADSER-42"]


class _SingleIssue:
    def __init__(self, issue: dict) -> None:
        self._issue = issue

    async def list_candidate_issues(self, project: str) -> list[dict]:
        return [dict(self._issue)] if project in _ALLOWED_PROJECTS else []
