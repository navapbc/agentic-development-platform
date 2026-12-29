import json
import subprocess
from typing import Any

import pytest
from services.operator_remedy import NEXT_STEP_PREFIX
from services.orchestration.gates.pod_runner import (
    CHECKS_POD_RESOURCES,
    DEFAULT_POD_RESOURCES,
    PodEngineError,
    PodEngineRunner,
    PodEngineSpec,
    _run_script,
    _tail,
    build_pod_manifest,
    describe_pod_not_ready,
    pod_name_for,
)

pytestmark = pytest.mark.usefixtures("allow_any_image")

DIGEST = "sha256:" + "a" * 64
_engine_dir = ""


@pytest.fixture(autouse=True)
def engine_source(tmp_path):
    global _engine_dir
    source = tmp_path / "engine"
    source.mkdir()
    (source / "Dockerfile").write_text(f"FROM python:3.14-slim@{DIGEST}\n", encoding="utf-8")
    _engine_dir = str(source)
    return source


class _FakePodOps:
    def __init__(self, *, exec_result=(0, "{}", ""), fail_ready=False):
        self._exec_result = exec_result
        self._fail_ready = fail_ready
        self.created = []
        self.copied = []
        self.execed = []
        self.deleted = []
        self.ready = []

    async def create(self, manifest):
        self.created.append(manifest)

    async def wait_ready(self, pod, namespace):
        if self._fail_ready:
            raise PodEngineError("not ready")
        self.ready.append((pod, namespace))

    async def copy_in(self, pod, namespace, source_dir, dest_dir):
        self.copied.append((source_dir, dest_dir))

    async def copy_out(self, pod, namespace, source_dir, dest_dir, manifest_path):
        return None

    async def exec_capture(self, pod, namespace, script, outputs=()):
        self.execed.append(script)
        return self._exec_result

    async def delete(self, pod, namespace):
        self.deleted.append((pod, namespace))


def _spec(**over):
    base: dict[str, Any] = dict(
        name="ai-security-review",
        execution_id="exec-1",
        checkout_dir="/tmp/checkout",
        entrypoint="engines/security-compliance-review/harness/ai-pr-review",
        base_ref="abc123",
        source_path=_engine_dir,
        env={"AI_REVIEW_TOOL": "claude", "AI_REVIEW_PROFILE": "cms-ars"},
    )
    base.update(over)
    return PodEngineSpec(**base)


async def test_run_engine_builds_copies_execs_and_parses():
    doc = {"review_action": "COMMENT", "comments": [{"severity": "HIGH"}]}
    ops = _FakePodOps(exec_result=(0, json.dumps(doc), ""))
    runner = PodEngineRunner(ops)

    result = await runner.run_engine(_spec())

    assert result == doc
    assert ops.copied[:2] == [(_engine_dir, "/engine"), ("/tmp/checkout", "/workspace")]
    assert ops.copied[2][1] == "/etc/containers"
    assert ops.deleted, "pod must be torn down"
    script = ops.execed[0]
    assert "buildah bud -t gate-tool /engine" in script
    assert "--against abc123" in script
    assert "-e AI_REVIEW_PROFILE=cms-ars" in script
    assert "-e AI_REVIEW_TOOL=claude" in script


async def test_image_mode_skips_the_build():
    ops = _FakePodOps(exec_result=(0, "{}", ""))
    runner = PodEngineRunner(ops)
    await runner.run_engine(_spec(source_path="", image="returntocorp/semgrep:1.0"))
    script = ops.execed[0]
    assert "buildah bud" not in script
    assert "img=returntocorp/semgrep:1.0" in script
    assert ops.copied[0] == ("/tmp/checkout", "/workspace")
    assert ops.copied[1][1] == "/etc/containers"


def test_image_mode_runs_the_harness_inside_the_image():
    script = _run_script(_spec(source_path="", image="registry.example/security-policy:1"))

    assert "-v /engine:/engine" not in script
    assert "bash /engine/engines/security-compliance-review/harness/ai-pr-review" in script


