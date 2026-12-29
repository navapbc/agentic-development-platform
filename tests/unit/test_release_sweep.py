from __future__ import annotations

from datetime import timedelta
from typing import cast

import pytest
from scripts.config import get_settings
from services.coordination.idempotency import InMemorySideEffectLedger
from services.orchestration.release_floor import parse_release_floor
from services.orchestration.release_sweep import (
    ParkedRun,
    await_current_build,
    await_posting_service,
    sweep_release,
)
from services.orchestration.suspension import (
    REFRESH_PARK_BUTTONS_UPDATE,
    RESUME_SIGNAL,
    ResumeOn,
    SuspendReason,
)
from services.orchestration.worker_versioning import RepinOutcome, RepinStatus
from temporalio.client import Client

BUILD = "0.3.0.20261201000000"
OLD = "0.3.0.20261130000000"
FLOOR = parse_release_floor(
    {
        "config_version": 1,
        "floors": [
            {
                "minimum_build": "0.3.0.20261130160000",
                "reason": "the plan gate skipped the checks",
                "advisory": "Redo parked runs",
            }
        ],
    },
    "release-floor.yaml",
)


def _run(name: str, *, stage: str = "plan", build: str = OLD, **fields) -> ParkedRun:
    return ParkedRun(
        workflow_id=f"draft-pr-{name}",
        execution_id=f"exec-{name}",
        task_id=name,
        stage=stage,
        park_key=f"exec-{name}:{stage}:{stage}:1",
        parked_build_id=build,
        **fields,
    )


class _Handle:
    def __init__(self, client: _Client, run: ParkedRun) -> None:
        self._client, self._run = client, run

    async def query(self, name, **kwargs):
        if self._run.workflow_id in self._client.unreachable:
            raise RuntimeError("no poller")
        if self._run.workflow_id in self._client.decided:
            return {"reason": "awaiting_human", "park_key": "a-later-park", "stage": "review"}
        return {
            "reason": self._run.reason,
            "stage": self._run.stage,
            "park_key": self._run.park_key,
            "parked_build_id": self._run.parked_build_id,
            "resume_on": self._run.resume_on,
        }

    async def execute_update(self, name, *, args, **kwargs):
        if self._client.updates_fail:
            raise RuntimeError("update timed out")
        self._client.updates.append((self._run.workflow_id, name, args))

    async def signal(self, name, *args):
        self._client.signals.append((self._run.workflow_id, name, args))


class _Client:
    def __init__(self, runs: list[ParkedRun], *, decide_on_move: str = "") -> None:
        self.runs = {run.workflow_id: run for run in runs}
        self.unreachable: set[str] = set()
        self.decided: set[str] = set()
        self.updates_fail = False
        self.decide_on_move = decide_on_move
        self.updates: list = []
        self.signals: list = []

    def get_workflow_handle(self, workflow_id):
        return _Handle(self, self.runs[workflow_id])


class _Store:
    def __init__(self, runs: list[ParkedRun]) -> None:
        self.runs = runs

    async def parked_runs(self):
        return list(self.runs)

    async def park_post(self, execution_id):
        return f"post-of-{execution_id}"


class _Slack:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str, tuple]] = []
        self.summaries: list[tuple[str, str]] = []

    async def reply(self, post, text, blocks):
        self.replies.append((post, text, tuple(blocks)))
        return True

    async def summarize(self, subject, body):
        self.summaries.append((subject, body))


def _settings():
    return get_settings().model_copy(update={"tenant": "adp", "agent_build_id": BUILD})


async def _sweep(client, store, slack, ledger, outcomes: dict[str, RepinOutcome] | None = None):
    async def repin(client_, settings, workflow_id):
        if workflow_id == client.decide_on_move:
            client.decided.add(workflow_id)
        return (outcomes or {}).get(workflow_id, RepinOutcome(RepinStatus.MOVED, OLD))

    return await sweep_release(
        client,
        _settings(),
        store=store,
        ledger=ledger,
        reply=slack.reply,
        summarize=slack.summarize,
        buttons=lambda run: [{"type": "actions", "elements": [{"action_id": "redo"}]}],
        repin=repin,
        floor=FLOOR,
    )


