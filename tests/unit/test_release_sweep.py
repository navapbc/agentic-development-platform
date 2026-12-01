from __future__ import annotations

from datetime import timedelta

from scripts.config import get_settings
from services.coordination.idempotency import InMemorySideEffectLedger
from services.orchestration.release_floor import parse_release_floor
from services.orchestration.release_sweep import ParkedRun, await_current_build, sweep_release
from services.orchestration.suspension import (
    REFRESH_PARK_BUTTONS_UPDATE,
    RESUME_SIGNAL,
    ResumeOn,
    SuspendReason,
)
from services.orchestration.worker_versioning import RepinOutcome, RepinStatus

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
        self._client.updates.append((self._run.workflow_id, name, args))

    async def signal(self, name, *args):
        self._client.signals.append((self._run.workflow_id, name, args))


class _Client:
    def __init__(self, runs: list[ParkedRun], *, decide_on_move: str = "") -> None:
        self.runs = {run.workflow_id: run for run in runs}
        self.unreachable: set[str] = set()
        self.decided: set[str] = set()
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

    await _sweep(_Client(runs), _Store(runs), slack, ledger)
    await _sweep(_Client(runs), _Store(runs), slack, ledger)

    assert len(slack.replies) == 1
    assert len(slack.summaries) == 1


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

    asyncio.run(worker._start_current_slot_services(None, _settings(), worker.WORKER_ROLE_ACTIVITY))

    assert started == []