def test_a_source_mode_mounts_the_copied_engine():
    assert "-v /engine:/engine" in _run_script(_spec())


async def test_nonzero_exit_raises_and_tears_down():
    ops = _FakePodOps(exec_result=(2, "", "boom"))
    runner = PodEngineRunner(ops)
    with pytest.raises(PodEngineError, match="exited 2"):
        await runner.run_engine(_spec())
    assert ops.deleted, "pod must be torn down even on failure"


async def test_unparseable_output_raises():
    ops = _FakePodOps(exec_result=(0, "not json", ""))
    runner = PodEngineRunner(ops)
    with pytest.raises(PodEngineError, match="no parseable JSON"):
        await runner.run_engine(_spec())


async def test_teardown_runs_when_ready_fails():
    ops = _FakePodOps(fail_ready=True)
    runner = PodEngineRunner(ops)
    with pytest.raises(PodEngineError):
        await runner.run_engine(_spec())
    assert ops.deleted


def _engine_trust(tmp_path, *, with_ca: bool) -> str:
    from services.litellm_ca import LITELLM_CA_MOUNT
    from services.orchestration.gates import pod_runner

    mounted = tmp_path / "mounted"
    mounted.mkdir()
    if with_ca:
        (mounted / "ca.pem").write_text("PLATFORM\n")
    roots = tmp_path / "roots.pem"
    roots.write_text("ROOTS\n")
    script = (
        pod_runner._ENGINE_TRUST.replace(pod_runner._ENGINE_TRUST_DIR, str(tmp_path / "trust"))
        .replace(f"ca={LITELLM_CA_MOUNT}/ca.pem", f"ca={mounted}/ca.pem")
        .replace("/etc/pki/tls/certs/ca-bundle.crt", str(roots))
    )
    return subprocess.run(
        ["sh", "-c", script + 'printf "%s" "$trust"'], capture_output=True, text=True, check=True
    ).stdout


def test_the_engine_trusts_the_platform_ca_beside_the_builder_roots(tmp_path):
    flags = _engine_trust(tmp_path, with_ca=True)

    assert (tmp_path / "trust" / "bundle.pem").read_text() == "ROOTS\nPLATFORM\n"
    assert f"-v {tmp_path / 'trust'}:/etc/litellm-ca:ro" in flags
    assert "-e NODE_EXTRA_CA_CERTS=/etc/litellm-ca/ca.pem" in flags
    assert "-e SSL_CERT_FILE=/etc/litellm-ca/bundle.pem" in flags
    [engine_run] = [line for line in _run_script(_spec()).splitlines() if '"$ctr" -- bash' in line]
    assert " $trust " in engine_run


def test_an_engine_without_the_ca_mounted_runs_with_its_own_roots(tmp_path):
    assert _engine_trust(tmp_path, with_ca=False) == ""


def test_the_builder_pod_mounts_the_litellm_ca():
    from services.orchestration.gates.pod_runner import build_pod_manifest

    manifest = build_pod_manifest("p", "ns", "builder:1")

    assert {"name": "litellm-ca", "configMap": {"name": "litellm-ca"}} in manifest["spec"][
        "volumes"
    ]
    assert {"name": "litellm-ca", "mountPath": "/etc/litellm-ca", "readOnly": True} in manifest[
        "spec"
    ]["containers"][0]["volumeMounts"]


def test_run_script_treats_exit_1_as_success():
    script = _run_script(_spec())
    assert "[ $rc -ne 0 ] && [ $rc -ne 1 ]" in script


def test_run_script_makes_the_workspace_writable_for_a_nonroot_engine_user():
    script = _run_script(_spec())
    assert "chmod 0777 /workspace" in script


