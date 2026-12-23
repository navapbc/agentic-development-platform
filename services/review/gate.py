"""The review gate: run the kernel, sign the verdict with the tenant's key, persist evidence."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from scripts.config import Settings, get_settings

from services.review.attestation import Attestor, ReviewAttestationError
from services.review.classification import (
    CLASSIFICATION_SECURITY,
    CLASSIFICATION_STANDARD,
)
from services.review.evidence import EvidenceRecord, EvidenceSink
from services.review.kernel import ReviewKernel
from services.review.types import RawReview, ReviewInput, ReviewResult, ReviewStage

SOURCE_COMPONENT = "review-kernel"


def _classification_for_stage(stage: ReviewStage) -> str:
    if stage is ReviewStage.SECURITY_REVIEW:
        return CLASSIFICATION_SECURITY
    return CLASSIFICATION_STANDARD


class ReviewSigningNotConfigured(ReviewAttestationError):
    """The review signing key or trust root is missing, or the run has no tenant."""


def select_attestor(
    stage: ReviewStage, settings: Settings | None = None, *, tenant: str
) -> Attestor:
    """Select the verdict attestor for a review stage of a run of ``tenant``.

    Every verdict is signed with the tenant's own review signing key. A stage fails closed when
    the signing key or trust root is not configured, or when the run has no tenant. The attestor
    signs under the principal of ``tenant`` and verifies against only the active keys of
    ``tenant``, so a verdict signed with another tenant's key fails.
    """
    resolved = settings or get_settings()
    has_key = bool(resolved.review_signing_key or resolved.review_signing_key_path)
    if not has_key or not resolved.review_trust_root_path:
        raise ReviewSigningNotConfigured(
            f"the review signing key or review_trust_root_path is not set for stage {stage.value}"
        )
    if not tenant:
        raise ReviewSigningNotConfigured(
            f"the run of stage {stage.value} has no tenant, so no tenant key can verify its verdict"
        )
    from services.orchestration.signing_keys import SigningKeyError, review_signing_key_path
    from services.review.attestation import SshsigAttestor
    from services.review.trust_root import load_trust_root, review_principal

    trust_root = load_trust_root(resolved.review_trust_root_path)
    try:
        key_path = review_signing_key_path(resolved)
    except SigningKeyError as exc:
        raise ReviewSigningNotConfigured(str(exc)) from exc
    return SshsigAttestor(
        key_path=key_path,
        principal=review_principal(tenant),
        trust_root=trust_root.allowed_signers(tenant),
    )


def verdict_payload(review: ReviewInput, raw: RawReview) -> dict[str, Any]:
    return {
        "stage": review.stage.value,
        "subject_ref": review.subject_ref,
        "context_ref": review.context_ref,
        "prompt_name": review.prompt_name,
        "prompt_version": review.prompt_version,
        "verdict": raw.verdict.value,
        "summary": raw.summary,
        "findings": [
            {
                "finding_id": f.finding_id,
                "severity": f.severity,
                "blocking": f.blocking,
                "title": f.title,
                "detail": f.detail,
                "location": f.location,
            }
            for f in raw.findings
        ],
        "coaching": list(raw.coaching),
        "provenance": [
            {"leg": p.leg, "tier": p.tier, "model_id": p.model_id} for p in raw.provenance
        ],
    }


class ReviewGate:
    def __init__(
        self,
        kernel: ReviewKernel,
        sink: EvidenceSink,
        attestor: Attestor,
        *,
        retention: str | None = None,
    ) -> None:
        self._kernel = kernel
        self._sink = sink
        self._attestor = attestor
        self._retention = retention

    async def review(self, review: ReviewInput, *, execution_id: str) -> ReviewResult:
        raw = await asyncio.to_thread(self._kernel.run, review)
        payload = verdict_payload(review, raw)
        attestation = self._attestor.sign(payload)
        if not self._attestor.verify(attestation, payload):
            raise ReviewAttestationError(
                f"review attestation failed to verify for stage {review.stage.value}"
            )
        record = EvidenceRecord(
            artifact_id=uuid.uuid4().hex,
            execution_id=execution_id,
            content_hash=attestation.content_hash,
            source_component=SOURCE_COMPONENT,
            classification=_classification_for_stage(review.stage),
            retention=self._retention,
            location=None,
            metadata={
                "stage": review.stage.value,
                "verdict": raw.verdict.value,
                "prompt_name": review.prompt_name,
                "prompt_version": review.prompt_version,
                "algorithm": attestation.algorithm,
                "key_id": attestation.key_id,
                "issued_at": attestation.issued_at,
                "signature": attestation.signature,
                "envelope": attestation.envelope,
                "finding_count": len(raw.findings),
                "findings": payload["findings"],
                "summary": raw.summary,
                "provenance": payload["provenance"],
            },
        )
        await self._sink.persist(record)
        return ReviewResult(
            stage=review.stage,
            subject_ref=review.subject_ref,
            prompt_name=review.prompt_name,
            prompt_version=review.prompt_version,
            verdict=raw.verdict,
            findings=raw.findings,
            coaching=raw.coaching,
            provenance=raw.provenance,
            summary=raw.summary,
            attestation=attestation,
            usage=raw.usage,
        )
