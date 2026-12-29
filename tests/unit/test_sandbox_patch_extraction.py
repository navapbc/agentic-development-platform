"""Sandbox copy-in and patch extraction run git commands that survive agent commits."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from openhands.runtime import provisioner as provisioner_module
from openhands.runtime.provisioner import (
    _BASE_TAG,
    KubernetesSandboxProvisioner,
    SandboxHandle,
    SandboxSpec,
    build_pod_manifest,
    pod_name_for,
    sandbox_template,
)
from openhands.runtime.sandbox_contract import SANDBOX_TMP
from services import process
from services.orchestration.sandbox_claims import ClaimState, SandboxClaims
from tests.support import TLS_SIDECAR_IMAGE

PROJECT = "/workspace/project"
# The sandbox image extracts with GNU tar, and bsdtar on a macOS host has no such option.
GNU_TAR = "GNU tar" in subprocess.run(["tar", "--version"], capture_output=True, text=True).stdout


def _handle() -> SandboxHandle:
    return SandboxHandle(name="pod-1", namespace="agent-sandbox", base_url="http://pod-1:8000")


class _LocalWorkspace:
    """The agent server's file and command API, run against a local directory per remote root."""

    def __init__(self, roots: dict[str, Path]) -> None:
        self.roots = roots
        self.commands: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    def _local(self, remote: str) -> Path:
        for prefix, root in self.roots.items():
            if remote.startswith(prefix):
                return root / remote[len(prefix) :].lstrip("/")
        raise AssertionError(f"no local root for {remote}")

    def _rewrite(self, command: str) -> str:
        for prefix, root in self.roots.items():
            command = command.replace(prefix, str(root))
        return command if GNU_TAR else command.replace(" --no-overwrite-dir", "")

    async def file_upload(self, source, destination):
        target = self._local(str(destination))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return SimpleNamespace(success=True, error=None)

    async def file_download(self, source, destination):
        shutil.copyfile(self._local(str(source)), destination)
        return SimpleNamespace(success=True, error=None)

    async def execute_command(self, command, cwd=None, timeout=30.0):
        self.commands.append(command)
        result = subprocess.run(
            ["sh", "-c", self._rewrite(command)], capture_output=True, text=True
        )
        return SimpleNamespace(
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            timeout_occurred=False,
        )


def _provisioner(monkeypatch, workspace: _LocalWorkspace) -> KubernetesSandboxProvisioner:
    provisioner = KubernetesSandboxProvisioner(
        in_cluster=False, claims=cast(SandboxClaims, object())
    )
    monkeypatch.setattr(provisioner, "_workspace", lambda handle, working_dir: workspace)
    return provisioner


def _roots(tmp_path: Path) -> dict[str, Path]:
    (tmp_path / "tmp").mkdir()
    return {PROJECT: tmp_path / "project", SANDBOX_TMP: tmp_path / "tmp"}


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


async def test_copy_in_commits_the_copied_tree_and_tags_it_despite_signing_and_hooks(
    tmp_path, monkeypatch
):
    source = tmp_path / "src"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main", ".")
    _git(source, "config", "user.email", "seed@example.com")
    _git(source, "config", "user.name", "seed")
    (source / "a.txt").write_text("a\n")
    _git(source, "add", "-A")
    _git(source, "commit", "-qm", "seed")
    _git(source, "config", "commit.gpgsign", "true")
    hook = source / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    (source / "b.txt").write_text("b\n")
    roots = _roots(tmp_path)
    workspace = _LocalWorkspace(roots)

    await _provisioner(monkeypatch, workspace).copy_in(_handle(), str(source), PROJECT)

    project = roots[PROJECT]
    assert "b.txt" in _git(project, "show", "--stat", "--format=%s", _BASE_TAG)
    assert _git(project, "config", "user.email").strip() == "openhands@all-hands.dev"
    assert list(roots[SANDBOX_TMP].iterdir()) == []