def test_run_script_commits_the_working_tree_snapshot_before_review():
    script = _run_script(_spec())
    # The agent's change is the uncommitted working tree, committed as root so the engine's
    # `git diff <base> HEAD` sees it. The commit must precede the review invocation.
    assert "git add -A" in script
    assert "commit -q -m gate-review-snapshot" in script
    assert "buildah run --user root" in script
    assert script.index("gate-review-snapshot") < script.index("--against")


def test_run_script_disables_git_ownership_check_for_the_mounted_checkout():
    script = _run_script(_spec())
    assert "GIT_CONFIG_KEY_0=safe.directory" in script
    assert "GIT_CONFIG_VALUE_0=*" in script


def test_run_script_repoints_the_host_gateway_alias_to_pod_dns():
    script = _run_script(_spec())
    assert "getent hosts host.docker.internal" in script
    assert "--add-host host.docker.internal:$gw" in script
    assert "buildah from $hostflag" in script


def test_run_script_disables_tls_verify_for_an_insecure_registry_pull():
    script = _run_script(
        _spec(source_path="", image="host.docker.internal:5001/gate-tool:519dd2f", tls_verify=False)
    )
    assert "buildah from --tls-verify=false $hostflag" in script


def test_run_script_keeps_tls_verify_on_by_default_in_image_mode():
    script = _run_script(_spec(source_path="", image="host.docker.internal:5001/gate-tool:519dd2f"))
    assert "--tls-verify=false" not in script
    assert "buildah from $hostflag" in script


def test_run_script_never_adds_tls_flag_in_build_mode():
    # Build mode uses a local tag with no registry pull, so tls_verify is irrelevant even if off.
    script = _run_script(_spec(tls_verify=False))
    assert "--tls-verify=false" not in script


def test_tail_returns_the_end_of_a_long_stream():
    text = "head-marker " + ("x" * 5000) + " tail-marker"
    tailed = _tail(text, limit=100)
    assert tailed.endswith("tail-marker")
    assert "head-marker" not in tailed
    assert tailed.startswith("...(truncated)...")


def test_tail_returns_short_text_unchanged():
    assert _tail("  brief error  ") == "brief error"


def test_pod_name_is_sanitised_and_bounded():
    name = pod_name_for("AI_Security/Review", "exec-1")
    assert name.startswith("gate-engine-")
    assert len(name) <= 63
    assert name == name.lower()


def _security_context(manifest):
    return manifest["spec"]["containers"][0]["securityContext"]


def test_pod_manifest_confines_root_to_a_user_namespace():
    manifest = build_pod_manifest("pod-1", "agent-sandbox", "builder:1")
    assert manifest["spec"]["hostUsers"] is False
    assert _security_context(manifest) == {
        "runAsUser": 0,
        "allowPrivilegeEscalation": False,
        "seccompProfile": {"type": "RuntimeDefault"},
        "capabilities": {"add": ["SYS_ADMIN"]},
    }


def test_pod_manifest_defaults_to_the_small_gate_allocation():
    manifest = build_pod_manifest("pod-1", "agent-sandbox", "builder:1")
    assert manifest["spec"]["containers"][0]["resources"] == DEFAULT_POD_RESOURCES


def test_pod_manifest_accepts_a_larger_allocation():
    manifest = build_pod_manifest(
        "pod-1", "agent-sandbox", "builder:1", resources=CHECKS_POD_RESOURCES
    )
    assert manifest["spec"]["containers"][0]["resources"]["limits"]["cpu"] == "6"


def test_pod_manifest_does_not_share_mutable_resource_state():
    first = build_pod_manifest("pod-1", "agent-sandbox", "builder:1")
    first["spec"]["containers"][0]["resources"]["limits"]["cpu"] = "99"
    second = build_pod_manifest("pod-2", "agent-sandbox", "builder:1")
    assert second["spec"]["containers"][0]["resources"]["limits"]["cpu"] == "2"
    assert DEFAULT_POD_RESOURCES["limits"]["cpu"] == "2"


