"""Determinism manifest: the first audit event of an execution, pinning its inputs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Protocol

from database.engine import shared_platform_engine
from database.models.schema import audit_events, executions
from scripts.config import get_settings
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

MANIFEST_EVENT_TYPE = "determinism_manifest"
BUNDLE_ADOPTED_EVENT = "CONFIG_BUNDLE_ADOPTED"


@dataclass(frozen=True)
class DeterminismManifest:
    execution_id: str
    task_id: str
    snapshot_version: int
    repository_sha: str = ""
    policy_bundle_version: str = ""
    prompt_versions: dict[str, str] = field(default_factory=dict)
    resolved_models: dict[str, str] = field(default_factory=dict)
    gate_versions: dict[str, str] = field(default_factory=dict)
    gate_config_hash: str = ""
    tenant: str = ""
    config_bundle: dict[str, Any] = field(default_factory=dict)
    runtime_profile: str = ""
    image_digests: dict[str, str] = field(default_factory=dict)
    """Each tagged image reference the run's config names, mapped to the digest reference it
    resolved to when the run started."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant": self.tenant,
            "config_bundle": dict(self.config_bundle),
            "runtime_profile": self.runtime_profile,
            "image_digests": dict(self.image_digests),
            "snapshot_version": self.snapshot_version,
            "repository_sha": self.repository_sha,
            "policy_bundle_version": self.policy_bundle_version,
            "prompt_versions": dict(self.prompt_versions),
            "resolved_models": dict(self.resolved_models),
            "gate_versions": dict(self.gate_versions),
            "gate_config_hash": self.gate_config_hash,
        }


@dataclass(frozen=True)
class ManifestRecord:
    event_id: str
    manifest: DeterminismManifest


def manifest_event_id(execution_id: str) -> str:
    return hashlib.sha256(f"{MANIFEST_EVENT_TYPE}:{execution_id}".encode()).hexdigest()


def _execution_columns(manifest: DeterminismManifest) -> dict[str, Any]:
    return {
        "repository_sha": manifest.repository_sha or None,
        "policy_bundle_version": manifest.policy_bundle_version or None,
        "prompt_versions": dict(manifest.prompt_versions) or None,
        "resolved_models": dict(manifest.resolved_models) or None,
    }


class ManifestStore(Protocol):
    async def record(self, manifest: DeterminismManifest) -> ManifestRecord: ...


class PostgresManifestStore:
    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine

    def _get_engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = shared_platform_engine()
        return self._engine

    async def record(self, manifest: DeterminismManifest) -> ManifestRecord:
        event_id = manifest_event_id(manifest.execution_id)
        engine = self._get_engine()
        async with engine.begin() as conn:
            await conn.execute(
                update(executions)
                .where(executions.c.execution_id == manifest.execution_id)
                .values(**_execution_columns(manifest))
            )
            await conn.execute(
                insert(audit_events)
                .values(
                    event_id=event_id,
                    task_id=manifest.task_id,
                    execution_id=manifest.execution_id,
                    event_type=MANIFEST_EVENT_TYPE,
                    policy_version=manifest.policy_bundle_version or None,
                    correlation_ids=manifest.to_dict(),
                    tenant=manifest.tenant or get_settings().tenant,
                )
                .on_conflict_do_nothing(index_elements=[audit_events.c.event_id])
            )
        return ManifestRecord(event_id, manifest)


def bundle_adopted_event_id(execution_id: str, epoch: int) -> str:
    return f"{execution_id}:{BUNDLE_ADOPTED_EVENT}:{epoch}"


@dataclass(frozen=True)
class RecordedPin:
    """What a run pinned for one pin epoch."""

    tenant: str
    config_bundle: dict[str, Any]
    image_digests: dict[str, str] = field(default_factory=dict)


async def recorded_pin(
    execution_id: str, engine: AsyncEngine | None = None, *, epoch: int = 0
) -> RecordedPin | None:
    """Return the tenant, config bundle identity, and image digests a run pinned, or None.

    Epoch 0 is what the manifest recorded, and each later epoch what a Redo adopted.
    """
    resolved = engine or shared_platform_engine()
    event_id = (
        bundle_adopted_event_id(execution_id, epoch) if epoch else manifest_event_id(execution_id)
    )
    async with resolved.connect() as conn:
        row = (
            await conn.execute(
                select(audit_events.c.correlation_ids).where(audit_events.c.event_id == event_id)
            )
        ).first()
    if row is None or not row[0]:
        return None
    payload = row[0]
    return RecordedPin(
        tenant=str(payload.get("tenant") or ""),
        config_bundle=dict(payload.get("config_bundle") or {}),
        image_digests=dict(payload.get("image_digests") or {}),
    )


async def recorded_config_bundle(
    execution_id: str, engine: AsyncEngine | None = None, *, epoch: int = 0
) -> tuple[str, dict[str, Any]] | None:
    """Return the tenant and config bundle identity a run pinned for an epoch, or None."""
    pin = await recorded_pin(execution_id, engine, epoch=epoch)
    if pin is None or not pin.config_bundle:
        return None
    return pin.tenant, pin.config_bundle


class InMemoryManifestStore:
    def __init__(self) -> None:
        self.executions: dict[str, dict[str, Any]] = {}
        self.events: list[ManifestRecord] = []

    async def record(self, manifest: DeterminismManifest) -> ManifestRecord:
        event_id = manifest_event_id(manifest.execution_id)
        self.executions[manifest.execution_id] = _execution_columns(manifest)
        record = ManifestRecord(event_id, manifest)
        if all(existing.event_id != event_id for existing in self.events):
            self.events.append(record)
        return record
