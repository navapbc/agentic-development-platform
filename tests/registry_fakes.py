"""A tenant config bucket holding tenant registry records, for the readers of the registry."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts.tenant_registry import RECORD_PREFIX, State, TenantRecord, record_key
from tests.support import hermetic_settings

BUCKET = "agentic-tenant-config"


def record(name: str, state: State = State.ACTIVE, **resources: Any) -> TenantRecord:
    return TenantRecord.from_dict(
        {
            "name": name,
            "description": f"{name} tenant",
            "desired_state": state.value,
            "observed_state": state.value,
            "resources": resources,
        }
    )


class RegistryBucket:
    """The records of a tenant config bucket, whose reads fail while `failing` is set."""

    def __init__(self, *records: TenantRecord) -> None:
        self.records = {item.name: item for item in records}
        self.failing = False

    def put(self, item: TenantRecord) -> None:
        self.records[item.name] = item

    def _refuse_while_failing(self, operation: str) -> None:
        if self.failing:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, operation)

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._refuse_while_failing("GetObject")
        for item in self.records.values():
            if record_key(item.name) == Key:
                body = json.dumps(item.to_dict()).encode()
                return {"Body": io.BytesIO(body), "ETag": f'"{Key}"', "VersionId": "v1"}
        raise ClientError({"Error": {"Code": "NoSuchKey", "Message": Key}}, "GetObject")

    def get_paginator(self, operation: str) -> SimpleNamespace:
        assert operation == "list_objects_v2"
        return SimpleNamespace(paginate=self._pages)

    def _pages(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:
        self._refuse_while_failing("ListObjectsV2")
        assert Prefix == RECORD_PREFIX
        return [{"Contents": [{"Key": record_key(name)} for name in sorted(self.records)]}]


def serve_registry(monkeypatch: pytest.MonkeyPatch, bucket: RegistryBucket) -> None:
    """Serve the bucket's records to every registry reader in the process."""
    monkeypatch.setattr(
        "services.integration.tenant_config.config_bucket_client", lambda settings: bucket
    )


def platform_settings(**overrides: Any) -> Any:
    """Return the settings of a platform process that reads the registry."""
    overrides.setdefault("tenant", "")
    overrides.setdefault("tenant_config_bucket", BUCKET)
    return hermetic_settings(**overrides)
