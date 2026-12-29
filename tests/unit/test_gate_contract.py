"""Unit tests for the gate contract, registry, and built-in gate mappings."""

from __future__ import annotations

from typing import Any

import pytest
from adapters.interfaces.security_scanner import ScanFinding
from services.orchestration.gates.builtin import review_gate, scanner_gate
from services.orchestration.gates.contract import (
    BLOCK,
    PASSED,
    REVIEW,
    SCANNER,
    GateContext,
    GateResult,
    gate_from_callable,
)
from services.orchestration.gates.registry import (
    DuplicateGateError,
    GateNotFoundError,
    GateRegistry,
    builtin_registry,
)
from services.orchestration.temporal_activities.review import ReviewOutcome


def _context(**overrides) -> GateContext:
    base: dict[str, Any] = {
        "task_id": "T-1",
        "execution_id": "exec-1",
        "repo": "agentic-demo-service",
        "ref": "a" * 40,
        "repo_root": "/tmp/ws",
        "subject": "a diff",
    }
    base.update(overrides)
    return GateContext(**base)


async def test_registry_resolves_registered_gate():
    registry = GateRegistry()

    async def evaluate(context: GateContext) -> GateResult:
        return GateResult(name="fake", kind=REVIEW, verdict=PASSED)

    registry.register("fake", lambda: gate_from_callable("fake", REVIEW, evaluate))

    assert registry.has("fake")
    assert registry.names() == frozenset({"fake"})
    gate = registry.resolve("fake")
    result = await gate.evaluate(_context())
    assert result.verdict == PASSED


def test_registry_rejects_duplicate_and_unknown():
    registry = GateRegistry()
    registry.register("fake", lambda: gate_from_callable("fake", REVIEW, _never))
    with pytest.raises(DuplicateGateError):
        registry.register("fake", lambda: gate_from_callable("fake", REVIEW, _never))
    with pytest.raises(GateNotFoundError):
        registry.resolve("missing")


async def _never(context: GateContext) -> GateResult:
    raise AssertionError("should not run")


async def test_review_gate_maps_a_blocking_outcome():
    async def fake_review(req) -> ReviewOutcome:
        return ReviewOutcome(
            verdict=BLOCK,
            attestation_hash="sha256:code",
            prompt_version="code-review/v1",
            summary="reviewed",
            findings=["dangerous call"],
        )

    gate = review_gate("code-review", fake_review)
    result = await gate.evaluate(_context())

    assert result.kind == REVIEW
    assert result.verdict == BLOCK
    assert result.summary == "reviewed"
    assert result.attestation_hash == "sha256:code"
    assert [finding.title for finding in result.findings] == ["dangerous call"]


async def test_scanner_gate_blocks_on_a_high_finding():
    class _Scanner:
        async def scan(self, target):
            return [
                ScanFinding(
                    finding_id="f1",
                    scanner="semgrep",
                    kind="static",
                    severity="high",
                    title="SQL injection",
                    location="app/db.py:20",
                    rule_id="python.sql-injection",
                ),
                ScanFinding(
                    finding_id="f2",
                    scanner="semgrep",
                    kind="static",
                    severity="low",
                    title="style nit",
                ),
            ]

    gate = scanner_gate("semgrep", lambda: _Scanner())
    result = await gate.evaluate(_context())

    assert result.kind == SCANNER
    assert result.verdict == BLOCK
    assert [finding.rule_id for finding in result.findings] == ["python.sql-injection", ""]


async def test_scanner_gate_passes_below_threshold():
    class _Scanner:
        async def scan(self, target):
            return [
                ScanFinding(
                    finding_id="f1",
                    scanner="trivy",
                    kind="dependency",
                    severity="low",
                    title="minor",
                )
            ]

    gate = scanner_gate("trivy", lambda: _Scanner())
    result = await gate.evaluate(_context())

    assert result.verdict == PASSED


def test_builtin_registry_exposes_the_built_in_gates():
    registry = builtin_registry()

    assert registry.names() == frozenset(
        {
            "plan-review",
            "code-review",
            "security-review",
            "acceptance",
            "semgrep",
            "trivy",
        }
    )
    assert registry.resolve("code-review").kind == REVIEW
    assert registry.resolve("semgrep").kind == SCANNER


async def test_review_gate_propagates_acceptance_criteria_to_the_request():
    seen: dict[str, str] = {}

    async def fake_review(req) -> ReviewOutcome:
        seen["criteria"] = req.acceptance_criteria
        return ReviewOutcome(
            verdict=PASSED, attestation_hash="sha256:acc", prompt_version="acceptance/v1"
        )

    gate = review_gate("acceptance", fake_review)
    await gate.evaluate(_context(acceptance_criteria="The size prop is removed"))

    assert seen["criteria"] == "The size prop is removed"


async def test_scanner_gate_records_the_image_its_scanner_ran_in_its_evidence(monkeypatch):
    from services.orchestration.temporal_activities import gates as gate_activities

    image = "registry.example/semgrep:1.177.0@sha256:" + "a" * 64

    class _Scanner:
        image_reference = image

        async def scan(self, target):
            return []

    result = await scanner_gate("semgrep", lambda: _Scanner()).evaluate(_context())
    persisted = []

    class _Sink:
        async def persist(self, record):
            persisted.append(record)
            return record.artifact_id

    monkeypatch.setattr("services.review.evidence.build_evidence_sink", lambda: _Sink())
    await gate_activities._persist_gate_evidence(_context(), result)

    assert result.metadata["image"] == image
    assert persisted[0].metadata["image"] == image


async def test_a_gate_whose_backend_runs_no_image_matches_no_digest_entry():
    from adapters.interfaces.security_scanner import NO_SCANNER_IMAGE
    from services.orchestration.release_floor import parse_release_floor, recorded_image

    class _Engine:
        async def scan(self, target):
            return []

    result = await scanner_gate("ai-review", lambda: _Engine()).evaluate(_context())
    floor = parse_release_floor(
        {
            "config_version": 1,
            "floors": [
                {
                    "minimum_build": "0.3.0.20261130160000",
                    "reason": "semgrep missed findings",
                    "advisory": "Redo",
                    "invalidates": [{"stage": "gates", "digests": ["sha256:" + "a" * 64]}],
                }
            ],
        },
        "release-floor.yaml",
    )

    assert result.metadata["image"] == NO_SCANNER_IMAGE
    assert (
        floor.invalidated_stages("0.3.0.20261201000000", [recorded_image(result.metadata)]) == set()
    )


def test_a_scanner_rerun_on_another_image_keeps_its_own_evidence_row() -> None:
    from services.orchestration.gates.contract import GateResult
    from services.orchestration.temporal_activities.gates import _gate_content_hash

    def result(image: str) -> GateResult:
        return GateResult(name="semgrep", kind=SCANNER, verdict=PASSED, metadata={"image": image})

    first = _gate_content_hash("exec-1", result("semgrep@sha256:" + "a" * 64))
    rerun = _gate_content_hash("exec-1", result("semgrep@sha256:" + "b" * 64))

    assert first != rerun
