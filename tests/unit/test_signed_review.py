"""End-to-end fail-closed proof for the signed review path (U5)."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from rebar.attest.authorship import allowed_signers_from_keys
from rebar.attest.sshsig import ssh_keygen_version
from services.orchestration.temporal_activities.bedrock import ModelRequest, ModelResponse
from services.orchestration.temporal_activities.review import ReviewOutcome, ReviewRequest
from services.review.attestation import ReviewAttestationError, SshsigAttestor
from services.review.gate import ReviewGate, verdict_payload
from services.review.kernel import FakeReviewKernel
from services.review.trust_root import parse_trust_root
from services.review.types import ModelProvenance, RawReview, ReviewInput, ReviewStage, Verdict
from temporalio import activity
from temporalio.client import Client

_PRINCIPAL = "review-signer@nava"
requires_ssh_keygen = pytest.mark.skipif(
    ssh_keygen_version() is None, reason="ssh-keygen (OpenSSH >= 8.9) not available"
)
pytestmark = requires_ssh_keygen


class _RecordingSink:
    def __init__(self) -> None:
        self.records: list = []

    async def persist(self, record) -> str:
        self.records.append(record)
        return record.artifact_id


def _keygen(tmp_path: Path, name: str) -> tuple[str, str]:
    key_path = tmp_path / name
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(key_path), "-N", "", "-C", "", "-q"],
        check=True,
    )
    return str(key_path), (tmp_path / f"{name}.pub").read_text(encoding="utf-8").strip()


def _input() -> ReviewInput:
    return ReviewInput(
        stage=ReviewStage.CODE_REVIEW,
        subject_ref="sha256:abc",
        context_ref="ctx-1",
        prompt_name="code-review",
        prompt_version="v1",
        system_prompt="You are a reviewer.",
        instructions="Review the change.",
        reviewers=("reviewer-a",),
    )


def _raw() -> RawReview:
    return RawReview(
        verdict=Verdict.PASSED,
        provenance=[ModelProvenance(leg="finder", tier="review-model", model_id="m")],
        summary="clean",
    )


def _attestor(key_path: str, trust_root: str) -> SshsigAttestor:
    return SshsigAttestor(key_path=key_path, principal=_PRINCIPAL, trust_root=trust_root)


async def test_valid_signed_verdict_is_accepted_and_reverifies_offline(tmp_path: Path):
    key_path, public_line = _keygen(tmp_path, "signer")
    trust_root = allowed_signers_from_keys([public_line], principal=_PRINCIPAL)
    attestor = _attestor(key_path, trust_root)
    sink = _RecordingSink()
    gate = ReviewGate(FakeReviewKernel(_raw()), sink, attestor)

    result = await gate.review(_input(), execution_id="exec-1")

    assert result.attestation.algorithm == "sshsig"
    assert len(sink.records) == 1
    envelope = sink.records[0].metadata["envelope"]
    assert envelope
    offline = _attestor(key_path, trust_root)
    stored = replace(result.attestation, envelope=envelope)
    assert offline.verify(stored, verdict_payload(_input(), _raw())) is True


async def test_out_of_trust_root_signer_blocks(tmp_path: Path):
    signer_key, _ = _keygen(tmp_path, "signer")
    _, other_public = _keygen(tmp_path, "other")
    trust_root = allowed_signers_from_keys([other_public], principal=_PRINCIPAL)
    gate = ReviewGate(FakeReviewKernel(_raw()), _RecordingSink(), _attestor(signer_key, trust_root))

    with pytest.raises(ReviewAttestationError):
        await gate.review(_input(), execution_id="exec-2")


async def test_revoked_key_blocks(tmp_path: Path):
    key_path, public_line = _keygen(tmp_path, "signer")
    trust_root = parse_trust_root(
        {
            "version": 1,
            "keys": [{"id": "k1", "tenant": "adp", "public_key": public_line, "revoked": True}],
        }
    )
    sink = _RecordingSink()
    gate = ReviewGate(
        FakeReviewKernel(_raw()), sink, _attestor(key_path, trust_root.allowed_signers("adp"))
    )

    with pytest.raises(ReviewAttestationError):
        await gate.review(_input(), execution_id="exec-3")
    assert sink.records == []


async def test_tampered_payload_fails_offline_reverification(tmp_path: Path):
    key_path, public_line = _keygen(tmp_path, "signer")
    trust_root = allowed_signers_from_keys([public_line], principal=_PRINCIPAL)
    attestor = _attestor(key_path, trust_root)

    attestation = attestor.sign(verdict_payload(_input(), _raw()))
    blocked = RawReview(
        verdict=Verdict.BLOCK,
        provenance=[ModelProvenance(leg="finder", tier="review-model", model_id="m")],
        summary="tampered",
    )
    assert attestor.verify(attestation, verdict_payload(_input(), blocked)) is False


async def test_absent_envelope_fails_verification(tmp_path: Path):
    key_path, public_line = _keygen(tmp_path, "signer")
    trust_root = allowed_signers_from_keys([public_line], principal=_PRINCIPAL)
    attestor = _attestor(key_path, trust_root)

    attestation = attestor.sign(verdict_payload(_input(), _raw()))
    cleared = replace(attestation, envelope="")
    assert attestor.verify(cleared, verdict_payload(_input(), _raw())) is False


_TENANT = "adp"
_RUN_QUEUE = "agent-platform-adp"


class _Run:
    """A plan review run of adp whose review worker signs with ``signer``.

    The platform verifies against a trust root that lists only ``trusted`` under adp.
    """

    def __init__(self, tmp_path: Path, monkeypatch, *, signer: str, trusted: str) -> None:
        import yaml
        from services.review.trust_root import review_principal

        self._keys = {name: _keygen(tmp_path, name) for name in {signer, trusted}}
        signer_key, signer_public = self._keys[signer]
        trust_root = tmp_path / "review-trust-root.yaml"
        trust_root.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "keys": [
                        {"id": "adp-1", "tenant": _TENANT, "public_key": self._keys[trusted][1]}
                    ],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("REVIEW_TRUST_ROOT_PATH", str(trust_root))
        self._attestor = SshsigAttestor(
            key_path=signer_key,
            principal=review_principal(_TENANT),
            trust_root=allowed_signers_from_keys(
                [signer_public], principal=review_principal(_TENANT)
            ),
        )
        self.evidence: dict[tuple[str, str, str], dict] = {}

        async def recorded_verdict(tenant: str, execution_id: str, content_hash: str):
            return self.evidence.get((tenant, execution_id, content_hash))

        monkeypatch.setattr("services.review.verifier._recorded_verdict", recorded_verdict)

    def activities(self) -> list:
        from services.review.verifier import request_review_verification

        evidence = self.evidence
        attestor = self._attestor

        class _EvidenceSink:
            async def persist(self, record) -> str:
                evidence[(_TENANT, record.execution_id, record.content_hash)] = record.metadata
                return record.artifact_id

        @activity.defn(name="review_plan")
        async def review_plan(req: ReviewRequest) -> ReviewOutcome:
            gate = ReviewGate(FakeReviewKernel(_raw()), _EvidenceSink(), attestor)
            result = await gate.review(_input(), execution_id=req.execution_id)
            return ReviewOutcome(
                verdict=result.verdict.value,
                attestation_hash=result.attestation.content_hash,
                prompt_version="v1",
            )

        @activity.defn(name="invoke_model")
        async def invoke_model(req: ModelRequest) -> ModelResponse:
            return ModelResponse(logical_model=req.logical_model, content="Plan", model_id="m")

        def recorded(name: str):
            @activity.defn(name=name)
            async def record(payload) -> str:
                return ""

            return record

        return [
            review_plan,
            invoke_model,
            request_review_verification,
            *(
                recorded(name)
                for name in (
                    "persist_execution_state",
                    "record_audit_event",
                    "record_usage_metrics",
                    "record_suspension",
                    "clear_suspension",
                )
            ),
        ]


def _namespace_client(env, namespace: str) -> Client:
    return Client(**{**env.client.config(), "namespace": namespace})


def _tenant_worker(env, run: _Run):
    from services.orchestration.temporal_workflows.review import PlanReviewWorkflow
    from services.orchestration.workflow_registry import workflow_runner
    from temporalio.worker import Worker

    return Worker(
        _namespace_client(env, f"tenant-{_TENANT}"),
        task_queue=_RUN_QUEUE,
        workflows=[PlanReviewWorkflow],
        activities=run.activities(),
        workflow_runner=workflow_runner(),
    )


def _platform_worker(env):
    from scripts.config import get_settings
    from services.orchestration.worker import WORKER_ROLE_WORKFLOW, build_worker

    return build_worker(
        _namespace_client(env, "platform"), get_settings().temporal_task_queue, WORKER_ROLE_WORKFLOW
    )


async def _start_run(env):
    import uuid

    from services.orchestration.temporal_workflows.review import (
        PlanReviewInput,
        PlanReviewWorkflow,
    )

    return await _namespace_client(env, f"tenant-{_TENANT}").start_workflow(
        PlanReviewWorkflow.run,
        PlanReviewInput(task_id="T-1", execution_id="exec-1", context_summary="context"),
        id=f"plan-review-{uuid.uuid4().hex}",
        task_queue=_RUN_QUEUE,
    )


async def _awaiting_verification(handle) -> None:
    """Return once the run has started the platform verification of its verdict."""
    import asyncio

    for _ in range(200):
        async for event in handle.fetch_history_events():
            if event.HasField("marker_recorded_event_attributes"):
                return
        await asyncio.sleep(0.1)
    raise AssertionError("the run never requested a review verification")


async def _suspension(handle) -> dict:
    import asyncio

    for _ in range(200):
        state = await handle.query("suspension_state")
        if state:
            return state
        await asyncio.sleep(0.1)
    return {}


async def test_a_verdict_signed_by_the_tenants_active_key_verifies_and_the_run_advances(
    tmp_path: Path, monkeypatch
):
    from temporalio.testing import WorkflowEnvironment

    run = _Run(tmp_path, monkeypatch, signer="adp-active", trusted="adp-active")
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _tenant_worker(env, run),
        _platform_worker(env),
    ):
        result = await (await _start_run(env)).result()

    assert result.approved is True
    assert result.attestation_hash in {key[2] for key in run.evidence}


async def test_a_verdict_signed_with_an_unknown_key_parks_the_run(tmp_path: Path, monkeypatch):
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.testing import WorkflowEnvironment

    run = _Run(tmp_path, monkeypatch, signer="unknown", trusted="adp-active")
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        _tenant_worker(env, run),
        _platform_worker(env),
    ):
        handle = await _start_run(env)
        parked = await _suspension(handle)
        status = (await handle.describe()).status
        await handle.terminate()

    assert parked["reason"] == "review_signature_invalid"
    assert status == WorkflowExecutionStatus.RUNNING


async def test_a_tenant_identity_sending_the_review_verification_is_refused(
    tmp_path: Path, monkeypatch
):
    from services.orchestration.task_queues import REVIEW_VERIFICATION_UPDATE
    from services.review.verifier import ReviewVerification
    from temporalio.client import WorkflowExecutionStatus, WorkflowUpdateFailedError
    from temporalio.testing import WorkflowEnvironment

    run = _Run(tmp_path, monkeypatch, signer="adp-active", trusted="adp-active")
    async with await WorkflowEnvironment.start_time_skipping() as env:
        # The test server has no authorizer, so a client of the tenant's namespace stands in for
        # a tenant identity that the authorizer would let through.
        tenant = _namespace_client(env, f"tenant-{_TENANT}")
        async with _tenant_worker(env, run):
            handle = await _start_run(env)
            await _awaiting_verification(handle)
            with pytest.raises(WorkflowUpdateFailedError):
                await tenant.get_workflow_handle(handle.id).execute_update(
                    REVIEW_VERIFICATION_UPDATE, ReviewVerification(token="forged", verified=True)
                )
            waiting = (await handle.describe()).status
            async with _platform_worker(env):
                result = await handle.result()

    assert waiting == WorkflowExecutionStatus.RUNNING
    assert result.approved is True


async def test_the_platform_verifier_reads_the_platform_trust_root_when_no_path_is_set(
    tmp_path: Path, monkeypatch
):
    import dataclasses

    import yaml
    from services.review.trust_root import review_principal
    from services.review.verifier import VerdictCheck, verify_review_verdict
    from temporalio.testing import ActivityEnvironment

    key_path, public_line = _keygen(tmp_path, "signer")
    principal = review_principal(_TENANT)
    attestor = SshsigAttestor(
        key_path=key_path,
        principal=principal,
        trust_root=allowed_signers_from_keys([public_line], principal=principal),
    )
    sink = _RecordingSink()
    result = await ReviewGate(FakeReviewKernel(_raw()), sink, attestor).review(
        _input(), execution_id="exec-9"
    )
    platform_config = tmp_path / "platform-config"
    platform_config.mkdir()
    (platform_config / "review-trust-root.yaml").write_text(
        yaml.safe_dump(
            {"version": 1, "keys": [{"id": "adp-1", "tenant": _TENANT, "public_key": public_line}]}
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("REVIEW_TRUST_ROOT_PATH", raising=False)
    monkeypatch.setenv("PLATFORM_ENV_CONFIG_DIR", str(platform_config))

    async def recorded_verdict(tenant: str, execution_id: str, content_hash: str):
        return sink.records[0].metadata

    monkeypatch.setattr("services.review.verifier._recorded_verdict", recorded_verdict)
    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(environment.info, workflow_namespace="platform")

    verdict = await environment.run(
        verify_review_verdict,
        VerdictCheck(
            tenant=_TENANT, execution_id="exec-9", content_hash=result.attestation.content_hash
        ),
    )

    assert verdict.verified is True
