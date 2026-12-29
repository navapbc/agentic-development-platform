"""Hermetic tests for the code-review and security-review gate activities."""

from __future__ import annotations

import pytest
from observability import bind_execution
from services.integration.tenant_config import DirectorySource
from services.orchestration.temporal_activities import review
from services.orchestration.temporal_activities.review import (
    ReviewRequest,
    review_code,
    review_plan,
    review_security,
    verify_acceptance,
)
from services.repository_intelligence import tenants as tenants_module
from services.repository_intelligence.tenants import TenantRegistries
from services.review.attestation import content_hash
from services.review.gate import ReviewGate
from services.review.types import (
    STAGE_TIERS,
    Attestation,
    Finding,
    ModelProvenance,
    RawReview,
    ReviewInput,
    ReviewStage,
    Verdict,
)
from tests.support import hermetic_settings


class _DigestAttestor:
    """Attests a verdict by its digest alone, for activity tests that do not exercise signing."""

    def sign(self, payload: dict) -> Attestation:
        digest = content_hash(payload)
        return Attestation(
            algorithm="digest",
            payload_version=1,
            content_hash=digest,
            signature=digest,
            key_id="test",
            issued_at="2026-12-15T00:00:00+00:00",
        )

    def verify(self, attestation: Attestation, payload: dict) -> bool:
        return attestation.content_hash == content_hash(payload)


class _CapturingKernel:
    def __init__(self, raw: RawReview) -> None:
        self._raw = raw
        self.seen: list = []

    def run(self, review: ReviewInput) -> RawReview:
        self.seen.append(review)
        return self._raw


class _Sink:
    def __init__(self) -> None:
        self.records: list = []

    async def persist(self, record) -> str:
        self.records.append(record)
        return record.artifact_id


def _provenance(tier: str) -> list[ModelProvenance]:
    return [ModelProvenance(leg="finder", tier=tier, model_id=f"openai:{tier}")]


def _clean(tier: str) -> RawReview:
    return RawReview(verdict=Verdict.PASSED, provenance=_provenance(tier), summary="clean")


def _blocking(tier: str) -> RawReview:
    return RawReview(
        verdict=Verdict.BLOCK,
        findings=[
            Finding(finding_id="1", severity="high", blocking=True, title="SQLi", detail="x")
        ],
        provenance=_provenance(tier),
        summary="1 blocking",
    )


async def _invoke(monkeypatch, activity_fn, raw: RawReview):
    kernel = _CapturingKernel(raw)
    sink = _Sink()
    monkeypatch.setattr(
        review,
        "build_review_gate",
        lambda stage=None, tenant="", model_key="", session_id="": ReviewGate(
            kernel, sink, _DigestAttestor()
        ),
    )
    req = ReviewRequest(
        task_id="T-1", execution_id="exec-1", subject="a diff", context_summary="ctx"
    )
    outcome = await activity_fn(req)
    return outcome, kernel, sink


async def test_review_code_clean(monkeypatch):
    outcome, kernel, sink = await _invoke(monkeypatch, review_code, _clean("review-model"))

    assert outcome.verdict == "pass"
    assert outcome.blocking_findings == 0
    assert outcome.findings == []
    assert outcome.prompt_version == "code-review/v1"
    assert kernel.seen[0].stage is ReviewStage.CODE_REVIEW
    assert STAGE_TIERS[kernel.seen[0].stage] == "review-model"
    assert len(sink.records) == 1
    assert sink.records[0].content_hash == outcome.attestation_hash


async def test_review_code_blocking(monkeypatch):
    outcome, _, sink = await _invoke(monkeypatch, review_code, _blocking("review-model"))

    assert outcome.verdict == "block"
    assert outcome.blocking_findings == 1
    assert outcome.findings == ["SQLi"]
    assert len(sink.records) == 1


async def test_review_security_clean(monkeypatch):
    outcome, kernel, _ = await _invoke(
        monkeypatch, review_security, _clean("security-review-model")
    )

    assert outcome.verdict == "pass"
    assert outcome.prompt_version == "security-review/v1"
    assert kernel.seen[0].stage is ReviewStage.SECURITY_REVIEW
    assert STAGE_TIERS[kernel.seen[0].stage] == "security-review-model"


async def test_review_security_blocking(monkeypatch):
    outcome, _, sink = await _invoke(
        monkeypatch, review_security, _blocking("security-review-model")
    )

    assert outcome.verdict == "block"
    assert outcome.findings == ["SQLi"]
    assert len(sink.records) == 1