def test_pod_manifest_runs_anywhere_without_a_node_pool():
    spec = build_pod_manifest("pod-1", "agent-sandbox", "builder:1")["spec"]
    assert "nodeSelector" not in spec and "tolerations" not in spec


async def test_runner_places_the_pod_on_the_tainted_sandbox_pool():
    ops = _FakePodOps()
    runner = PodEngineRunner(ops, node_pool="sandbox")
    await runner.run_engine(
        PodEngineSpec(
            name="gate",
            execution_id="exec-1",
            checkout_dir="/tmp/checkout",
            entrypoint="run.sh",
            base_ref="main",
            image="img",
        )
    )
    spec = ops.created[0]["spec"]
    assert spec["nodeSelector"] == {"agentic-dev-platform/node-pool": "sandbox"}
    assert spec["tolerations"] == [
        {"key": "agentic-dev-platform/sandbox", "operator": "Exists", "effect": "NoSchedule"}
    ]


def _unschedulable_status(message="0/1 nodes are available: 1 Insufficient cpu."):
    return {
        "phase": "Pending",
        "conditions": [
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": message,
            }
        ],
    }


def test_an_unschedulable_pod_is_described_as_a_resource_shortfall():
    text = describe_pod_not_ready(_unschedulable_status(), "p", "n")

    assert "Pending" in text
    assert "Unschedulable" in text
    assert "Insufficient cpu" in text
    assert f"{NEXT_STEP_PREFIX} Give the cluster node more CPU" in text
    assert "DEFAULT_POD_RESOURCES and CHECKS_POD_RESOURCES" in text


def test_a_pod_whose_image_will_not_pull_names_the_registry_as_the_next_check():
    text = describe_pod_not_ready(
        {
            "phase": "Pending",
            "conditions": [{"type": "PodScheduled", "status": "True"}],
            "containerStatuses": [
                {
                    "state": {
                        "waiting": {
                            "reason": "ImagePullBackOff",
                            "message": "back-off pulling image quay.io/buildah/stable",
                        }
                    }
                }
            ],
        },
        "p",
        "n",
    )

    assert "ImagePullBackOff" in text
    assert "quay.io/buildah/stable" in text
    assert text.startswith("The pod is Pending and its container is waiting")
    assert f"{NEXT_STEP_PREFIX} Check that GATE_ENGINE_BUILDER_IMAGE" in text


def test_a_pod_with_no_explaining_condition_still_reports_its_phase():
    text = describe_pod_not_ready({"phase": "Running"}, "runner-7", "gates")

    assert "Running" in text
    assert f"{NEXT_STEP_PREFIX} Run `kubectl describe pod -n gates runner-7`" in text


async def test_a_source_build_admits_its_base_images_with_the_pod_images(monkeypatch):
    from services.orchestration.gates import image_admission

    admitted: list[list[str]] = []

    async def record(images):
        admitted.append(list(images))
        return image_admission.Admission(images=(), policy=image_admission.ImagePolicy(), tenant="")

    monkeypatch.setattr(image_admission, "admit_images", record)

    await PodEngineRunner(_FakePodOps(), builder_image="builder@" + DIGEST).run_engine(_spec())

    assert admitted == [["builder@" + DIGEST, "python:3.14-slim@" + DIGEST]]


async def test_a_source_build_from_an_undigested_base_is_refused_before_the_pod(engine_source):
    from services.orchestration.gates.image_admission import ImageRefusedError

    (engine_source / "Dockerfile").write_text("FROM python:3.14-slim\n", encoding="utf-8")
    ops = _FakePodOps()

    with pytest.raises(ImageRefusedError, match="carries no @sha256: digest"):
        await PodEngineRunner(ops).run_engine(_spec())

    assert ops.created == []


