"""Determinism-manifest tests: first audit event pins inputs and fills execution columns."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import cast

from services.coordination.manifest import (
    DeterminismManifest,
    InMemoryManifestStore,
    RecordedPin,
    manifest_event_id,
    recorded_pin,
)
from sqlalchemy.ext.asyncio import AsyncEngine

DIGEST = "sha256:" + "b" * 64


def _manifest(**overrides) -> DeterminismManifest:
    values = {
        "execution_id": "exec-1",
        "task_id": "AGENTDEV-1",
        "snapshot_version": 3,
        "repository_sha": "a1b2c3d4",
        "policy_bundle_version": "policy/v2",
        "prompt_versions": {"plan-review": "plan-review/v1"},
        "resolved_models": {"classification-summary": "bedrock/anthropic.claude-3"},
        "gate_versions": {"code-review": "1", "semgrep": "1"},
        "gate_config_hash": "sha256:abc123",
        "tenant": "adp",
        "config_bundle": {"id": "0123456789abcdef", "source": "s3", "files": {"gates": "v1"}},
        "runtime_profile": "python-fastapi",
        "image_digests": {"registry.example/buildah:v1": f"registry.example/buildah:v1@{DIGEST}"},
    }
    values.update(overrides)
    return DeterminismManifest(**values)


def test_manifest_event_id_is_deterministic_per_execution():
    assert manifest_event_id("exec-1") == manifest_event_id("exec-1")
    assert manifest_event_id("exec-1") != manifest_event_id("exec-2")


def test_to_dict_carries_every_manifest_input():
    payload = _manifest().to_dict()
    assert payload == {
        "tenant": "adp",
        "config_bundle": {"id": "0123456789abcdef", "source": "s3", "files": {"gates": "v1"}},
        "runtime_profile": "python-fastapi",
        "image_digests": {"registry.example/buildah:v1": f"registry.example/buildah:v1@{DIGEST}"},
        "snapshot_version": 3,
        "repository_sha": "a1b2c3d4",
        "policy_bundle_version": "policy/v2",
        "prompt_versions": {"plan-review": "plan-review/v1"},
        "resolved_models": {"classification-summary": "bedrock/anthropic.claude-3"},
        "gate_versions": {"code-review": "1", "semgrep": "1"},
        "gate_config_hash": "sha256:abc123",
    }


async def test_record_writes_the_gate_set_into_the_audit_event():
    store = InMemoryManifestStore()
    record = await store.record(_manifest())
    correlation = record.manifest.to_dict()
    assert correlation["gate_versions"] == {"code-review": "1", "semgrep": "1"}
    assert correlation["gate_config_hash"] == "sha256:abc123"


async def test_record_populates_execution_manifest_columns():
    store = InMemoryManifestStore()
    await store.record(_manifest())
    columns = store.executions["exec-1"]
    assert columns == {
        "repository_sha": "a1b2c3d4",
        "policy_bundle_version": "policy/v2",
        "prompt_versions": {"plan-review": "plan-review/v1"},
        "resolved_models": {"classification-summary": "bedrock/anthropic.claude-3"},
    }


async def test_record_writes_the_manifest_audit_event():
    store = InMemoryManifestStore()
    record = await store.record(_manifest())
    assert record.event_id == manifest_event_id("exec-1")
    assert len(store.events) == 1
    assert store.events[0].event_id == record.event_id
    assert store.events[0].manifest.snapshot_version == 3


async def test_recording_twice_does_not_duplicate_the_first_event():
    store = InMemoryManifestStore()
    await store.record(_manifest())
    await store.record(_manifest())
    assert len(store.events) == 1


async def test_empty_optional_inputs_persist_as_null():
    store = InMemoryManifestStore()
    await store.record(
        DeterminismManifest(execution_id="exec-9", task_id="AGENTDEV-9", snapshot_version=1)
    )
    columns = store.executions["exec-9"]
    assert columns == {
        "repository_sha": None,
        "policy_bundle_version": None,
        "prompt_versions": None,
        "resolved_models": None,
    }


class _Engine:
    """Serve one audit event's correlation_ids the way the platform database returns them."""

    def __init__(self, correlation_ids: dict | None) -> None:
        self._row = None if correlation_ids is None else (correlation_ids,)

    @contextlib.asynccontextmanager
    async def connect(self):
        async def execute(statement):
            return SimpleNamespace(first=lambda: self._row)

        yield SimpleNamespace(execute=execute)


async def test_a_recorded_pin_carries_the_image_digests_its_run_resolved():
    payload = _manifest().to_dict()

    pin = await recorded_pin("exec-1", cast(AsyncEngine, _Engine(payload)))

    assert pin == RecordedPin(
        tenant="adp",
        config_bundle=payload["config_bundle"],
        image_digests={"registry.example/buildah:v1": f"registry.example/buildah:v1@{DIGEST}"},
    )


async def test_a_manifest_recorded_without_image_digests_reads_as_none_resolved():
    payload = _manifest().to_dict()
    del payload["image_digests"]

    pin = await recorded_pin("exec-1", cast(AsyncEngine, _Engine(payload)))

    assert pin is not None
    assert pin.image_digests == {}
    assert await recorded_pin("exec-1", cast(AsyncEngine, _Engine(None))) is None


async def test_the_postgres_store_audits_the_manifest_for_the_run_s_tenant():
    from services.coordination.manifest import PostgresManifestStore

    executed: list = []

    class _Connection:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def execute(self, statement):
            executed.append(statement)

    class _Engine:
        def begin(self):
            return _Connection()

    await PostgresManifestStore(cast(AsyncEngine, _Engine())).record(_manifest(tenant="beta"))

    audit = executed[-1].compile().params
    assert (audit["event_id"], audit["tenant"]) == (manifest_event_id("exec-1"), "beta")
