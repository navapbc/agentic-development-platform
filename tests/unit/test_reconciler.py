"""Unit tests for the suspension registry store twin and the resume reconciler."""

from __future__ import annotations

import pytest
from services.orchestration.reconciler import (
    ResumePlan,
    plan_build_resumes,
    reconcile,
)
from services.orchestration.suspension import ResumeOn
from services.orchestration.suspension_store import (
    InMemorySuspensionStore,
    SuspensionRecord,
)


@pytest.mark.asyncio
async def test_in_memory_store_record_list_clear_roundtrip():
    store = InMemorySuspensionStore()
    record = SuspensionRecord(
        workflow_id="wf-1",
        reason="awaiting_fix",
        resume_on=ResumeOn.NEWER_BUILD.value,
        parked_build_id="1.4.1",
        stage="finalize",
        detail="boom",
    )
    await store.record(record)
    assert await store.list_open() == [record]

    refreshed = SuspensionRecord(
        workflow_id="wf-1",
        reason="awaiting_fix",
        resume_on=ResumeOn.NEWER_BUILD.value,
        parked_build_id="1.4.2",
    )
    await store.record(refreshed)
    rows = await store.list_open()
    assert len(rows) == 1
    assert rows[0].parked_build_id == "1.4.2"

    await store.clear("wf-1")
    assert await store.list_open() == []


def test_plan_build_resumes_only_targets_older_build_newer_build_reason():
    records = [
        SuspensionRecord("wf-old", "awaiting_fix", ResumeOn.NEWER_BUILD.value, "1.4.1"),
        SuspensionRecord("wf-same", "awaiting_fix", ResumeOn.NEWER_BUILD.value, "1.4.2"),
        SuspensionRecord("wf-review", "awaiting_review", ResumeOn.HUMAN_APPROVAL.value, "1.4.1"),
    ]
    plans = plan_build_resumes(records, current_build_id="1.4.2")
    assert plans == [ResumePlan(workflow_id="wf-old", trigger=ResumeOn.NEWER_BUILD)]


@pytest.mark.asyncio
async def test_reconcile_signals_each_planned_workflow():
    store = InMemorySuspensionStore()
    await store.record(
        SuspensionRecord("wf-old", "awaiting_fix", ResumeOn.NEWER_BUILD.value, "1.4.1")
    )
    await store.record(
        SuspensionRecord("wf-review", "awaiting_review", ResumeOn.HUMAN_APPROVAL.value, "1.4.1")
    )
    sent: list[ResumePlan] = []

    async def send_resume(plan: ResumePlan) -> None:
        sent.append(plan)

    plans = await reconcile(store, send_resume, current_build_id="1.4.2")
    assert sent == [ResumePlan("wf-old", ResumeOn.NEWER_BUILD)]
    assert [p.workflow_id for p in plans] == ["wf-old"]


async def _two_tenant_store() -> InMemorySuspensionStore:
    store = InMemorySuspensionStore()
    for workflow_id, tenant in (("wf-adp", "adp"), ("wf-beta", "beta")):
        await store.record(
            SuspensionRecord(
                workflow_id, "awaiting_fix", ResumeOn.NEWER_BUILD.value, "1.4.1", tenant=tenant
            )
        )
    return store


@pytest.mark.asyncio
async def test_reconcile_plans_carry_each_run_tenant_and_honour_a_tenant_filter():
    sent: list[ResumePlan] = []

    async def send_resume(plan: ResumePlan) -> None:
        sent.append(plan)

    await reconcile(await _two_tenant_store(), send_resume, current_build_id="1.4.2")
    assert [(plan.workflow_id, plan.tenant) for plan in sent] == [
        ("wf-adp", "adp"),
        ("wf-beta", "beta"),
    ]

    sent.clear()
    await reconcile(await _two_tenant_store(), send_resume, current_build_id="1.4.2", tenant="beta")
    assert [(plan.workflow_id, plan.tenant) for plan in sent] == [("wf-beta", "beta")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tenant", "expected"),
    [
        ("", [("tenant-adp", "wf-adp"), ("tenant-beta", "wf-beta")]),
        ("adp", [("tenant-adp", "wf-adp")]),
    ],
)
async def test_bulk_resume_repins_and_signals_each_run_in_its_tenant_namespace(
    monkeypatch, tenant, expected
):
    import scripts.resume_parked as script
    from scripts.config import get_settings

    store = await _two_tenant_store()
    settings = get_settings().model_copy(update={"agent_build_id": "1.4.2"})
    repinned: list[tuple[str, str]] = []
    signalled: list[tuple[str, str]] = []

    class Handle:
        def __init__(self, namespace: str, workflow_id: str) -> None:
            self._key = (namespace, workflow_id)

        async def signal(self, name: str, trigger: str) -> None:
            signalled.append(self._key)

    class Client:
        def __init__(self, namespace: str) -> None:
            self.namespace = namespace

        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle(self.namespace, workflow_id)

    async def connect(target, settings, *, namespace: str = ""):
        return Client(namespace)

    async def move(client, settings, workflow_id):
        repinned.append((client.namespace, workflow_id))

    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script, "PostgresSuspensionStore", lambda: store)
    monkeypatch.setattr(script.temporal_client, "connect", connect)
    monkeypatch.setattr(script, "move_to_current_version", move)

    await script.main(tenant)

    assert repinned == expected
    assert signalled == expected