async def test_each_parked_run_gets_one_reply_and_the_administrators_one_summary() -> None:
    runs = [_run("ADSER-37"), _run("ADSER-38")]
    client, slack, ledger = _Client(runs), _Slack(), InMemorySideEffectLedger()

    await _sweep(client, _Store(runs), slack, ledger)

    assert [post for post, _, _ in slack.replies] == [
        "post-of-exec-ADSER-37",
        "post-of-exec-ADSER-38",
    ]
    assert all(BUILD in text and "continues on it" in text for _, text, _ in slack.replies)
    assert all(blocks == () for _, _, blocks in slack.replies)
    ((subject, body),) = slack.summaries
    assert "adp" in subject
    assert f"Moved onto {BUILD}: ADSER-37, ADSER-38." in body
    assert [(name, args[0]) for _, name, args in client.updates] == [
        (REFRESH_PARK_BUTTONS_UPDATE, runs[0].park_key),
        (REFRESH_PARK_BUTTONS_UPDATE, runs[1].park_key),
    ]


async def test_a_second_sweep_of_the_same_build_sends_nothing() -> None:
    runs = [_run("ADSER-37")]
    slack, ledger = _Slack(), InMemorySideEffectLedger()

    first, second = _Client(runs), _Client(runs)

    await _sweep(first, _Store(runs), slack, ledger)
    await _sweep(second, _Store(runs), slack, ledger)

    assert len(slack.replies) == 1
    assert len(slack.summaries) == 1
    assert len(first.updates) == 1
    assert second.updates == []


async def test_a_refresh_that_fails_is_tried_again_by_the_next_sweep() -> None:
    runs = [_run("ADSER-37")]
    slack, ledger = _Slack(), InMemorySideEffectLedger()
    failing, retried = _Client(runs), _Client(runs)
    failing.updates_fail = True

    await _sweep(failing, _Store(runs), slack, ledger)
    await _sweep(retried, _Store(runs), slack, ledger)

    assert [(name, args[0]) for _, name, args in retried.updates] == [
        (REFRESH_PARK_BUTTONS_UPDATE, runs[0].park_key)
    ]


async def test_a_run_decided_between_the_listing_and_its_reply_gets_none() -> None:
    runs = [_run("ADSER-37"), _run("ADSER-38")]
    client, slack = _Client(runs, decide_on_move="draft-pr-ADSER-37"), _Slack()

    await _sweep(client, _Store(runs), slack, InMemorySideEffectLedger())

    assert [post for post, _, _ in slack.replies] == ["post-of-exec-ADSER-38"]


async def test_a_moved_code_defect_park_resumes() -> None:
    runs = [
        _run(
            "ADSER-39",
            stage="push_branch",
            reason=SuspendReason.AWAITING_FIX.value,
            resume_on=ResumeOn.NEWER_BUILD.value,
        )
    ]
    client, slack = _Client(runs), _Slack()

    await _sweep(client, _Store(runs), slack, InMemorySideEffectLedger())

    assert client.signals == [("draft-pr-ADSER-39", RESUME_SIGNAL, (ResumeOn.NEWER_BUILD.value,))]
    assert client.updates == []


def _code_defect_park(name: str) -> ParkedRun:
    return _run(
        name,
        stage="push_branch",
        reason=SuspendReason.AWAITING_FIX.value,
        resume_on=ResumeOn.NEWER_BUILD.value,
    )


async def test_a_code_defect_park_a_deploy_moved_first_resumes_once() -> None:
    runs = [_code_defect_park("ADSER-39")]
    client, slack, ledger = _Client(runs), _Slack(), InMemorySideEffectLedger()
    current = {"draft-pr-ADSER-39": RepinOutcome(RepinStatus.CURRENT, BUILD)}

    await _sweep(client, _Store(runs), slack, ledger, current)
    await _sweep(client, _Store(runs), slack, ledger, current)

    assert client.signals == [("draft-pr-ADSER-39", RESUME_SIGNAL, (ResumeOn.NEWER_BUILD.value,))]


