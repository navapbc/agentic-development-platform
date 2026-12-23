"""Evidence-artifact persistence for verified review attestations."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from database.engine import shared_platform_engine
from database.models.schema import evidence_artifacts, executions
from scripts.config import Settings, get_settings
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from services.review.attestation import content_hash
from services.review.classification import (
    CLASSIFICATION_AUDIT,
    CLASSIFICATION_STANDARD,
    validate_classification,
)

PLAN_COMPONENT = "plan"
PULL_REQUEST_SUMMARY_COMPONENT = "pull-request-summary"
APPROVAL_COMPONENT = "approval"
DECISION_COMPONENT = "decision"
PROMPT_REFERENCE_COMPONENT = "prompt-reference"
BUILD_AND_TEST_COMPONENT = "build-and-test"


@dataclass(frozen=True)
class EvidenceRecord:
    artifact_id: str
    execution_id: str
    content_hash: str
    source_component: str
    classification: str
    retention: str | None = None
    location: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_classification(self.classification)


@runtime_checkable
class EvidenceSink(Protocol):
    async def persist(self, record: EvidenceRecord) -> str: ...


class EvidenceObjectStoreConfigError(RuntimeError):
    """The evidence object store is enabled but not usable."""


def resolve_retention(record: EvidenceRecord, settings: Settings) -> EvidenceRecord:
    """Return the record with its retention set, in days.

    Precedence is the record's own numeric retention, then the classification mapping,
    then the baseline ``evidence_retention_days``, so every stored record carries a
    retention and a per-classification window overrides the baseline.
    """
    current = (record.retention or "").strip()
    if current.isdigit():
        return record
    days = settings.evidence_retention_classification_days.get(
        record.classification, settings.evidence_retention_days
    )
    return replace(record, retention=str(days))


class PostgresEvidenceSink:
    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine

    def _get_engine(self) -> AsyncEngine:
        if self._engine is None:
            self._engine = shared_platform_engine()
        return self._engine

    async def persist(self, record: EvidenceRecord) -> str:
        """Record the evidence for its execution and return the artifact id the row holds.

        A record whose content the execution already holds writes no row, and the id of the
        stored row is returned in place of the record's own id.
        """
        record = resolve_retention(record, get_settings())
        execution_tenant = (
            select(executions.c.tenant)
            .where(executions.c.execution_id == record.execution_id)
            .scalar_subquery()
        )
        stmt = (
            insert(evidence_artifacts)
            .values(
                artifact_id=record.artifact_id,
                execution_id=record.execution_id,
                content_hash=record.content_hash,
                source_component=record.source_component,
                classification=record.classification,
                retention=record.retention,
                location=record.location,
                metadata=record.metadata or None,
                tenant=func.coalesce(execution_tenant, ""),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    evidence_artifacts.c.execution_id,
                    evidence_artifacts.c.content_hash,
                ]
            )
            .returning(evidence_artifacts.c.artifact_id)
        )
        stored = select(evidence_artifacts.c.artifact_id).where(
            evidence_artifacts.c.execution_id == record.execution_id,
            evidence_artifacts.c.content_hash == record.content_hash,
        )
        engine = self._get_engine()
        async with engine.begin() as conn:
            inserted = (await conn.execute(stmt)).scalar_one_or_none()
            if inserted is not None:
                return inserted
            return (await conn.execute(stored)).scalar_one()


class ObjectStoreWriter:
    """Writes content-addressed objects to an S3-compatible store under Object Lock.

    A repeated write of the same key is idempotent, and each written object carries an
    Object Lock retention that a delete or an overwrite cannot bypass within the window.
    Shared by the evidence sink and the audit path so both write the same way. Every call it
    makes is one PutObject or GetObjectLockConfiguration, so a writer needs no s3:ListBucket.
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._client: Any = None

    @property
    def bucket(self) -> str:
        return self._settings.evidence_object_store_bucket

    def _get_client(self) -> Any:
        if self._client is None:
            from scripts.aws_clients import s3_client

            s = self._settings
            self._client = s3_client(
                region=s.evidence_object_store_region or s.aws_region,
                endpoint_url=s.evidence_object_store_endpoint_url,
                access_key=s.evidence_object_store_access_key,
                secret_key=s.evidence_object_store_secret_key,
            )
        return self._client

    def _encryption(self) -> dict[str, str]:
        key = self._settings.tenant_kms_key_arn
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key} if key else {}

    def put_locked(self, key: str, body: bytes, *, retention_days: int) -> str:
        """Write ``body`` at ``key`` under Object Lock unless the key already holds an object.

        The write is conditional on the key being absent, so a repeated write answers 412 and
        leaves the first object in place. A tenant process encrypts with its tenant's key, and a
        process without one leaves the encryption to the bucket's default.
        """
        from botocore.exceptions import ClientError

        client = self._get_client()
        bucket = self.bucket
        retain_until = datetime.now(UTC) + timedelta(days=retention_days)
        try:
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType="application/json",
                ObjectLockMode=self._settings.evidence_object_lock_mode,
                ObjectLockRetainUntilDate=retain_until,
                IfNoneMatch="*",
                **self._encryption(),
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "PreconditionFailed":
                raise
        return f"s3://{bucket}/{key}"

    def check_reachable_and_locked(self) -> None:
        """Raise EvidenceObjectStoreConfigError when the bucket is unreachable or unlocked.

        Reading the lock configuration reaches the bucket, so one call answers both.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        client = self._get_client()
        try:
            client.get_object_lock_configuration(Bucket=self.bucket)
        except (ClientError, BotoCoreError) as exc:
            raise EvidenceObjectStoreConfigError(
                f"evidence bucket {self.bucket!r} is unreachable or does not have Object Lock "
                f"enabled: {exc}"
            ) from exc


class ObjectStoreEvidenceSink:
    """Persist each evidence object to an S3-compatible store under Object Lock.

    The object is keyed by the process's tenant and the record's execution and content hash, so
    a repeated write of the same content for one execution is idempotent, and each execution's
    index row locates an object whose body names that execution. The object location is then
    recorded on the Postgres index so a reader resolves the object by id.
    """

    def __init__(
        self,
        index: EvidenceSink | None = None,
        settings: Settings | None = None,
        writer: ObjectStoreWriter | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._index = index or PostgresEvidenceSink()
        self._writer = writer or ObjectStoreWriter(self._settings)

    def _retention_days(self, record: EvidenceRecord) -> int:
        configured = (record.retention or "").strip()
        if configured.isdigit():
            return int(configured)
        return self._settings.evidence_retention_days

    async def persist(self, record: EvidenceRecord) -> str:
        record = resolve_retention(record, self._settings)
        key = evidence_object_key(self._settings.tenant, record)
        body = json.dumps(_serialize(record), sort_keys=True).encode("utf-8")
        location = await asyncio.to_thread(
            self._writer.put_locked, key, body, retention_days=self._retention_days(record)
        )
        return await self._index.persist(replace(record, location=location))


def evidence_object_key(tenant: str, record: EvidenceRecord) -> str:
    return f"tenants/{tenant}/evidence/{record.execution_id}/{record.content_hash}"


def _audit_object_key(event: dict[str, Any]) -> str:
    """Key an audit event under its tenant's prefix, or the platform's for an event of no tenant.

    Only platform roles write the platform prefix.
    """
    tenant = str(event.get("tenant") or "")
    prefix = f"tenants/{tenant}" if tenant else "platform"
    return f"{prefix}/audit/{event['event_id']}"


def _serialize(record: EvidenceRecord) -> dict[str, Any]:
    return {
        "artifact_id": record.artifact_id,
        "execution_id": record.execution_id,
        "content_hash": record.content_hash,
        "source_component": record.source_component,
        "classification": record.classification,
        "retention": record.retention,
        "metadata": record.metadata or {},
    }


async def persist_audit_object(
    event: dict[str, Any],
    settings: Settings | None = None,
    writer: ObjectStoreWriter | None = None,
) -> str | None:
    """Write an audit event to the object store under Object Lock and return its location.

    A no-op that returns None when the object store is disabled. The object is keyed by the
    event's tenant and id, and the audit row stores the returned location, which a reader
    resolves the object through.
    """
    resolved = settings or get_settings()
    if not resolved.evidence_object_store_enabled:
        return None
    key = _audit_object_key(event)
    body = json.dumps(event, sort_keys=True, default=str).encode("utf-8")
    store = writer or ObjectStoreWriter(resolved)
    retention_days = resolved.evidence_retention_classification_days.get(
        CLASSIFICATION_AUDIT, resolved.evidence_retention_days
    )
    return await asyncio.to_thread(store.put_locked, key, body, retention_days=retention_days)


def build_evidence_sink(settings: Settings | None = None) -> EvidenceSink:
    """Return the object-store sink over the Postgres index when enabled, else Postgres."""
    resolved = settings or get_settings()
    if resolved.evidence_object_store_enabled:
        return ObjectStoreEvidenceSink(settings=resolved)
    return PostgresEvidenceSink()


def evidence_content_hash(body: dict[str, Any]) -> str:
    """Content address an artifact body with the prefixed digest the sink keys on."""
    return f"sha256:{content_hash(body)}"


async def persist_artifact_evidence(
    *,
    execution_id: str,
    source_component: str,
    body: dict[str, Any],
    classification: str = CLASSIFICATION_STANDARD,
    metadata: dict[str, Any] | None = None,
) -> str:
    """Persist one artifact body through the sink and return its artifact id.

    The content hash covers the canonical body, so a replayed activity writes the same
    key for the execution, and the sink keeps the first record and returns its id.
    """
    record = EvidenceRecord(
        artifact_id=uuid.uuid4().hex,
        execution_id=execution_id,
        content_hash=evidence_content_hash(body),
        source_component=source_component,
        classification=classification,
        metadata=metadata or {},
    )
    return await build_evidence_sink().persist(record)


def evidence_object_store_preflight(settings: Settings | None = None) -> None:
    """Fail the worker fast when the evidence object store is enabled but unusable.

    A no-op when the object store is disabled. When enabled it checks that boto3 is
    installed, the bucket is reachable, and Object Lock is enabled on the bucket, so a
    misconfiguration surfaces at startup rather than on the first evidence write.
    """
    resolved = settings or get_settings()
    if not resolved.evidence_object_store_enabled:
        return
    if not resolved.evidence_object_store_bucket:
        raise EvidenceObjectStoreConfigError(
            "EVIDENCE_OBJECT_STORE_BUCKET must be set when the evidence object store is enabled"
        )
    try:
        import boto3  # noqa: F401
    except ImportError as exc:
        raise EvidenceObjectStoreConfigError(
            "boto3 is required for the evidence object store; install the storage extra"
        ) from exc

    ObjectStoreWriter(resolved).check_reachable_and_locked()
