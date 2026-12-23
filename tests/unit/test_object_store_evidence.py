"""Unit tests for the object-store evidence sink with a fake S3 client.

These exercise the write keyed by execution and content hash, the Object Lock retention
arguments, the idempotent skip on a repeated write, and the object location recorded on the
index, without a running object store.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from botocore.exceptions import ClientError
from services.review.evidence import (
    EvidenceRecord,
    ObjectStoreEvidenceSink,
    ObjectStoreWriter,
    persist_audit_object,
)
from tests.support import hermetic_settings

TENANT_KEY = "arn:aws:kms:us-east-1:111111111111:key/tenant-adp"


class _FakeS3:
    """Honours If-None-Match as S3 does, answering 412 for a key that exists."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.puts: list[dict] = []
        self.refused: list[dict] = []
        self.calls: list[str] = []

    def put_object(self, **kwargs: object) -> dict:
        key = (str(kwargs["Bucket"]), str(kwargs["Key"]))
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            self.refused.append(kwargs)
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "PutObject",
            )
        self.puts.append(kwargs)
        self.objects[key] = bytes(kwargs["Body"])  # type: ignore[arg-type]
        return {}

    def head_bucket(self, **kwargs: object) -> dict:
        self.calls.append("head_bucket")
        return {}

    def get_object_lock_configuration(self, **kwargs: object) -> dict:
        self.calls.append("get_object_lock_configuration")
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}


class _CapturingIndex:
    def __init__(self) -> None:
        self.records: list[EvidenceRecord] = []

    async def persist(self, record: EvidenceRecord) -> str:
        self.records.append(record)
        return record.artifact_id


def _record(**overrides) -> EvidenceRecord:
    record = EvidenceRecord(
        artifact_id="art-1",
        execution_id="exec-1",
        content_hash="sha256:deadbeef",
        source_component="gate:code-review",
        classification="standard",
    )
    return replace(record, **overrides) if overrides else record


def _settings(**overrides):
    return hermetic_settings(
        evidence_object_store_enabled=True,
        evidence_object_store_bucket="evidence",
        evidence_object_lock_mode="COMPLIANCE",
        evidence_retention_days=30,
        tenant="adp",
        **overrides,
    )


def _writer(client: _FakeS3, settings=None) -> ObjectStoreWriter:
    writer = ObjectStoreWriter(settings or _settings())
    writer._client = client
    return writer


def _sink(index: _CapturingIndex, client: _FakeS3) -> ObjectStoreEvidenceSink:
    return ObjectStoreEvidenceSink(index=index, settings=_settings(), writer=_writer(client))


async def test_write_puts_content_addressed_object_under_object_lock():
    index, client = _CapturingIndex(), _FakeS3()
    await _sink(index, client).persist(_record())

    assert len(client.puts) == 1
    put = client.puts[0]
    assert put["Bucket"] == "evidence"
    assert put["Key"] == "tenants/adp/evidence/exec-1/sha256:deadbeef"
    assert put["ObjectLockMode"] == "COMPLIANCE"
    assert isinstance(put["ObjectLockRetainUntilDate"], datetime)


async def test_index_record_carries_the_object_location():
    index, client = _CapturingIndex(), _FakeS3()
    await _sink(index, client).persist(_record())

    assert index.records[-1].location == "s3://evidence/tenants/adp/evidence/exec-1/sha256:deadbeef"


async def test_repeated_write_of_same_content_is_idempotent():
    index, client = _CapturingIndex(), _FakeS3()
    sink = _sink(index, client)
    await sink.persist(_record())
    await sink.persist(_record())

    assert len(client.puts) == 1
    assert len(client.refused) == 1
    assert len(index.records) == 2
    assert index.records[-1].location == "s3://evidence/tenants/adp/evidence/exec-1/sha256:deadbeef"


async def test_every_write_is_conditional_on_the_key_being_absent():
    index, client = _CapturingIndex(), _FakeS3()
    await _sink(index, client).persist(_record())

    assert client.puts[0]["IfNoneMatch"] == "*"


async def test_a_write_encrypts_with_the_tenant_key_when_the_tenant_has_one():
    client = _FakeS3()
    settings = _settings().model_copy(update={"tenant_kms_key_arn": TENANT_KEY})
    await ObjectStoreEvidenceSink(
        index=_CapturingIndex(), settings=settings, writer=_writer(client, settings)
    ).persist(_record())

    put = client.puts[0]
    assert (put["ServerSideEncryption"], put["SSEKMSKeyId"]) == ("aws:kms", TENANT_KEY)


async def test_a_write_without_a_tenant_key_leaves_encryption_to_the_bucket():
    client = _FakeS3()
    await _sink(_CapturingIndex(), client).persist(_record())

    assert "ServerSideEncryption" not in client.puts[0]
    assert "SSEKMSKeyId" not in client.puts[0]


async def test_record_retention_days_override_the_configured_window():
    index, client = _CapturingIndex(), _FakeS3()
    before = datetime.now().astimezone()
    await _sink(index, client).persist(_record(retention="1"))

    retain_until = client.puts[0]["ObjectLockRetainUntilDate"]
    assert (retain_until - before).days < 2