async def test_a_code_defect_park_that_stays_on_its_build_does_not_resume() -> None:
    runs = [_code_defect_park("ADSER-39")]
    client = _Client(runs)

    await _sweep(
        client,
        _Store(runs),
        _Slack(),
        InMemorySideEffectLedger(),
        {"draft-pr-ADSER-39": RepinOutcome(RepinStatus.BUSY, OLD)},
    )

    assert client.signals == []


async def test_a_code_defect_park_resumes_once_while_its_reply_is_retried() -> None:
    runs = [_code_defect_park("ADSER-39")]
    client = _Client(runs)
    missed = 3

    async def reply(post, text, blocks):
        nonlocal missed
        missed -= 1
        return missed < 0

    async def summarize(subject, body):
        return None

    async def sleep(seconds: float) -> None:
        return None

    async def repin(client_, settings, workflow_id):
        return RepinOutcome(RepinStatus.CURRENT, BUILD)

    await sweep_release(
        client,
        _settings(),
        store=_Store(runs),
        ledger=InMemorySideEffectLedger(),
        reply=reply,
        summarize=summarize,
        repin=repin,
        floor=FLOOR,
        retry_poll_seconds=0.0,
        sleep=sleep,
    )

    assert missed < 0
    assert client.signals == [("draft-pr-ADSER-39", RESUME_SIGNAL, (ResumeOn.NEWER_BUILD.value,))]


async def test_a_run_that_cannot_replay_stays_and_is_offered_redo_and_reject() -> None:
    runs = [_run("ADSER-40", stage="policy")]
    client, slack = _Client(runs), _Slack()
    outcome = RepinOutcome(RepinStatus.CANNOT_REPLAY, OLD, "Nondeterminism at event 42\nmore")

    swept = await _sweep(
        client, _Store(runs), slack, InMemorySideEffectLedger(), {runs[0].workflow_id: outcome}
    )

    ((_, text, blocks),) = slack.replies
    assert f"stays on build {OLD}" in text
    assert "Nondeterminism at event 42" in text and "more" not in text
    assert "below the release floor (the plan gate skipped the checks). Redo parked runs" in text
    assert blocks and blocks[0]["elements"][0]["action_id"] == "redo"
    assert swept[0].below_floor
    ((_, body),) = slack.summaries
    assert "ADSER-40 (draft-pr-ADSER-40) stays on" in body
    assert "The next release waits" in body
    assert client.updates == []


async def test_a_repair_park_below_the_floor_gets_a_reply_without_buttons() -> None:
    runs = [_run("ADSER-41", stage="repair")]
    slack = _Slack()
    outcome = RepinOutcome(RepinStatus.CANNOT_REPLAY, OLD, "Nondeterminism")

    await _sweep(
        _Client(runs),
        _Store(runs),
        slack,
        InMemorySideEffectLedger(),
        {runs[0].workflow_id: outcome},
    )

    ((_, text, blocks),) = slack.replies
    assert "below the release floor" in text
    assert blocks == ()


async def test_a_tenant_with_no_parked_runs_gets_no_summary() -> None:
    slack = _Slack()

    await _sweep(_Client([]), _Store([]), slack, InMemorySideEffectLedger())

    assert slack.replies == [] and slack.summaries == []


async def test_a_run_parked_on_this_build_is_skipped() -> None:
    runs = [_run("ADSER-42", build=BUILD)]
    slack = _Slack()

    await _sweep(_Client(runs), _Store(runs), slack, InMemorySideEffectLedger())

    assert slack.replies == [] and slack.summaries == []


async def test_a_run_whose_build_answers_no_query_is_replied_to_from_the_database() -> None:
    runs = [_run("ADSER-43", stage="review")]
    client, slack = _Client(runs), _Slack()
    client.unreachable.add(runs[0].workflow_id)
    outcome = RepinOutcome(RepinStatus.CANNOT_REPLAY, OLD, "Nondeterminism")

    await _sweep(
        client, _Store(runs), slack, InMemorySideEffectLedger(), {runs[0].workflow_id: outcome}
    )

    ((post, _, blocks),) = slack.replies
    assert post == "post-of-exec-ADSER-43"
    assert blocks