async def test_verify_acceptance_clean(monkeypatch):
    outcome, kernel, _ = await _invoke(monkeypatch, verify_acceptance, _clean("evaluation-model"))

    assert outcome.verdict == "pass"
    assert outcome.prompt_version == "acceptance-verification/v2"
    assert kernel.seen[0].stage is ReviewStage.ACCEPTANCE_VERIFICATION
    assert STAGE_TIERS[kernel.seen[0].stage] == "evaluation-model"


async def test_verify_acceptance_blocking(monkeypatch):
    outcome, _, sink = await _invoke(monkeypatch, verify_acceptance, _blocking("evaluation-model"))

    assert outcome.verdict == "block"
    assert outcome.findings == ["SQLi"]
    assert len(sink.records) == 1


def test_resolve_repo_root_prefers_explicit_existing_root(tmp_path):
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo_root=str(tmp_path))
    assert review._resolve_repo_root(req) == str(tmp_path)


@pytest.fixture
def two_tenants(tmp_path, monkeypatch):
    """Serve adp and beta with checkouts under a tenants mount in tmp_path."""
    mount = tmp_path / "tenants"
    monkeypatch.setattr(tenants_module, "TENANTS_MOUNT", mount)
    for tenant, repo in (("adp", "svc"), ("beta", "web")):
        bundle = tmp_path / "bundles" / tenant
        bundle.mkdir(parents=True)
        (bundle / "repositories.yaml").write_text(
            f"config_version: 1\nrepositories:\n  {repo}:\n    index: true\n", encoding="utf-8"
        )
    (mount / "adp" / "repositories" / "svc").mkdir(parents=True)
    settings = hermetic_settings(tenants="adp,beta")
    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)
    registries = TenantRegistries(
        settings,
        source_factory=lambda name: DirectorySource(tmp_path / "bundles" / name, name),
    )
    monkeypatch.setattr(review, "_tenant_registries", registries)
    return mount


def test_resolve_repo_root_maps_repo_through_the_runs_tenant(two_tenants):
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo="svc")

    with bind_execution(tenant="adp"):
        resolved = review._resolve_repo_root(req)

    assert resolved == str((two_tenants / "adp" / "repositories" / "svc").resolve())


def test_resolve_repo_root_refuses_another_tenants_repository(two_tenants):
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo="web")

    with bind_execution(tenant="adp"):
        assert review._resolve_repo_root(req) is None


def test_resolve_repo_root_refuses_a_checkout_outside_the_tenant(two_tenants, tmp_path):
    outside = tmp_path / "elsewhere" / "web"
    outside.mkdir(parents=True)
    link = two_tenants / "beta" / "repositories" / "web"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo="web")

    with bind_execution(tenant="beta"):
        assert review._resolve_repo_root(req) is None


def test_resolve_repo_root_is_none_when_the_tenant_is_unknown(two_tenants):
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo="svc")

    assert review._resolve_repo_root(req) is None


def test_resolve_repo_root_refuses_a_tenant_that_is_not_served(two_tenants):
    req = ReviewRequest(task_id="T", execution_id="E", subject="s", repo="svc")

    with bind_execution(tenant="gamma"):
        assert review._resolve_repo_root(req) is None


def test_resolve_repo_root_none_without_repo():
    req = ReviewRequest(task_id="T", execution_id="E", subject="s")
    assert review._resolve_repo_root(req) is None


async def test_review_gate_is_built_for_the_runs_bound_tenant(monkeypatch):
    tenants: list[str] = []

    def build(stage=None, tenant="", model_key="", session_id=""):
        tenants.append(tenant)
        return ReviewGate(_CapturingKernel(_clean("review-model")), _Sink(), _DigestAttestor())

    monkeypatch.setattr(review, "build_review_gate", build)
    req = ReviewRequest(task_id="T-1", execution_id="exec-1", subject="a diff")
    with bind_execution(tenant="beta"):
        await review_code(req)

    assert tenants == ["beta"]


async def test_a_gateway_review_presents_the_runs_key_from_the_tenant_broker(monkeypatch):
    from tests.support import RUN_MODEL_KEY, broker_model_keys, hermetic_settings

    requests: list[tuple[str, dict]] = []
    broker_model_keys(monkeypatch, requests)
    monkeypatch.setattr(
        "scripts.config.get_settings", lambda: hermetic_settings(rebar_review_native=False)
    )
    keys: list[str] = []

    def build(stage=None, tenant="", model_key="", session_id=""):
        keys.append(model_key)
        return ReviewGate(_CapturingKernel(_clean("review-model")), _Sink(), _DigestAttestor())

    monkeypatch.setattr(review, "build_review_gate", build)
    await review_code(ReviewRequest(task_id="T-1", execution_id="exec-1", subject="a diff"))

    assert keys == [RUN_MODEL_KEY]
    assert requests == [("/v1/run-keys", {"execution_id": "exec-1"})]