async def test_configured_retention_is_applied_to_a_record_without_one():
    index, client = _CapturingIndex(), _FakeS3()
    await _sink(index, client).persist(_record())

    assert index.records[-1].retention == "30"


async def test_a_records_own_retention_is_respected():
    index, client = _CapturingIndex(), _FakeS3()
    await _sink(index, client).persist(_record(retention="5"))

    assert index.records[-1].retention == "5"


def test_resolve_retention_fills_unset_and_keeps_numeric():
    from services.review.evidence import resolve_retention

    settings = _settings()
    assert resolve_retention(_record(), settings).retention == "30"
    assert resolve_retention(_record(retention="5"), settings).retention == "5"
    assert resolve_retention(_record(retention=""), settings).retention == "30"


def test_resolve_retention_applies_classification_mapping():
    from services.review.evidence import resolve_retention

    settings = _settings(evidence_retention_classification_days={"security": 3650})
    assert resolve_retention(_record(classification="security"), settings).retention == "3650"
    assert resolve_retention(_record(classification="standard"), settings).retention == "30"


def test_resolve_retention_explicit_numeric_wins_over_mapping():
    from services.review.evidence import resolve_retention

    settings = _settings(evidence_retention_classification_days={"security": 3650})
    resolved = resolve_retention(_record(classification="security", retention="7"), settings)
    assert resolved.retention == "7"


async def test_audit_object_uses_classification_mapping():
    client = _FakeS3()
    settings = _settings(evidence_retention_classification_days={"audit": 3650})
    before = datetime.now().astimezone()
    await persist_audit_object(
        {"event_id": "evt-1", "kind": "gate"},
        settings=settings,
        writer=_writer(client),
    )

    retain_until = client.puts[0]["ObjectLockRetainUntilDate"]
    assert (retain_until - before).days > 3000


def test_evidence_record_rejects_unknown_classification():
    from services.review.classification import EvidenceClassificationError

    with pytest.raises(EvidenceClassificationError):
        _record(classification="final")


async def test_a_refused_write_other_than_a_precondition_propagates():
    index, client = _CapturingIndex(), _FakeS3()

    def _raise(**kwargs: object) -> dict:
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

    client.put_object = _raise  # type: ignore[method-assign]
    with pytest.raises(ClientError):
        await _sink(index, client).persist(_record())
    assert index.records == []


def test_the_startup_check_reads_only_the_lock_configuration():
    client = _FakeS3()
    _writer(client).check_reachable_and_locked()

    assert client.calls == ["get_object_lock_configuration"]


def test_the_startup_check_refuses_a_bucket_without_object_lock():
    from services.review.evidence import EvidenceObjectStoreConfigError

    client = _FakeS3()

    def _unlocked(**kwargs: object) -> dict:
        raise ClientError(
            {"Error": {"Code": "ObjectLockConfigurationNotFoundError"}},
            "GetObjectLockConfiguration",
        )

    client.get_object_lock_configuration = _unlocked  # type: ignore[method-assign]
    with pytest.raises(EvidenceObjectStoreConfigError):
        _writer(client).check_reachable_and_locked()


def test_preflight_is_a_noop_when_disabled():
    from services.review.evidence import evidence_object_store_preflight

    evidence_object_store_preflight(hermetic_settings(evidence_object_store_enabled=False))


def test_preflight_raises_when_bucket_unset():
    from services.review.evidence import (
        EvidenceObjectStoreConfigError,
        evidence_object_store_preflight,
    )

    settings = hermetic_settings(
        evidence_object_store_enabled=True, evidence_object_store_bucket=""
    )
    with pytest.raises(EvidenceObjectStoreConfigError):
        evidence_object_store_preflight(settings)


async def test_audit_object_is_a_noop_when_disabled():
    client = _FakeS3()
    result = await persist_audit_object(
        {"event_id": "e1"},
        settings=hermetic_settings(evidence_object_store_enabled=False),
        writer=_writer(client),
    )
    assert result is None
    assert client.puts == []


async def test_audit_object_writes_under_its_tenants_audit_prefix():
    client = _FakeS3()
    location = await persist_audit_object(
        {"event_id": "e1", "event_type": "REVIEW_COMPLETED", "tenant": "adp"},
        settings=_settings(),
        writer=_writer(client),
    )
    assert location == "s3://evidence/tenants/adp/audit/e1"
    assert client.puts[0]["Key"] == "tenants/adp/audit/e1"
    assert client.puts[0]["ObjectLockMode"] == "COMPLIANCE"


async def test_an_audit_object_of_no_tenant_writes_under_the_platform_prefix():
    client = _FakeS3()
    location = await persist_audit_object(
        {"event_id": "e1", "event_type": "tenant_onboarded", "tenant": ""},
        settings=_settings(),
        writer=_writer(client),
    )
    assert location == "s3://evidence/platform/audit/e1"


async def test_audit_object_repeated_write_is_idempotent():
    client = _FakeS3()
    writer = _writer(client)
    await persist_audit_object({"event_id": "e1"}, settings=_settings(), writer=writer)
    await persist_audit_object({"event_id": "e1"}, settings=_settings(), writer=writer)
    assert len(client.puts) == 1