async def test_a_build_that_never_becomes_current_gives_up_after_the_bound(monkeypatch) -> None:
    from services.orchestration import worker_versioning

    async def describe(client, name):
        return name

    monkeypatch.setattr(worker_versioning, "_describe_deployment", describe)
    monkeypatch.setattr(worker_versioning, "_current_build_id", lambda described: OLD)
    settings = _settings().model_copy(update={"worker_versioning_enabled": True})

    current = await await_current_build(object(), settings, wait=timedelta(seconds=0))

    assert current is False


def test_the_drain_slot_starts_no_sweep(monkeypatch) -> None:
    import asyncio

    from scripts.tenant_render import DRAIN_SLOT, SLOT_ENV
    from services.orchestration import worker

    started: list = []
    monkeypatch.setenv(SLOT_ENV, DRAIN_SLOT)
    monkeypatch.setattr(worker, "_start_release_sweep", lambda client, settings: started.append(1))

    asyncio.run(
        worker._start_current_slot_services(
            cast(Client, None), _settings(), worker.WORKER_ROLE_ACTIVITY
        )
    )

    assert started == []


async def _refresh_for(bundle: str, runs: list[ParkedRun], pins: dict[str, str], ledger):
    from services.orchestration.release_sweep import refresh_for_bundle

    async def pin(execution_id):
        return pins[execution_id]

    client = _Client(runs)
    refreshed = await refresh_for_bundle(
        client, _settings(), bundle, store=_Store(runs), ledger=ledger, pin=pin
    )
    return refreshed, client.updates


async def test_a_new_bundle_refreshes_each_gate_park_pinned_to_another_bundle_once() -> None:
    runs = [
        _run("ADSER-37"),
        _run("ADSER-38"),
        _run("ADSER-39", stage="repair"),
        _run("ADSER-40", reason=SuspendReason.AWAITING_FIX.value),
    ]
    pins = {
        "exec-ADSER-37": "b1",
        "exec-ADSER-38": "b2",
        "exec-ADSER-39": "b1",
        "exec-ADSER-40": "b1",
    }
    ledger = InMemorySideEffectLedger()

    refreshed, updates = await _refresh_for("b2", runs, pins, ledger)
    _, again = await _refresh_for("b2", runs, pins, ledger)
    _, later = await _refresh_for("b3", runs, pins, ledger)

    assert refreshed == ["draft-pr-ADSER-37"]
    assert [(name, args[0]) for _, name, args in updates] == [
        (REFRESH_PARK_BUTTONS_UPDATE, runs[0].park_key)
    ]
    assert again == []
    assert [workflow for workflow, _, _ in later] == ["draft-pr-ADSER-37", "draft-pr-ADSER-38"]


async def test_the_current_pin_is_the_bundle_the_last_redo_adopted(monkeypatch) -> None:
    from services.coordination import manifest
    from services.orchestration.release_sweep import current_pin

    recorded = {0: {"id": "b1"}, 1: {"id": "b2"}, 2: {"id": "b3"}}

    async def lookup(execution_id, *, epoch=0):
        return ("adp", recorded[epoch]) if epoch in recorded else None

    monkeypatch.setattr(manifest, "recorded_config_bundle", lookup)

    assert await current_pin("exec") == "b3"


async def test_the_bundle_watch_refreshes_at_start_and_after_each_activation() -> None:
    from services.orchestration.release_sweep import watch_bundle_activations

    class _Stopped(Exception):
        pass

    active = iter(["b1", "b1", "b2", "b2"])
    refreshed: list[str] = []

    def bundle():
        if (value := next(active, None)) is None:
            raise _Stopped
        return value

    async def refresh(bundle):
        refreshed.append(bundle)
        return []

    with pytest.raises(_Stopped):
        await watch_bundle_activations(None, _settings(), bundle, interval=0, refresh=refresh)

    assert refreshed == ["b1", "b2"]