async def test_copy_in_tolerates_a_tree_that_was_copied_in_clean(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    _git(source, "init", "-q", ".")
    (source / "a.txt").write_text("a\n")
    _git(source, "add", "-A")
    _git(source, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x")
    roots = _roots(tmp_path)

    await _provisioner(monkeypatch, _LocalWorkspace(roots)).copy_in(_handle(), str(source), PROJECT)

    assert _git(roots[PROJECT], "rev-parse", _BASE_TAG) == _git(roots[PROJECT], "rev-parse", "HEAD")


async def test_a_failed_copy_in_command_raises_its_error(tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("a\n")

    with pytest.raises(provisioner_module.SandboxExecError):
        await _provisioner(monkeypatch, _LocalWorkspace(_roots(tmp_path))).copy_in(
            _handle(), str(source), PROJECT
        )


def _sandbox_pair(tmp_path, tracked: dict[str, bytes]):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git(workspace, "init", "-q")
    for name, body in tracked.items():
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_bytes(body)
    _git(workspace, "add", "-A")
    _git(workspace, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "x")
    roots = _roots(tmp_path)
    shutil.copytree(workspace, roots[PROJECT])
    _git(roots[PROJECT], "tag", _BASE_TAG)
    return workspace, roots


async def _extract(roots, monkeypatch) -> str:
    return await _provisioner(monkeypatch, _LocalWorkspace(roots)).extract_patch(_handle(), PROJECT)


async def test_an_extracted_patch_carrying_a_binary_file_applies_to_the_workspace(
    tmp_path, monkeypatch
):
    from openhands.runtime.runtime import _apply_patch

    workspace, roots = _sandbox_pair(tmp_path, {"calc.py": b"def add(a, b):\n    return a + b\n"})
    sandbox = roots[PROJECT]
    (sandbox / "logo.png").write_bytes(bytes(range(256)))
    (sandbox / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
    )

    _apply_patch(str(workspace), await _extract(roots, monkeypatch))

    assert (workspace / "logo.png").read_bytes() == bytes(range(256))
    assert "def mul" in (workspace / "calc.py").read_text()


async def test_the_extracted_patch_leaves_out_untracked_build_artifacts(tmp_path, monkeypatch):
    _, roots = _sandbox_pair(tmp_path, {"calc.py": b"x = 1\n", "build/generate.py": b"y = 1\n"})
    sandbox = roots[PROJECT]
    (sandbox / "calc.py").write_text("x = 2\n")
    (sandbox / "build" / "generate.py").write_text("y = 2\n")
    for artifact in (
        "__pycache__/calc.cpython-313.pyc",
        "tests/__pycache__/test_calc.cpython-313.pyc",
        "stray.pyc",
        ".pytest_cache/v/cache/lastfailed",
        "node_modules/left-pad/index.js",
        "target/classes/App.class",
        "build/output.bin",
        "dist/calc-0.1.tar.gz",
        ".venv/bin/python",
    ):
        (sandbox / artifact).parent.mkdir(parents=True, exist_ok=True)
        (sandbox / artifact).write_bytes(b"\x00artifact")

    patch = await _extract(roots, monkeypatch)

    changed = sorted(
        line.split(" b/")[-1] for line in patch.splitlines() if line.startswith("diff --git")
    )
    assert changed == ["build/generate.py", "calc.py"]


async def test_extract_patch_falls_back_to_the_index_diff_without_the_base_tag(
    tmp_path, monkeypatch
):
    _, roots = _sandbox_pair(tmp_path, {"calc.py": b"x = 1\n"})
    _git(roots[PROJECT], "tag", "-d", _BASE_TAG)
    (roots[PROJECT] / "new.py").write_text("z = 1\n")

    patch = await _extract(roots, monkeypatch)

    assert "b/new.py" in patch


class _Claims:
    """Holds claims by name and reports each one with the given state while it exists."""

    def __init__(self, state: ClaimState, *, pool_missing: Exception | None = None) -> None:
        self.state = state
        self.pool_missing = pool_missing
        self.created: list = []
        self.deleted: list[str] = []
        self.pools: list[str] = []

    async def wait_for_pool(self, namespace, name):
        self.pools.append(name)
        if self.pool_missing is not None:
            raise self.pool_missing

    async def create(self, request):
        self.created.append(request)

    async def get(self, namespace, name):
        return self.state if any(r.name == name for r in self.created) else None

    async def delete(self, namespace, name, *, uid="", wait=False, timeout=0.0):
        self.deleted.append(name)
        self.created = [r for r in self.created if r.name != name]
        return True


def _claiming(claims: _Claims, **kwargs) -> KubernetesSandboxProvisioner:
    return KubernetesSandboxProvisioner(
        claims=cast(SandboxClaims, claims), poll_interval_seconds=0.0, **kwargs
    )


def _ready(execution_id: str) -> ClaimState:
    from openhands.runtime.sandbox_tls import service_name

    return ClaimState(
        ready=True, service_fqdn=service_name(pod_name_for(execution_id), "agent-sandbox")
    )


async def test_provision_claims_the_image_pool_with_the_run_settings():
    claims = _Claims(_ready("exec-9"))
    spec = SandboxSpec(
        tls_sidecar_image=TLS_SIDECAR_IMAGE,
        execution_id="exec-9",
        image="img@sha256:" + "a" * 64,
        litellm_base_url="http://litellm:4000",
        session_api_key="k" * 40,
        env={"EXTRA": "1"},
    )

    handle = await _claiming(claims).provision(spec)

    [request] = claims.created
    assert handle.base_url == "https://agent-sandbox-exec-9.agent-sandbox.svc.cluster.local:8443"
    assert request.warm_pool == sandbox_template(spec).name == claims.pools[0]
    assert request.container_env["agent-server"] == {
        "LLM_BASE_URL": "http://litellm:4000",
        "EXTRA": "1",
        "SESSION_API_KEY": "k" * 40,
    }
    assert set(request.container_env["tls-sidecar"]) == {
        "TLS_SIDECAR_CERTIFICATE",
        "TLS_SIDECAR_KEY",
    }
    assert request.labels["agentic-dev-platform/execution-id"] == "exec-9"
    assert request.shutdown_time is not None


def test_every_run_of_an_image_shares_one_template():
    first = SandboxSpec(
        tls_sidecar_image=TLS_SIDECAR_IMAGE,
        execution_id="exec-1",
        image="img",
        session_api_key="a" * 40,
    )
    second = SandboxSpec(
        tls_sidecar_image=TLS_SIDECAR_IMAGE,
        execution_id="exec-2",
        image="img",
        session_api_key="b" * 40,
        litellm_base_url="http://other:4000",
        max_wall_clock_seconds=60.0,
    )

    assert sandbox_template(first).name == sandbox_template(second).name
    assert (
        sandbox_template(first).name
        != sandbox_template(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="other")
        ).name
    )


def test_an_agent_template_gives_each_claim_its_service_and_a_builder_template_does_not():
    from services.orchestration.sandbox_templates import pod_template

    spec = SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
    agent = sandbox_template(spec)
    without_service = pod_template("agent", build_pod_manifest(spec))

    assert agent.template("ns")["spec"]["service"] is True
    assert "service" not in without_service.template("ns")["spec"]
    assert agent.name != without_service.name


async def test_provision_claims_nothing_when_the_image_has_no_template():
    claims = _Claims(ClaimState(), pool_missing=RuntimeError("No sandbox template agent-0f"))

    with pytest.raises(RuntimeError, match="No sandbox template"):
        await _claiming(claims).provision(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
        )

    assert claims.created == []


async def test_provision_deletes_a_claim_that_is_not_ready_in_time():
    claims = _Claims(ClaimState())

    with pytest.raises(TimeoutError):
        await _claiming(claims, ready_timeout_seconds=0.0).provision(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
        )

    assert claims.deleted == [pod_name_for("exec-1")]


async def test_provision_deletes_a_claim_whose_pod_finished_before_ready():
    claims = _Claims(ClaimState(finished=True, reason="PodFailed", message="Error"))

    with pytest.raises(RuntimeError, match="finished before it became ready: PodFailed"):
        await _claiming(claims).provision(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
        )

    assert claims.deleted == [pod_name_for("exec-1")]


async def test_port_forward_provision_tears_down_the_sandbox_when_the_forward_fails(monkeypatch):
    from openhands.runtime.provisioner import FakeSandboxProvisioner, PortForwardSandboxProvisioner

    class _ExitedForward:
        def __init__(self, args, **kwargs):
            pass

        def poll(self):
            return 1

    monkeypatch.setattr(process, "Popen", _ExitedForward)
    inner = FakeSandboxProvisioner()
    provisioner = PortForwardSandboxProvisioner(inner)

    with pytest.raises(RuntimeError, match="port-forward exited"):
        await provisioner.provision(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
        )

    assert [handle.name for handle in inner.torn_down] == [pod_name_for("exec-1")]


def test_the_sandbox_writes_no_python_bytecode() -> None:
    env = build_pod_manifest(
        SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE,
            execution_id="exec-1",
            image="img@sha256:" + "a" * 64,
        )
    )["spec"]["containers"][0]["env"]

    assert {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"} in env


async def test_provision_refuses_a_sandbox_whose_service_is_not_the_one_its_certificate_names():
    claims = _Claims(ClaimState(ready=True, service_fqdn="other.agent-sandbox.svc.cluster.local"))

    with pytest.raises(RuntimeError, match="not the agent-sandbox-exec-1.agent-sandbox"):
        await _claiming(claims).provision(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
        )

    assert claims.deleted == [pod_name_for("exec-1")]