async def test_the_change_file_reaches_the_non_root_engine_readable_and_read_only():
    ops = _FakePodOps(exec_result=(0, "{}", ""))

    await PodEngineRunner(ops).run_engine(_spec(changes_dir="/tmp/gate-changes-1"))

    assert ("/tmp/gate-changes-1", "/gate-changes") in ops.copied
    engine_run = next(
        line
        for line in ops.execed[0].splitlines()
        if "--json-out" in line and "buildah run" in line
    )
    assert "-v /gate-changes:/gate-changes:ro" in engine_run
    assert "-e GATE_CHANGES_FILE=/gate-changes/changes.diff" in engine_run
    script = ops.execed[0].splitlines()
    readable = script.index("chmod -R a+rX /gate-changes")
    assert readable < script.index(engine_run)


async def test_a_triage_gate_pod_receives_the_run_key_as_a_file_and_no_key_in_its_env(tmp_path):
    from pathlib import Path

    from adapters.interfaces.security_scanner import ScanTarget
    from services.orchestration.gates.engine_source import GateEngineConfig, ResolvedEngineSource
    from services.orchestration.gates.gate_engine import AiTestClassifier
    from services.orchestration.gates.pod_runner import MODEL_KEY_FILE, MODEL_KEY_MOUNT

    class _KeyFileOps(_FakePodOps):
        def __init__(self):
            super().__init__(exec_result=(0, json.dumps({"classifications": []}), ""))
            self.files: dict[str, str] = {}

        async def copy_in(self, pod, namespace, source_dir, dest_dir):
            await super().copy_in(pod, namespace, source_dir, dest_dir)
            if dest_dir == MODEL_KEY_MOUNT:
                key_file = Path(source_dir) / MODEL_KEY_FILE
                self.files[dest_dir] = key_file.read_text()
                self.files["mode"] = oct(key_file.stat().st_mode & 0o777)

    class _Access:
        async def key_for(self, execution_id):
            return f"sk-run-{execution_id}"

    repo = tmp_path / "repo"
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.gov", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    ops = _KeyFileOps()
    classifier = AiTestClassifier(
        name="test-triage",
        config=GateEngineConfig(
            classifier_entrypoint="bin/classify", enabled=True, triage_model="review-model"
        ),
        litellm_base_url="https://litellm.agentic-dev-platform.svc.cluster.local:4443",
        source=ResolvedEngineSource(path=_engine_dir, mode="local", version="c" * 40),
        pod_runner=PodEngineRunner(ops),
        run_model_access=_Access(),
    )

    await classifier.classify(
        ScanTarget(repo="r", ref="main", repo_root=str(repo), execution_id="exec-7")
    )

    [manifest] = ops.created
    pod_env = [
        variable["name"]
        for container in manifest["spec"]["containers"]
        for variable in container.get("env", [])
    ]
    assert not [name for name in pod_env if "KEY" in name or "SECRET" in name]
    assert ops.files == {MODEL_KEY_MOUNT: "sk-run-exec-7", "mode": "0o600"}
    [script] = ops.execed
    assert "sk-run-exec-7" not in script
    assert f"model_key=$(cat {MODEL_KEY_MOUNT}/{MODEL_KEY_FILE})" in script
    assert '-e "ANTHROPIC_API_KEY=$model_key"' in script
    assert "bin/classify" in script


def test_every_registry_pull_trusts_the_platform_ca_first():
    from services.litellm_ca import REGISTRY_TRUST
    from services.orchestration.checks.runner import ChecksSpec, _checks_script
    from services.orchestration.gates.scanner_pod import scan_script

    image = "host.docker.internal:5001/gate-tool:1"
    scripts = [
        _run_script(_spec(source_path="", image=image)),
        _checks_script(ChecksSpec("repo", "e1", "/checkout", "make test", image=image)),
        scan_script(image, ["semgrep"]),
    ]

    for script in scripts:
        assert "--tls-verify=false" not in script
        assert 0 <= script.index(REGISTRY_TRUST) < script.index("buildah from")