_TAG = "host.docker.internal:5001/semgrep:adp-local-v1"
_TAG_MANIFEST = "https://host.docker.internal:5001/v2/semgrep/manifests/adp-local-v1"


def _sha(character: str) -> str:
    return "sha256:" + character * 64


@pytest.fixture
def registry(monkeypatch):
    """The workstation registry, which answers the tag with the digest it names now."""
    import httpx
    from services.integration import image_resolution

    served = {"digest": _sha("1")}

    def answer(request):
        assert (request.method, str(request.url)) == ("HEAD", _TAG_MANIFEST)
        return httpx.Response(200, headers={"Docker-Content-Digest": served["digest"]})

    monkeypatch.setattr(
        image_resolution,
        "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    return served


async def test_a_moved_tag_refreshes_each_gate_park_once_per_new_digest_set(
    monkeypatch, registry
) -> None:
    from services.coordination import manifest
    from services.orchestration.release_sweep import refresh_for_image_tags

    runs = [_run("ADSER-37"), _run("ADSER-38"), _run("ADSER-39", stage="repair")]
    recorded = {_TAG: f"{_TAG}@{_sha('1')}"}
    pins = {
        ("exec-ADSER-37", 0): manifest.RecordedPin("adp", {"id": "b1"}, {_TAG: "stale"}),
        ("exec-ADSER-37", 1): manifest.RecordedPin("adp", {"id": "b1"}, recorded),
        ("exec-ADSER-38", 0): manifest.RecordedPin("adp", {"id": "b1"}),
        ("exec-ADSER-39", 0): manifest.RecordedPin("adp", {"id": "b1"}, recorded),
    }

    async def recorded_pin(execution_id, engine=None, *, epoch=0):
        return pins.get((execution_id, epoch))

    monkeypatch.setattr(manifest, "recorded_pin", recorded_pin)
    client, ledger = _Client(runs), InMemorySideEffectLedger()

    async def watch_pass():
        return await refresh_for_image_tags(client, _settings(), store=_Store(runs), ledger=ledger)

    unchanged = await watch_pass()
    registry["digest"] = _sha("2")
    first = await watch_pass()
    second = await watch_pass()
    registry["digest"] = _sha("3")
    await watch_pass()

    assert unchanged == []
    assert first == ["draft-pr-ADSER-37"]
    assert second == ["draft-pr-ADSER-37"]
    assert client.updates == [
        ("draft-pr-ADSER-37", REFRESH_PARK_BUTTONS_UPDATE, [runs[0].park_key]),
        ("draft-pr-ADSER-37", REFRESH_PARK_BUTTONS_UPDATE, [runs[0].park_key]),
    ]


async def test_a_park_whose_tag_cannot_be_resolved_does_not_stop_the_other_refreshes(
    monkeypatch,
) -> None:
    import httpx
    from services.coordination import manifest
    from services.integration import image_resolution
    from services.orchestration.release_sweep import refresh_for_image_tags

    missing = "host.docker.internal:5001/semgrep:removed"

    def answer(request):
        if str(request.url) == _TAG_MANIFEST:
            return httpx.Response(200, headers={"Docker-Content-Digest": _sha("2")})
        return httpx.Response(404)

    monkeypatch.setattr(
        image_resolution,
        "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    runs = [_run("ADSER-40"), _run("ADSER-41")]
    pins = {
        ("exec-ADSER-40", 0): manifest.RecordedPin("adp", {"id": "b1"}, {missing: "old"}),
        ("exec-ADSER-41", 0): manifest.RecordedPin("adp", {"id": "b1"}, {_TAG: "old"}),
    }

    async def recorded_pin(execution_id, engine=None, *, epoch=0):
        return pins.get((execution_id, epoch))

    monkeypatch.setattr(manifest, "recorded_pin", recorded_pin)
    client = _Client(runs)

    refreshed = await refresh_for_image_tags(
        client, _settings(), store=_Store(runs), ledger=InMemorySideEffectLedger()
    )

    assert refreshed == ["draft-pr-ADSER-41"]
    assert client.updates == [
        ("draft-pr-ADSER-41", REFRESH_PARK_BUTTONS_UPDATE, [runs[1].park_key])
    ]


async def test_a_watch_pass_resolves_a_tag_shared_by_many_parks_once(monkeypatch) -> None:
    import httpx
    from services.coordination import manifest
    from services.integration import image_resolution
    from services.orchestration.release_sweep import refresh_for_image_tags

    requests = []

    def answer(request):
        requests.append(str(request.url))
        return httpx.Response(200, headers={"Docker-Content-Digest": _sha("2")})

    monkeypatch.setattr(
        image_resolution,
        "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    runs = [_run(f"ADSER-{number}") for number in (50, 51, 52)]

    async def recorded_pin(execution_id, engine=None, *, epoch=0):
        return manifest.RecordedPin("adp", {"id": "b1"}, {_TAG: "old"}) if epoch == 0 else None

    monkeypatch.setattr(manifest, "recorded_pin", recorded_pin)

    refreshed = await refresh_for_image_tags(
        _Client(runs), _settings(), store=_Store(runs), ledger=InMemorySideEffectLedger()
    )

    assert refreshed == [run.workflow_id for run in runs]
    assert requests == [_TAG_MANIFEST]


async def test_the_image_watch_runs_a_pass_each_interval_after_a_failed_one() -> None:
    from services.orchestration.release_sweep import watch_image_tags

    class _Stopped(BaseException):
        pass

    passes: list[int] = []

    async def refresh():
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("the database is unreachable")
        if len(passes) == 3:
            raise _Stopped
        return []

    with pytest.raises(_Stopped):
        await watch_image_tags(None, _settings(), interval=0, refresh=refresh)

    assert passes == [0, 1, 2]


async def test_the_sweep_waits_for_the_posting_service_a_deploy_replaces() -> None:
    answers = iter([False, False, True])
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    settings = get_settings().model_copy(update={"slack_posting_url": "https://poster:8160"})

    ready = await await_posting_service(
        settings, poll_seconds=1.0, sleep=sleep, ready=lambda current: next(answers)
    )

    assert ready
    assert slept == [1.0, 1.0]


async def test_the_sweep_does_not_wait_without_a_posting_service() -> None:
    settings = get_settings().model_copy(update={"slack_posting_url": ""})

    assert await await_posting_service(settings, ready=lambda current: False)


async def test_the_wait_for_the_posting_service_ends_at_its_bound() -> None:
    settings = get_settings().model_copy(update={"slack_posting_url": "https://poster:8160"})

    ready = await await_posting_service(
        settings, wait=timedelta(seconds=0), ready=lambda current: False
    )

    assert not ready


async def test_a_reply_the_posting_service_missed_during_the_deploy_is_made_again() -> None:
    runs = [_run("ADSER-37"), _run("ADSER-38")]
    client, ledger = _Client(runs), InMemorySideEffectLedger()
    replies: list[str] = []
    missed = {"post-of-exec-ADSER-38"}
    slept: list[float] = []

    async def reply(post, text, blocks):
        if post in missed:
            missed.discard(post)
            return False
        replies.append(post)
        return True

    async def summarize(subject, body):
        return None

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    async def repin(client_, settings, workflow_id):
        return RepinOutcome(RepinStatus.MOVED, OLD)

    await sweep_release(
        client,
        _settings(),
        store=_Store(runs),
        ledger=ledger,
        reply=reply,
        summarize=summarize,
        repin=repin,
        floor=FLOOR,
        retry_poll_seconds=60.0,
        sleep=sleep,
    )

    assert replies == ["post-of-exec-ADSER-37", "post-of-exec-ADSER-38"]
    assert slept == [60.0]
    assert [args[0] for _, _, args in client.updates] == [
        runs[0].park_key,
        runs[1].park_key,
        runs[1].park_key,
    ]
