"""Review-worker startup checks for verdict signing and trust-root change auditing.

Every review verdict is signed with the tenant's own key. The preflight fails the worker fast
when the key or trust root is not usable, or when the signing key is not an active key of the
worker's ``TENANT``, so a misconfiguration surfaces at startup rather than on the first review.
The audit records a trust-root change for the worker's tenant when the loaded bundle differs from
the last one the tenant recorded, so every change leaves an audit trail.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from scripts.config import Settings, get_settings

from services.orchestration.signing_keys import (
    SigningKeyError,
    public_key_of,
    review_signing_key_path,
)
from services.review.trust_root import (
    TrustRoot,
    TrustRootError,
    audit_trust_root_change,
    load_trust_root,
    parse_trust_root,
)

log = logging.getLogger(__name__)

_AUDIT_EVENT_TYPE = "review_trust_root_change"
_AUDIT_ACTOR = "review-worker"
_AUDIT_TASK_ID = "system"
_AUDIT_EXECUTION_ID = "review-trust-root"


class ReviewSigningConfigError(RuntimeError):
    """Signing is enabled but the signing key or trust root is not usable."""


def review_signing_preflight(settings: Settings | None = None) -> None:
    """Fail fast without a usable signing key and trust root.

    The signing key must be an active key of the worker's ``TENANT`` in the trust root, so a
    worker without ``TENANT`` or holding another tenant's key refuses to start.
    """
    resolved = settings or get_settings()
    missing = [
        name
        for name, value in (
            (
                "REVIEW_SIGNING_KEY or REVIEW_SIGNING_KEY_PATH",
                resolved.review_signing_key or resolved.review_signing_key_path,
            ),
            ("REVIEW_TRUST_ROOT_PATH", resolved.review_trust_root_path),
        )
        if not value
    ]
    if missing:
        raise ReviewSigningConfigError(
            ", ".join(missing)
            + " is not set. Every review verdict is signed with the tenant's own key, so "
            "provision the signing key and the trust root."
        )
    try:
        key_path = review_signing_key_path(resolved)
    except SigningKeyError as exc:
        raise ReviewSigningConfigError(str(exc)) from exc
    if not Path(key_path).is_file():
        raise ReviewSigningConfigError(f"review signing key not found at {key_path}")
    trust_root = load_trust_root(resolved.review_trust_root_path)
    from rebar.attest.sshsig import ensure_available

    ensure_available()
    _require_tenant_signing_key(trust_root, resolved.tenant.strip(), key_path)


def _key_material(public_key: str) -> tuple[str, ...]:
    return tuple(public_key.split()[:2])


def _require_tenant_signing_key(trust_root: TrustRoot, tenant: str, key_path: str) -> None:
    if not tenant:
        raise ReviewSigningConfigError(
            "TENANT is not set, so the review worker has no tenant key in the trust root. "
            "Set TENANT."
        )
    try:
        signing_key = _key_material(public_key_of(key_path))
    except SigningKeyError as exc:
        raise ReviewSigningConfigError(str(exc)) from exc
    active = {_key_material(key.public_key) for key in trust_root.active_keys(tenant)}
    if signing_key not in active:
        raise ReviewSigningConfigError(
            f"the review signing key is not an active key of tenant {tenant!r} in the trust "
            "root. Provision the tenant's own signing key, or add its public key to the trust "
            f"root under tenant {tenant!r}."
        )


class _CollectingSink:
    def __init__(self) -> None:
        self.event: dict[str, Any] | None = None

    def record(self, event: dict[str, Any]) -> None:
        self.event = event


def plan_trust_root_audit(old: TrustRoot | None, new: TrustRoot) -> dict[str, Any] | None:
    """Return the audit event for a trust-root change, or None when unchanged."""
    if old is not None and old.content_fingerprint() == new.content_fingerprint():
        return None
    sink = _CollectingSink()
    audit_trust_root_change(sink, actor=_AUDIT_ACTOR, old=old, new=new)
    return sink.event


async def audit_review_trust_root(settings: Settings | None = None) -> str | None:
    """Record a trust-root change to the audit store when the bundle differs.

    Returns the change summary when a record is written, or None without a trust root or
    when the bundle is unchanged since the last one the worker's tenant recorded.
    """
    resolved = settings or get_settings()
    if not resolved.review_trust_root_path:
        return None
    new = load_trust_root(resolved.review_trust_root_path)
    old = await _latest_audited_trust_root(resolved.tenant)
    event = plan_trust_root_audit(old, new)
    if event is None:
        return None
    await _write_audit(resolved.tenant, new, event)
    return event["change"]


async def _latest_audited_trust_root(tenant: str) -> TrustRoot | None:
    from database.models.schema import audit_events
    from sqlalchemy import select

    from services.orchestration.temporal_activities.persistence import _get_engine

    stmt = (
        select(audit_events.c.artifact_hashes)
        .where(audit_events.c.event_type == _AUDIT_EVENT_TYPE, audit_events.c.tenant == tenant)
        .order_by(audit_events.c.created_at.desc())
        .limit(1)
    )
    engine = _get_engine()
    async with engine.connect() as conn:
        row = (await conn.execute(stmt)).first()
    if not row or not row[0]:
        return None
    snapshot = row[0].get("snapshot")
    if not snapshot:
        return None
    try:
        return parse_trust_root(snapshot)
    except TrustRootError:
        return None


async def _write_audit(tenant: str, new: TrustRoot, event: dict[str, Any]) -> None:
    from services.orchestration.temporal_activities.persistence import (
        AuditEvent,
        record_audit_event,
    )

    # The id is unique to this record, because an id another tenant can predict could be
    # inserted by that tenant first, and the conflict would drop this record.
    await record_audit_event(
        AuditEvent(
            event_id=f"trust-root-{tenant}-{new.content_fingerprint()[:16]}-{uuid.uuid4().hex}",
            tenant=tenant,
            task_id=_AUDIT_TASK_ID,
            execution_id=_AUDIT_EXECUTION_ID,
            event_type=_AUDIT_EVENT_TYPE,
            reason=event["change"],
            artifact_hashes=event,
        )
    )
