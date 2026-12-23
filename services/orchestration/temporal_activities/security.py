"""Temporal activity that scans a change and records normalized findings as evidence."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field

from adapters.interfaces.security_scanner import ScanReport, ScanTarget
from temporalio import activity


@dataclass
class ScanChangeRequest:
    task_id: str
    execution_id: str
    repo: str
    ref: str
    repo_root: str
    base_ref: str = ""


@dataclass
class ScanFindingRecord:
    finding_id: str
    scanner: str
    kind: str
    severity: str
    title: str
    detail: str = ""
    location: str = ""
    rule_id: str = ""


@dataclass
class ScanChangeResult:
    scanners: list[str]
    findings: list[ScanFindingRecord]
    blocking_count: int
    threshold: str
    content_hash: str
    evidence_id: str
    severity_counts: dict[str, int] = field(default_factory=dict)
    scanner_verdicts: dict[str, str] = field(default_factory=dict)
    budget_stop: str = ""
    blocking_finding_ids: list[str] = field(default_factory=list)


def _build_security_mediator():
    from services.integration.security.mediator import SecurityScanMediator
    from services.orchestration.gates.config import load_gates_config
    from services.orchestration.gates.registry import scanner_backends_for_config

    config = load_gates_config()
    return SecurityScanMediator.from_settings(scanner_backends_for_config(config))


def _content_hash(report: ScanReport) -> str:
    ordered = sorted((asdict(f) for f in report.findings), key=lambda f: f["finding_id"])
    payload = json.dumps(
        {"repo": report.repo, "ref": report.ref, "findings": ordered}, sort_keys=True
    )
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _scanner_content_hash(report: ScanReport, scanner: str, findings: list) -> str:
    ordered = sorted((asdict(f) for f in findings), key=lambda f: f["finding_id"])
    image = dict(report.images).get(scanner)
    payload = json.dumps(
        {
            "repo": report.repo,
            "ref": report.ref,
            "scanner": scanner,
            "findings": ordered,
            **({"image": image} if image else {}),
        },
        sort_keys=True,
    )
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


async def _verdict_findings(req: ScanChangeRequest, report: ScanReport) -> list:
    """The findings allowed to fail the gate. Every finding stays in the evidence record."""
    from adapters.interfaces.security_scanner import DEPENDENCY
    from scripts.config import get_settings

    from services.integration.credentials import ConfigError
    from services.orchestration.gates.scan_scope import (
        CHANGED_SCOPE,
        SCAN_SCOPES,
        blocking_findings,
        changed_paths,
        dependency_baseline,
        relative_location_path,
    )

    scope = get_settings().scan_scope
    if scope not in SCAN_SCOPES:
        raise ConfigError(f"scan_scope must be one of {sorted(SCAN_SCOPES)}, got {scope!r}")
    if scope != CHANGED_SCOPE:
        return list(report.findings)
    changed = await changed_paths(req.repo_root, req.base_ref)
    dependency_files = {
        relative_location_path(f.location, req.repo_root)
        for f in report.findings
        if f.kind == DEPENDENCY and f.location
    }
    if changed is None:
        return list(report.findings)
    baseline = await dependency_baseline(
        req.repo_root, req.base_ref, dependency_files & (changed or set())
    )
    return blocking_findings(report.findings, changed, req.repo_root, baseline=baseline)


def _budget_stop_result(mediator, reason: str) -> ScanChangeResult:
    """Every scanner gate blocks, because the scan stopped when LiteLLM refused it for budget."""
    from adapters.interfaces.security_scanner import CRITICAL

    scanners = [backend.name for backend in mediator.backends]
    findings = [
        ScanFindingRecord(
            finding_id=f"{name}-budget-stop",
            scanner=name,
            kind="error",
            severity=CRITICAL,
            title=f"gate {name!r} stopped by a model budget",
            detail=reason,
            rule_id="gate-backend-error",
        )
        for name in scanners
    ]
    return ScanChangeResult(
        scanners=scanners,
        findings=findings,
        blocking_count=len(findings),
        threshold=mediator.threshold,
        content_hash="",
        evidence_id="",
        severity_counts={CRITICAL: len(findings)} if findings else {},
        scanner_verdicts={name: "block" for name in scanners},
        budget_stop=reason,
    )


@activity.defn
async def scan_change(req: ScanChangeRequest) -> ScanChangeResult:
    return await scan_with(_build_security_mediator(), req)


async def scan_with(mediator, req: ScanChangeRequest) -> ScanChangeResult:
    """Scan the change with the mediator's backends, attribute the findings, and record evidence."""
    from adapters.interfaces.security_scanner import is_blocking

    from services.integration.litellm_admin import ModelBudgetExceededError
    from services.review.classification import CLASSIFICATION_SECURITY
    from services.review.evidence import EvidenceRecord, build_evidence_sink

    try:
        report = await mediator.scan(
            ScanTarget(
                repo=req.repo,
                ref=req.ref,
                repo_root=req.repo_root,
                base_ref=req.base_ref,
                execution_id=req.execution_id,
            )
        )
    except ModelBudgetExceededError as exc:
        return _budget_stop_result(mediator, exc.reason)
    content_hash = _content_hash(report)
    severity_counts = dict(Counter(f.severity for f in report.findings))

    scanner_verdicts = {name: "pass" for name in report.scanners}
    verdict_findings = await _verdict_findings(req, report)
    for finding in verdict_findings:
        if finding.scanner in scanner_verdicts and is_blocking(
            finding.severity, threshold=report.threshold
        ):
            scanner_verdicts[finding.scanner] = "block"
    blocking_ids = [
        f.finding_id
        for f in verdict_findings
        if is_blocking(f.severity, threshold=report.threshold)
    ]

    sink = build_evidence_sink()
    images = dict(report.images)
    evidence_ids: dict[str, str] = {}
    for scanner in report.scanners:
        scoped = [f for f in report.findings if f.scanner == scanner]
        scanner_hash = _scanner_content_hash(report, scanner, scoped)
        evidence_ids[scanner] = await sink.persist(
            EvidenceRecord(
                artifact_id=uuid.uuid4().hex,
                execution_id=req.execution_id,
                content_hash=scanner_hash,
                source_component=f"gate:{scanner}",
                classification=CLASSIFICATION_SECURITY,
                location=None,
                metadata={
                    "gate": scanner,
                    "kind": "scanner",
                    "repo": report.repo,
                    "ref": report.ref,
                    "threshold": report.threshold,
                    "verdict": scanner_verdicts[scanner],
                    "finding_count": len(scoped),
                    "findings": [asdict(f) for f in scoped],
                    **({"image": images[scanner]} if scanner in images else {}),
                },
            )
        )

    return ScanChangeResult(
        scanners=list(report.scanners),
        findings=[ScanFindingRecord(**asdict(f)) for f in report.findings],
        blocking_count=len(blocking_ids),
        threshold=report.threshold,
        content_hash=content_hash,
        evidence_id=next(iter(evidence_ids.values()), ""),
        severity_counts=severity_counts,
        scanner_verdicts=scanner_verdicts,
        blocking_finding_ids=blocking_ids,
    )
