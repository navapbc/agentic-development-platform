"""Unit tests for the AI-CLI security-compliance reviewer adapter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from adapters.interfaces.security_scanner import HIGH, LOW, ScanTarget
from services.orchestration.gates import gate_engine
from services.orchestration.gates.engine_source import (
    CommandResult,
    GateEngineConfig,
    ResolvedEngineSource,
)
from services.orchestration.gates.gate_engine import (
    AiReviewScanner,
    AiTestClassifier,
    GateEngineError,
    map_classifications,
    map_review_findings,
    triage_action,
)


@pytest.fixture(autouse=True)
def _no_git_change(monkeypatch):
    """Write an empty change for the fake checkouts, which are not git repositories."""

    async def write_change(repo_root, base_ref, directory):
        path = directory / "changes.diff"
        path.write_text("")
        return path

    monkeypatch.setattr(gate_engine, "write_change", write_change)


def test_map_review_findings_maps_severity_location_and_rule():
    review = {
        "review_action": "REQUEST_CHANGES",
        "comments": [
            {
                "path": "app/db.py",
                "line": 20,
                "severity": "HIGH",
                "title": "SQL injection",
                "perspective": "security",
            },
            {
                "path": "infra/main.tf",
                "line": 5,
                "severity": "LOW",
                "message": "loose egress",
                "category": "compliance",
            },
        ],
    }

    findings = map_review_findings(review, scanner="ai-security-review")

    assert [f.severity for f in findings] == [HIGH, LOW]
    assert findings[0].location == "app/db.py:20"
    assert findings[0].rule_id == "security"
    assert findings[0].title == "SQL injection"
    assert findings[1].rule_id == "compliance"
    assert all(f.scanner == "ai-security-review" for f in findings)


def test_map_review_findings_reads_description_as_detail():
    review = {
        "review_action": "COMMENT",
        "comments": [
            {
                "path": "app.py",
                "line": 3,
                "side": "RIGHT",
                "perspective": "security",
                "severity": "HIGH",
                "title": "SQL injection vulnerability",
                "description": "User-controlled name is interpolated into the SQL string.",
                "suggestion_kind": "applicable",
            }
        ],
    }
    findings = map_review_findings(review, scanner="ai-security-review")
    assert len(findings) == 1
    assert findings[0].detail == "User-controlled name is interpolated into the SQL string."
    assert findings[0].severity == HIGH
    assert findings[0].title == "SQL injection vulnerability"


def test_map_review_findings_on_approve_is_empty():
    assert map_review_findings({"review_action": "APPROVE", "comments": []}, scanner="x") == []


def _resolved(path: str) -> ResolvedEngineSource:
    return ResolvedEngineSource(path=path, mode="local", version="c" * 40)


def _install_sarif_entrypoint(root: Path) -> None:
    entry = root / "bin" / "scan"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env bash\n")
    entry.chmod(0o755)


async def test_sarif_engine_runs_without_a_model_and_parses_findings(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_sarif_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    captured: dict[str, Any] = {}

    async def fake_runner(args, cwd, env):
        captured["env"] = dict(env)
        json_out = Path(args[args.index("--json-out") + 1])
        json_out.write_text(
            json.dumps(
                {
                    "version": "2.1.0",
                    "runs": [
                        {
                            "tool": {"driver": {"name": "semgrep"}},
                            "results": [
                                {
                                    "ruleId": "py/sqli",
                                    "level": "error",
                                    "message": {"text": "SQL injection"},
                                    "properties": {"security-severity": "9.1"},
                                }
                            ],
                        }
                    ],
                }
            )
        )
        return CommandResult(returncode=1, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="semgrep-sarif",
        config=GateEngineConfig(
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            output_format="sarif",
            review_entrypoint="bin/scan",
        ),
        runner=fake_runner,
        source=_resolved(str(source_root)),
    )

    findings = await scanner.scan(
        ScanTarget(repo="agentic-demo-service", ref="origin/main", repo_root=str(repo_root))
    )

    assert [f.severity for f in findings] == ["critical"]
    assert findings[0].rule_id == "py/sqli"
    assert "ANTHROPIC_BASE_URL" not in captured["env"]
    assert "AI_REVIEW_MODEL" not in captured["env"]
    assert captured["env"]["AI_REVIEW_SCM"] == "github"


def _install_entrypoint(root: Path) -> None:
    entry = root / "bin" / "review"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env bash\n")
    entry.chmod(0o755)


async def test_scan_runs_the_entrypoint_and_maps_findings(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    captured: dict[str, Any] = {}

    async def fake_runner(args, cwd, env):
        captured["args"] = list(args)
        captured["cwd"] = cwd
        captured["env"] = dict(env)
        json_out = Path(args[args.index("--json-out") + 1])
        json_out.write_text(
            json.dumps(
                {
                    "review_action": "REQUEST_CHANGES",
                    "comments": [{"path": "a.py", "line": 1, "severity": "HIGH", "title": "leak"}],
                }
            )
        )
        return CommandResult(returncode=1, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://litellm:4000",
        run_model_access=_GatewayKey(),
        runner=fake_runner,
        source=_resolved(str(source_root)),
    )

    findings = await scanner.scan(
        ScanTarget(
            repo="agentic-demo-service",
            ref="headsha",
            repo_root=str(repo_root),
            base_ref="basesha",
        )
    )

    assert [f.severity for f in findings] == [HIGH]
    assert "--against" in captured["args"]
    assert captured["args"][captured["args"].index("--against") + 1] == "basesha"
    assert "--profile" not in captured["args"]
    assert captured["env"]["AI_REVIEW_PROFILE"] == "cms-ars"
    assert captured["cwd"] == str(repo_root)
    assert captured["env"]["ANTHROPIC_BASE_URL"] == "http://litellm:4000"
    assert captured["env"]["OPENAI_BASE_URL"] == "http://litellm:4000"
    assert captured["env"]["ANTHROPIC_API_KEY"] == "sk-gateway"
    assert captured["env"]["OPENAI_API_KEY"] == "sk-gateway"
    assert captured["env"]["AI_REVIEW_PROVIDER"] == "api"
    assert captured["env"]["AI_REVIEW_SCM"] == "github"
    assert not any(p.name.startswith(".ai-review-") for p in repo_root.iterdir())


async def test_scan_fails_closed_without_a_gateway_base_url(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    calls: list[object] = []

    async def spy_runner(args, cwd, env):
        calls.append(args)
        return CommandResult(returncode=0, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
        ),
        litellm_base_url="",
        runner=spy_runner,
        source=_resolved(str(source_root)),
    )

    with pytest.raises(GateEngineError):
        await scanner.scan(ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root)))
    assert calls == []


async def test_scan_fails_closed_when_the_engine_errors(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    async def failing_runner(args, cwd, env):
        return CommandResult(returncode=2, stdout="", stderr="bad config")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        litellm_base_url="http://litellm:4000",
        run_model_access=_GatewayKey(),
        runner=failing_runner,
        source=_resolved(str(source_root)),
    )

    with pytest.raises(GateEngineError):
        await scanner.scan(ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root)))


async def test_scan_fails_closed_when_entrypoint_missing(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    async def unused_runner(args, cwd, env):
        return CommandResult(returncode=0, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
        ),
        runner=unused_runner,
        source=_resolved(str(source_root)),
    )

    with pytest.raises(GateEngineError):
        await scanner.scan(ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root)))


async def test_scan_fails_closed_when_engine_disabled(tmp_path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review", classifier_entrypoint="bin/classify", enabled=False
        ),
    )

    with pytest.raises(GateEngineError):
        await scanner.scan(ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root)))


async def test_scan_drives_a_config_driven_entrypoint(tmp_path):
    source_root = tmp_path / "engine"
    entry = source_root / "bin" / "review"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env bash\n")
    entry.chmod(0o755)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    captured: dict[str, Any] = {}

    async def fake_runner(args, cwd, env):
        captured["args"] = list(args)
        json_out = Path(args[args.index("--json-out") + 1])
        json_out.write_text(json.dumps({"review_action": "APPROVE", "comments": []}))
        return CommandResult(returncode=0, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
            review_entrypoint="bin/review",
        ),
        litellm_base_url="http://litellm:4000",
        run_model_access=_GatewayKey(),
        runner=fake_runner,
        source=_resolved(str(source_root)),
    )

    await scanner.scan(ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root)))

    assert captured["args"][0] == str(entry)


def test_map_classifications_patches_for_application_and_test_bugs():
    payload = {
        "mode": "OBSERVED",
        "summary": "1 app bug, 1 test bug",
        "classifications": [
            {
                "test": "t1",
                "path": "a.py",
                "line": 1,
                "verdict": "APPLICATION_BUG",
                "in_scope": True,
            },
            {"test": "t2", "path": "b.py", "line": 2, "verdict": "TEST_BUG", "in_scope": True},
        ],
    }

    triage = map_classifications(payload)

    assert triage.should_patch is True
    assert triage.flaky_only is False
    assert [c.verdict for c in triage.classifications] == ["APPLICATION_BUG", "TEST_BUG"]


def test_map_classifications_test_bug_alone_still_patches():
    payload = {"classifications": [{"test": "t", "verdict": "TEST_BUG", "in_scope": True}]}

    assert map_classifications(payload).should_patch is True


def test_map_classifications_flaky_only_reruns_without_patch():
    payload = {
        "classifications": [
            {"test": "t1", "verdict": "FLAKY_FAILURE", "in_scope": False},
            {"test": "t2", "verdict": "FLAKY_FAILURE", "in_scope": False},
        ]
    }

    triage = map_classifications(payload)

    assert triage.should_patch is False
    assert triage.flaky_only is True
    assert triage.has_environment_issue is False


def test_map_classifications_environment_issue_is_flagged():
    payload = {
        "classifications": [
            {"test": "t1", "verdict": "ENVIRONMENT_ISSUE", "in_scope": False},
        ]
    }

    triage = map_classifications(payload)

    assert triage.should_patch is False
    assert triage.flaky_only is False
    assert triage.has_environment_issue is True


def test_map_classifications_patchable_dominates_mixed_failures():
    payload = {
        "classifications": [
            {"test": "t1", "verdict": "APPLICATION_BUG", "in_scope": True},
            {"test": "t2", "verdict": "FLAKY_FAILURE", "in_scope": False},
            {"test": "t3", "verdict": "ENVIRONMENT_ISSUE", "in_scope": False},
        ]
    }

    triage = map_classifications(payload)

    assert triage.should_patch is True
    assert triage.flaky_only is False


def test_map_classifications_ignores_out_of_scope_application_bug():
    payload = {
        "classifications": [
            {"test": "t1", "verdict": "APPLICATION_BUG", "in_scope": False},
        ]
    }

    assert map_classifications(payload).should_patch is False


def _install_classifier_entrypoint(root: Path) -> None:
    entry = root / "bin" / "classify"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/usr/bin/env bash\n")
    entry.chmod(0o755)


async def test_classify_runs_the_entrypoint_and_maps_verdicts(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_classifier_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    async def fake_runner(args, cwd, env):
        json_out = Path(args[args.index("--json-out") + 1])
        json_out.write_text(
            json.dumps(
                {
                    "mode": "OBSERVED",
                    "summary": "1 failed",
                    "classifications": [
                        {"test": "t1", "verdict": "APPLICATION_BUG", "in_scope": True}
                    ],
                }
            )
        )
        return CommandResult(returncode=0, stdout="", stderr="")

    classifier = AiTestClassifier(
        name="test-triage",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            triage_model="review-model",
        ),
        litellm_base_url="http://litellm:4000",
        run_model_access=_GatewayKey(),
        runner=fake_runner,
        source=_resolved(str(source_root)),
    )

    triage = await classifier.classify(
        ScanTarget(repo="r", ref="origin/main", repo_root=str(repo_root))
    )

    assert triage.mode == "OBSERVED"
    assert triage.should_patch is True
    assert not any(p.name.startswith(".ai-classify-") for p in repo_root.iterdir())


def _triage(**kw):
    from services.orchestration.gates.gate_engine import FailureTriage

    base: dict[str, Any] = dict(
        mode="OBSERVED",
        summary="",
        classifications=[],
        should_patch=False,
        flaky_only=False,
        has_environment_issue=False,
    )
    base.update(kw)
    return FailureTriage(**base)


def test_triage_action_patch_dominates():
    assert triage_action(_triage(should_patch=True, has_environment_issue=True)) == "patch"


def test_triage_action_environment_escalates():
    assert triage_action(_triage(has_environment_issue=True)) == "escalate"


def test_triage_action_flaky_only_reruns():
    assert triage_action(_triage(flaky_only=True)) == "rerun"


def test_triage_action_unclassified_escalates():
    assert triage_action(_triage()) == "escalate"


async def test_scan_uses_the_pod_runner_when_provided(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _FakePodRunner:
        def __init__(self):
            self.specs = []

        async def run_engine(self, spec):
            self.specs.append(spec)
            return {
                "review_action": "COMMENT",
                "comments": [
                    {
                        "path": "a.py",
                        "line": 2,
                        "severity": "HIGH",
                        "title": "sqli",
                        "description": "bad",
                    }
                ],
            }

    pod = _FakePodRunner()
    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://host.docker.internal:4000",
        source=_resolved(str(source_root)),
        pod_runner=pod,
    )

    findings = await scanner.scan(
        ScanTarget(
            repo="agentic-demo-service",
            ref="head",
            repo_root="/checkout",
            base_ref="base",
            execution_id="exec-1",
        )
    )

    assert [f.severity for f in findings] == [HIGH]
    assert findings[0].detail == "bad"
    assert len(pod.specs) == 1
    spec = pod.specs[0]
    assert spec.base_ref == "base"
    assert spec.checkout_dir == "/checkout"
    assert spec.source_path == str(source_root)
    assert spec.env["AI_REVIEW_PROFILE"] == "cms-ars"
    assert spec.env["ANTHROPIC_BASE_URL"] == "http://host.docker.internal:4000"
    assert spec.env["ANTHROPIC_CUSTOM_HEADERS"] == (
        "langfuse_session_id: exec-1\nlangfuse_generation_name: ai-security-review"
    )


async def test_scan_threads_tls_verify_into_the_pod_spec(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _CapturingPodRunner:
        def __init__(self):
            self.specs = []

        async def run_engine(self, spec):
            self.specs.append(spec)
            return {"review_action": "COMMENT", "comments": []}

    pod = _CapturingPodRunner()
    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://host.docker.internal:4000",
        source=_resolved(str(source_root)),
        pod_runner=pod,
        tls_verify=False,
    )

    await scanner.scan(
        ScanTarget(
            repo="agentic-demo-service",
            ref="head",
            repo_root="/checkout",
            base_ref="base",
            execution_id="exec-1",
        )
    )

    assert pod.specs[0].tls_verify is False


async def test_image_acts_as_runtime_override_with_local_source(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _CapturingPodRunner:
        def __init__(self):
            self.specs = []

        async def run_engine(self, spec):
            self.specs.append(spec)
            return {"review_action": "COMMENT", "comments": []}

    pod = _CapturingPodRunner()
    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            image="host.docker.internal:5001/gate-tool:519dd2f",
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://host.docker.internal:4000",
        source=_resolved(str(source_root)),
        pod_runner=pod,
    )

    await scanner.scan(
        ScanTarget(
            repo="agentic-demo-service",
            ref="head",
            repo_root="/checkout",
            base_ref="base",
            execution_id="exec-1",
        )
    )

    spec = pod.specs[0]
    # The pre-built image is pulled as the runtime, and the local source is still mounted.
    assert spec.image == "host.docker.internal:5001/gate-tool:519dd2f"
    assert spec.source_path == str(source_root)


async def test_scan_raises_scanner_unavailable_when_pod_engine_fails(tmp_path):
    from adapters.interfaces.security_scanner import ScannerUnavailableError
    from services.orchestration.gates.pod_runner import PodEngineError

    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _FailingPodRunner:
        async def run_engine(self, spec):
            raise PodEngineError("gate 'ai-security-review' engine pod exited 1: gateway down")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://host.docker.internal:4000",
        source=_resolved(str(source_root)),
        pod_runner=_FailingPodRunner(),
    )

    with pytest.raises(ScannerUnavailableError):
        await scanner.scan(
            ScanTarget(
                repo="agentic-demo-service",
                ref="head",
                repo_root="/checkout",
                base_ref="base",
                execution_id="exec-1",
            )
        )


async def test_engine_env_injects_trace_headers_only_with_execution():
    from services.orchestration.gates.gate_engine import _engine_env

    cfg = GateEngineConfig(
        review_entrypoint="bin/review",
        classifier_entrypoint="bin/classify",
        enabled=True,
        mode="local",
        review_model="review-model",
    )
    with_exec = _engine_env(
        config=cfg,
        profile="cms-ars",
        gateway_base_url="http://gw",
        gateway_api_key="k",
        execution_id="exec-9",
        generation_name="ai-security-review",
    )
    assert with_exec["ANTHROPIC_CUSTOM_HEADERS"] == (
        "langfuse_session_id: exec-9\nlangfuse_generation_name: ai-security-review"
    )
    without = _engine_env(
        config=cfg,
        profile="cms-ars",
        gateway_base_url="http://gw",
        gateway_api_key="k",
    )
    assert "ANTHROPIC_CUSTOM_HEADERS" not in without


class _GatewayKey:
    async def key_for(self, execution_id):
        return "sk-gateway"

    async def budget_stop(self, execution_id, failure_text=""):
        return ""


class _RunModelAccess:
    def __init__(self, budget_stop: str = "") -> None:
        self.issued: list[str] = []
        self.checked: list[str] = []
        self.failure_texts: list[str] = []
        self._budget_stop = budget_stop

    async def key_for(self, execution_id):
        self.issued.append(execution_id)
        return f"sk-run-{execution_id}"

    async def budget_stop(self, execution_id, failure_text=""):
        self.checked.append(execution_id)
        self.failure_texts.append(failure_text)
        return self._budget_stop


def _pod_scanner(source_root, pod_runner, access):
    return AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="security-review-model",
        ),
        profile="cms-ars",
        litellm_base_url="http://host.docker.internal:4000",
        source=_resolved(str(source_root)),
        pod_runner=pod_runner,
        run_model_access=access,
    )


_POD_TARGET = ScanTarget(
    repo="agentic-demo-service",
    ref="head",
    repo_root="/checkout",
    base_ref="base",
    execution_id="exec-1",
)


async def test_an_engine_pod_is_given_the_run_key_outside_its_environment(tmp_path):
    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _CapturingPodRunner:
        def __init__(self):
            self.specs = []

        async def run_engine(self, spec):
            self.specs.append(spec)
            return {"review_action": "COMMENT", "comments": []}

    pod = _CapturingPodRunner()
    access = _RunModelAccess()

    await _pod_scanner(source_root, pod, access).scan(_POD_TARGET)

    [spec] = pod.specs
    assert spec.model_key == "sk-run-exec-1"
    assert not [name for name in spec.env if "KEY" in name or "SECRET" in name]
    assert "sk-run-exec-1" not in repr(spec)
    assert access.issued == ["exec-1"]


async def test_an_engine_pod_refused_for_budget_raises_a_budget_stop(tmp_path):
    from services.integration.litellm_admin import (
        RUN_MODEL_BUDGET_EXCEEDED,
        ModelBudgetExceededError,
    )
    from services.orchestration.gates.pod_runner import PodEngineError

    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    refusal = (
        "gate 'ai-security-review' engine pod exited 2: Error code: 400 - "
        "Budget has been exceeded! Key=run-exec-1 Current cost: 0.2, Max budget: 0.1"
    )

    class _RefusedPodRunner:
        async def run_engine(self, spec):
            raise PodEngineError(refusal)

    access = _RunModelAccess(budget_stop=RUN_MODEL_BUDGET_EXCEEDED)

    with pytest.raises(ModelBudgetExceededError) as stopped:
        await _pod_scanner(source_root, _RefusedPodRunner(), access).scan(_POD_TARGET)

    assert stopped.value.reason == RUN_MODEL_BUDGET_EXCEEDED
    assert access.checked == ["exec-1"]
    assert access.failure_texts == [refusal]


async def test_an_engine_pod_failure_with_budget_left_is_a_scanner_outage(tmp_path):
    from adapters.interfaces.security_scanner import ScannerUnavailableError
    from services.orchestration.gates.pod_runner import PodEngineError

    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _FailingPodRunner:
        async def run_engine(self, spec):
            raise PodEngineError("gate 'ai-security-review' engine pod exited 1")

    with pytest.raises(ScannerUnavailableError):
        await _pod_scanner(source_root, _FailingPodRunner(), _RunModelAccess()).scan(_POD_TARGET)


async def test_a_run_key_the_broker_does_not_issue_is_a_scanner_outage(tmp_path):
    from adapters.interfaces.security_scanner import ScannerUnavailableError
    from services.tenant_broker.client import BrokerRefused

    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)

    class _Unreachable(_RunModelAccess):
        async def key_for(self, execution_id):
            raise BrokerRefused(0, "unreachable", "the tenant broker is unreachable")

    class _NeverRunPodRunner:
        async def run_engine(self, spec):
            raise AssertionError("no pod starts without a run key")

    with pytest.raises(ScannerUnavailableError):
        await _pod_scanner(source_root, _NeverRunPodRunner(), _Unreachable()).scan(_POD_TARGET)


@pytest.mark.parametrize("execution", ["pod", "subprocess"])
def test_each_engine_backend_resolves_the_run_key_and_holds_no_model_key(monkeypatch, execution):
    from services.integration.model_keys import RunModelAccess
    from services.orchestration.gates import builtin
    from services.orchestration.gates.builtin import engine_review_backend
    from tests.support import hermetic_settings

    settings = hermetic_settings(gate_engine_execution=execution)
    monkeypatch.setattr("scripts.config.get_settings", lambda: settings)
    monkeypatch.setattr(builtin, "_resolve_gate_model", lambda config: config.review_model)

    scanner = engine_review_backend(GateEngineConfig(enabled=True, review_model="m"))

    assert isinstance(scanner._run_model_access, RunModelAccess)
    assert (scanner._pod_runner is not None) == (execution == "pod")
    assert not [name for name in vars(scanner) if "api_key" in name]


async def test_the_engine_reads_the_change_from_a_file_outside_the_checkout(tmp_path, monkeypatch):
    import subprocess

    from services.orchestration.gates import change_diff

    monkeypatch.setattr(gate_engine, "write_change", change_diff.write_change)

    source_root = tmp_path / "engine"
    source_root.mkdir()
    _install_entrypoint(source_root)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    git = ["git", "-C", str(repo_root), "-c", "user.email=t@example.gov", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (repo_root / "a.py").write_text("one\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    (repo_root / "a.py").write_text("one\ntwo\n")
    (repo_root / "new.py").write_text("three\n")
    seen: dict[str, str] = {}

    async def fake_runner(args, cwd, env):
        path = Path(env["GATE_CHANGES_FILE"])
        seen["path"] = str(path)
        seen["diff"] = path.read_text()
        Path(args[args.index("--json-out") + 1]).write_text(json.dumps({"comments": []}))
        return CommandResult(returncode=0, stdout="", stderr="")

    scanner = AiReviewScanner(
        name="ai-security-review",
        config=GateEngineConfig(
            review_entrypoint="bin/review",
            classifier_entrypoint="bin/classify",
            enabled=True,
            mode="local",
            local_path=str(source_root),
            review_model="m",
        ),
        litellm_base_url="http://litellm:4000",
        runner=fake_runner,
        source=ResolvedEngineSource(path=str(source_root), mode="local", version="c" * 40),
    )

    await scanner.scan(ScanTarget(repo="r", ref="main", repo_root=str(repo_root)))

    assert not seen["path"].startswith(str(repo_root))
    assert "+two" in seen["diff"]
    assert "+++ b/new.py" in seen["diff"] and "+three" in seen["diff"]
    assert not Path(seen["path"]).exists()


async def test_test_triage_runs_in_a_gate_pod_with_the_runs_key(monkeypatch):
    from services.integration.model_keys import RunModelAccess
    from services.orchestration.gates import builtin, engine_source
    from services.orchestration.gates.gate_engine import FailureTriage
    from services.orchestration.temporal_activities.gates import (
        ClassifyTestFailuresRequest,
        classify_test_failures,
    )
    from temporalio.testing import ActivityEnvironment
    from tests.support import hermetic_settings

    pod_runner = object()
    seen: list[tuple[AiTestClassifier, ScanTarget]] = []

    async def classify(self, target):
        seen.append((self, target))
        return FailureTriage("OBSERVED", "", [], False, False, False)

    monkeypatch.setattr("scripts.config.get_settings", lambda: hermetic_settings())
    monkeypatch.setattr(builtin, "engine_pod_runner", lambda settings: pod_runner)
    monkeypatch.setattr(engine_source, "load_gate_engine_configs", lambda settings: {})
    monkeypatch.setattr(
        engine_source, "triage_engine", lambda configs: GateEngineConfig(enabled=True)
    )
    monkeypatch.setattr(AiTestClassifier, "classify", classify)

    await ActivityEnvironment().run(
        classify_test_failures,
        ClassifyTestFailuresRequest(
            task_id="T-1", execution_id="exec-3", repo="r", ref="main", repo_root="/checkout"
        ),
    )

    [(classifier, target)] = seen
    assert classifier._pod_runner is pod_runner
    assert isinstance(classifier._run_model_access, RunModelAccess)
    assert target.execution_id == "exec-3"
