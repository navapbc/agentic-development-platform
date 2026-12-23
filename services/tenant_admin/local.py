"""The local stack's stand-ins for the AWS resources a tenant has in AWS.

The registry lives in a directory, DirectoryObjects, which answers the S3 calls the registry makes
with the same conditional writes. A local tenant's secrets, bundle, ticket store, and workspace
come from config/local/tenants/<tenant>/ and config/local/tenants/<tenant>.env, and inv local-up
renders and applies its namespaces, so each AWS-only resource records where its local counterpart
lives and creates nothing.
"""

from __future__ import annotations

import fcntl
import hashlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from botocore.exceptions import ClientError

from services.tenant_admin import model


def _error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class DirectoryObjects:
    """The S3 calls the tenant registry makes, over the files of one directory."""

    def __init__(self, root: Path) -> None:
        self._root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root.resolve()):
            raise _error("InvalidObjectName", "PutObject")
        return path

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with (self._root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def _etag(body: bytes) -> str:
        return f'"{hashlib.sha256(body).hexdigest()}"'

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        IfNoneMatch: str | None = None,  # noqa: N803
        IfMatch: str | None = None,  # noqa: N803
        ContentType: str | None = None,  # noqa: N803
    ) -> dict[str, str]:
        path = self._path(Key)
        with self._locked():
            current = path.read_bytes() if path.is_file() else None
            if IfNoneMatch == "*" and current is not None:
                raise _error("PreconditionFailed", "PutObject")
            if IfMatch is not None and (current is None or self._etag(current) != IfMatch):
                raise _error("PreconditionFailed", "PutObject")
            path.parent.mkdir(parents=True, exist_ok=True)
            staged = path.with_name(f".{path.name}.staged")
            staged.write_bytes(Body)
            staged.replace(path)
        etag = self._etag(Body)
        return {"ETag": etag, "VersionId": etag.strip('"')[:16]}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        path = self._path(Key)
        if not path.is_file():
            raise _error("NoSuchKey", "GetObject")
        body = path.read_bytes()
        etag = self._etag(body)
        return {"Body": _Body(body), "ETag": etag, "VersionId": etag.strip('"')[:16]}

    def get_paginator(self, operation: str) -> Any:
        if operation != "list_objects_v2":
            raise ValueError(f"{operation} is not a call the registry makes")
        return SimpleNamespace(paginate=self._pages)

    def _pages(self, *, Bucket: str, Prefix: str) -> list[dict[str, Any]]:  # noqa: N803
        keys = sorted(
            path.relative_to(self._root).as_posix()
            for path in self._root.rglob("*")
            if path.is_file() and not path.name.startswith(".")
        )
        return [{"Contents": [{"Key": key} for key in keys if key.startswith(Prefix)]}]


class _Body:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body


class LocalStandIn:
    """A resource that has no local counterpart to create, recorded as where the local stack
    keeps its equivalent."""

    def __init__(self, where: str) -> None:
        self._where = where

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        return {"local": self._where.format(tenant=tenant)}

    async def release(self, tenant: str, identifiers: Any) -> None:
        return None

    async def refresh_policy(self, tenant: str, identifiers: Any) -> None:
        return None

    async def sync_subscriptions(
        self, tenant: str, identifiers: Any, addresses: list[str]
    ) -> dict[str, list[str]]:
        return {"subscribed": [], "unsubscribed": []}


class LocalSigningProfile(LocalStandIn):
    """The local stack verifies no image signature, so a local tenant has no signing profile."""

    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        return ""


def local_stand_ins() -> dict[str, Any]:
    settings = "config/local/tenants/{tenant}.env"
    bundle = "config/local/tenants/{tenant}/"
    return {
        model.KMS_KEY: LocalStandIn(settings),
        model.WORKER_ROLE: LocalStandIn("the tenant-{tenant} service accounts"),
        model.REVIEW_ROLE: LocalStandIn("the tenant-{tenant}-review service accounts"),
        model.GATEWAY_ROLE: LocalStandIn("the tenant-{tenant} mcp-gateway service account"),
        model.IMAGE_CREATION_ROLE: LocalStandIn("the local registry"),
        model.SECRETS: LocalStandIn(settings),
        model.IMAGE_REPOSITORIES: LocalStandIn("the local registry"),
        model.SIGNING_PROFILE: LocalSigningProfile(""),
        model.UPLOAD_ACCESS: LocalStandIn(bundle),
        model.TICKET_STORE: LocalStandIn(bundle),
        model.TICKET_FOLDER: LocalStandIn("tenants/{tenant}/ of the rebar-tickets bucket in MinIO"),
        model.WORKSPACE: LocalStandIn("the tenant-{tenant} workspace volume"),
        model.POD_IDENTITY: LocalStandIn("the tenant-{tenant} service accounts"),
        model.VERIFIER_ROLE: LocalStandIn("the tenant-{tenant}-sandbox service accounts"),
        model.VERIFIER_POD_IDENTITY: LocalStandIn("the tenant-{tenant}-sandbox service accounts"),
        model.WEBHOOK_SECRETS: LocalStandIn(settings),
        model.ALERT_TOPIC: LocalStandIn("Mailpit, which receives every local alert email"),
        model.DEPLOY: LocalStandIn("inv local-up renders " + bundle),
    }


def local_password(config_dir: Path) -> Any:
    """Return the reader of a local tenant's database password, its settings file's PGPASSWORD."""
    from scripts.tenant_config import read_tenant_settings

    def password(tenant: str) -> str | None:
        values = read_tenant_settings(config_dir / "tenants", tenant) or {}
        value = values.get("PGPASSWORD", "")
        if not value:
            raise RuntimeError(
                f"config/local/tenants/{tenant}.env holds no PGPASSWORD for the tenant's database "
                "role. Run uv run python -m scripts.local_secrets"
            )
        return value

    return password