async def test_code_review_is_repo_grounded(monkeypatch):
    monkeypatch.setattr(review, "_resolve_repo_root", lambda req: "/repos/demo")
    _, kernel, _ = await _invoke(monkeypatch, review_code, _clean("review-model"))
    assert kernel.seen[0].repo_root == "/repos/demo"


async def test_security_review_is_repo_grounded(monkeypatch):
    monkeypatch.setattr(review, "_resolve_repo_root", lambda req: "/repos/demo")
    _, kernel, _ = await _invoke(monkeypatch, review_security, _clean("security-review-model"))
    assert kernel.seen[0].repo_root == "/repos/demo"


async def test_acceptance_is_repo_grounded(monkeypatch):
    monkeypatch.setattr(review, "_resolve_repo_root", lambda req: "/repos/demo")
    _, kernel, _ = await _invoke(monkeypatch, verify_acceptance, _clean("evaluation-model"))
    assert kernel.seen[0].repo_root == "/repos/demo"


async def test_plan_review_stays_single_turn(monkeypatch):
    monkeypatch.setattr(
        review, "_resolve_repo_root", lambda req: (_ for _ in ()).throw(AssertionError("called"))
    )
    _, kernel, _ = await _invoke(monkeypatch, review_plan, _clean("review-model"))
    assert kernel.seen[0].repo_root is None


_CRITERIA = "## Acceptance Criteria\n* The size prop is removed\n* The snapshot is updated"


def test_acceptance_instructions_carry_the_criteria_the_stage_is_told_to_evaluate():
    """The acceptance finder is told the criteria are in its subject, so they must be there."""
    spec = review._ACCEPTANCE
    req = ReviewRequest(
        task_id="6948",
        execution_id="intake-1",
        subject="Change on branch agent/6948 at abc123.",
        acceptance_criteria=_CRITERIA,
    )

    text = review._instructions(ReviewStage.ACCEPTANCE_VERIFICATION, spec, req)

    assert "The size prop is removed" in text
    assert "The snapshot is updated" in text


def test_non_acceptance_instructions_are_unchanged_by_the_criteria():
    spec = review._CODE
    req = ReviewRequest(
        task_id="6948",
        execution_id="intake-1",
        subject="Change on branch agent/6948 at abc123.",
        acceptance_criteria=_CRITERIA,
    )

    text = review._instructions(ReviewStage.CODE_REVIEW, spec, req)

    assert "The size prop is removed" not in text


def test_acceptance_instructions_omit_the_section_when_no_criteria_are_known():
    spec = review._ACCEPTANCE
    req = ReviewRequest(task_id="6948", execution_id="intake-1", subject="Change on branch.")

    text = review._instructions(ReviewStage.ACCEPTANCE_VERIFICATION, spec, req)

    assert "Acceptance criteria" not in text


async def test_an_audit_row_stores_the_location_its_object_resolves_through(monkeypatch):
    import json

    from services.orchestration.temporal_activities import persistence
    from services.review import evidence
    from sqlalchemy.dialects import postgresql

    class _Bucket:
        def __init__(self) -> None:
            self.objects: dict[tuple[str, str], bytes] = {}

        def put_object(self, **kwargs) -> dict:
            self.objects[(kwargs["Bucket"], kwargs["Key"])] = kwargs["Body"]
            return {}

    class _Engine:
        def __init__(self) -> None:
            self.statements: list = []

        def begin(self):
            statements = self.statements

            class _Connection:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc_info):
                    return False

                async def execute(self, statement):
                    statements.append(statement)

            return _Connection()

    bucket, engine = _Bucket(), _Engine()
    monkeypatch.setenv("TENANT", "adp")
    monkeypatch.setenv("EVIDENCE_OBJECT_STORE_ENABLED", "true")
    monkeypatch.setenv("EVIDENCE_OBJECT_STORE_BUCKET", "evidence")
    monkeypatch.setattr(evidence.ObjectStoreWriter, "_get_client", lambda self: bucket)
    monkeypatch.setattr(persistence, "_get_engine", lambda: engine)

    await persistence.record_audit_event(
        persistence.AuditEvent(
            event_id="exec-1:REVIEW_COMPLETED:0",
            task_id="T-1",
            execution_id="exec-1",
            event_type="REVIEW_COMPLETED",
        )
    )

    [row] = [
        statement.compile(dialect=postgresql.dialect()).params for statement in engine.statements
    ]
    stored_bucket, key = row["location"].removeprefix("s3://").split("/", 1)
    assert key == "tenants/adp/audit/exec-1:REVIEW_COMPLETED:0"
    assert json.loads(bucket.objects[(stored_bucket, key)])["event_id"] == row["event_id"]
