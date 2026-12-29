"""The claim-backed pod transport: the job archive, the sandbox-job entrypoint, and the waits."""

from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from services.litellm_ca import LITELLM_CA_FILE
from services.orchestration.gates import claim_ops
from services.orchestration.gates.claim_ops import (
    ClaimPodOps,
    job_archive,
    parse_result,
    stage_input,
)
from services.orchestration.gates.pod_runner import (
    CHECKS_POD_RESOURCES,
    PodEngineError,
    build_pod_manifest,
)
from services.orchestration.sandbox_claims import (
    ClaimRequest,
    ClaimState,
    MissingTemplateError,
    SandboxClaims,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SANDBOX_JOB = REPO_ROOT / "docker" / "buildah" / "sandbox-job.sh"


def _run_sandbox_job(
    tmp_path: Path, script: str, inputs, outputs, env: dict[str, str] | None = None
) -> dict[str, bytes]:
    staged = [
        (stage_input(source, tmp_path, index), dest) for index, (source, dest) in enumerate(inputs)
    ]
    archive = job_archive(script, staged, outputs, tmp_path)
    result = tmp_path / "result.tar"
    subprocess.run(
        ["sh", str(SANDBOX_JOB)],
        env={
            "PATH": "/usr/bin:/bin",
            "JOB_URL": archive.as_uri(),
            "RESULT_URL": result.as_uri(),
            **(env or {}),
        },
        check=True,
    )
    with tarfile.open(result) as packed:
        return {
            m.name.removeprefix("./"): _extracted(packed, m)
            for m in packed.getmembers()
            if m.isfile()
        }


def _extracted(packed: tarfile.TarFile, member: tarfile.TarInfo | str) -> bytes:
    extracted = packed.extractfile(member)
    assert extracted is not None
    return extracted.read()


@pytest.mark.skipif(shutil.which("curl") is None, reason="sandbox-job transfers with curl")
def test_sandbox_job_unpacks_inputs_runs_the_script_and_returns_the_declared_outputs(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("hello\n")
    workspace = tmp_path / "workspace"
    listing = workspace / ".list"
    script = (
        f"cat {workspace}/a.txt; echo oops >&2; echo made > {workspace}/b.txt; "
        f"echo b.txt > {listing}; exit 3"
    )

    files = _run_sandbox_job(
        tmp_path, script, [(str(source), str(workspace))], [(str(workspace), str(listing))]
    )

    parsed = parse_result(_tar(files))
    assert (parsed.exit_code, parsed.stdout, parsed.stderr) == (3, "hello\n", "oops\n")
    with tarfile.open(fileobj=io.BytesIO(parsed.outputs[0])) as output:
        assert _extracted(output, "b.txt") == b"made\n"


@pytest.mark.skipif(shutil.which("curl") is None, reason="sandbox-job transfers with curl")
def test_sandbox_job_sends_the_tenant_key_headers_its_result_url_signs(tmp_path):
    bin_dir, log = tmp_path / "bin", tmp_path / "curl.log"
    bin_dir.mkdir()
    wrapper = bin_dir / "curl"
    wrapper.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {log}\nexec {shutil.which("curl")} "$@"\n'
    )
    wrapper.chmod(0o755)

    _run_sandbox_job(
        tmp_path,
        "true",
        [],
        [],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "RESULT_KMS_KEY_ID": "arn:aws:kms:r:1:key/k"},
    )

    upload = [line for line in log.read_text().splitlines() if "-X PUT" in line]
    assert len(upload) == 1
    assert "-H x-amz-server-side-encryption: aws:kms" in upload[0]
    assert "-H x-amz-server-side-encryption-aws-kms-key-id: arn:aws:kms:r:1:key/k" in upload[0]


@pytest.mark.skipif(shutil.which("curl") is None, reason="sandbox-job transfers with curl")
def test_sandbox_job_returns_no_output_for_a_manifest_the_script_did_not_write(tmp_path):
    files = _run_sandbox_job(tmp_path, "true", [], [(str(tmp_path), str(tmp_path / "absent"))])

    assert parse_result(_tar(files)).outputs == {}


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as packed:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            packed.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def test_a_result_without_an_exit_code_is_an_engine_error():
    with pytest.raises(PodEngineError, match="no exit code"):
        parse_result(_tar({"stdout": b"x"}))


def test_each_pod_shape_claims_the_pool_named_by_its_spec():
    gate = build_pod_manifest("p", "ns", "img")
    checks = build_pod_manifest("p", "ns", "img", CHECKS_POD_RESOURCES)

    assert claim_ops.builder_pool(gate) != claim_ops.builder_pool(checks)
    assert claim_ops.builder_pool(gate) == claim_ops.builder_pool(
        build_pod_manifest("other-pod", "other-ns", "img")
    )
    assert claim_ops.builder_pool(gate).startswith("builder-")


class _Transfer:
    def __init__(
        self, result: bytes | None, kms_key_id: str = "", private_endpoint: bool = False
    ) -> None:
        self.objects: dict[str, bytes] = {}
        self.result = result
        self.deleted: list[str] = []
        self.kms_key_id = kms_key_id
        self.private_endpoint = private_endpoint

    def put_file(self, key: str, path: Path) -> None:
        self.objects[key] = path.read_bytes()

    def get(self, key: str) -> bytes | None:
        return self.result if key.endswith("result.tar") else self.objects.get(key)

    def delete(self, *keys: str) -> None:
        self.deleted.extend(keys)

    def url(self, method: str, key: str, seconds: int = 0) -> str:
        return f"https://transfer.example/{method}/{key}"


class _Claims:
    def __init__(self, states: list[ClaimState | None], pod_status: dict | None = None) -> None:
        self.states = states
        self.pod = pod_status
        self.created = []
        self.deleted = []
        self.pools_waited: list[str] = []
        self.missing: Exception | None = None

    async def create(self, request) -> None:
        self.created.append(request)

    async def wait_for_pool(self, namespace, name) -> None:
        self.pools_waited.append(name)
        if self.missing is not None:
            raise self.missing

    async def get(self, namespace, name):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    async def pod_status(self, namespace, name):
        return self.pod

    async def delete(self, namespace, name, *, wait=False):
        self.deleted.append(name)
        return True


def _ops(claims, transfer, **kwargs) -> ClaimPodOps:
    return ClaimPodOps(claims, transfer, tenant="acme", poll_seconds=0, **kwargs)


async def _run(ops: ClaimPodOps, tmp_path: Path):
    await ops.create(build_pod_manifest("job-1", "tenant-acme-sandbox", "img"))
    await ops.copy_in("job-1", "tenant-acme-sandbox", str(tmp_path), "/workspace")
    return await ops.exec_capture("job-1", "tenant-acme-sandbox", "true")


async def test_a_finished_claim_returns_the_result_and_delete_removes_claim_and_objects(tmp_path):
    claims = _Claims([ClaimState(), ClaimState(finished=True, reason="PodSucceeded")])
    transfer = _Transfer(_tar({"exit": b"0\n", "stdout": b"ok"}))
    ops = _ops(claims, transfer)

    assert await _run(ops, tmp_path) == (0, "ok", "")
    request = claims.created[0]
    assert request.warm_pool == claim_ops.builder_pool(build_pod_manifest("job-1", "ns", "img"))
    assert claims.pools_waited == [request.warm_pool]
    assert set(request.env) == {"JOB_URL", "RESULT_URL"}
    assert "tenants/acme/tenant-acme-sandbox/job-1/job.tar" in transfer.objects

    await ops.delete("job-1", "tenant-acme-sandbox")
    assert claims.deleted == ["job-1"]
    assert sorted(transfer.deleted) == [
        "tenants/acme/tenant-acme-sandbox/job-1/job.tar",
        "tenants/acme/tenant-acme-sandbox/job-1/result.tar",
    ]


async def test_a_tenant_key_reaches_the_pod_that_uploads_the_result(tmp_path):
    claims = _Claims([ClaimState(), ClaimState(finished=True, reason="PodSucceeded")])
    transfer = _Transfer(_tar({"exit": b"0\n"}), kms_key_id="arn:aws:kms:r:1:key/k")

    await _run(_ops(claims, transfer), tmp_path)

    assert claims.created[0].env["RESULT_KMS_KEY_ID"] == "arn:aws:kms:r:1:key/k"


async def test_a_pod_verifies_a_private_transfer_endpoint_against_the_platform_ca(tmp_path):
    claims = _Claims([ClaimState(), ClaimState(finished=True, reason="PodSucceeded")])
    transfer = _Transfer(_tar({"exit": b"0\n"}), private_endpoint=True)

    await _run(_ops(claims, transfer), tmp_path)

    assert claims.created[0].env["CURL_CA_BUNDLE"] == LITELLM_CA_FILE


async def test_an_input_directory_the_caller_removes_after_copy_in_still_reaches_the_job(
    tmp_path,
):
    claims = _Claims([ClaimState(), ClaimState(finished=True, reason="PodSucceeded")])
    transfer = _Transfer(_tar({"exit": b"0\n"}))
    ops = _ops(claims, transfer)
    await ops.create(build_pod_manifest("job-1", "tenant-acme-sandbox", "img"))
    credentials = tmp_path / "registry"
    credentials.mkdir()
    (credentials / "auth.json").write_text("{}")

    await ops.copy_in("job-1", "tenant-acme-sandbox", str(credentials), "/run/registry-auth")
    shutil.rmtree(credentials)
    staging = ops._jobs[("tenant-acme-sandbox", "job-1")].staging

    assert (await ops.exec_capture("job-1", "tenant-acme-sandbox", "true"))[0] == 0
    uploaded = io.BytesIO(transfer.objects[next(iter(transfer.objects))])
    with (
        tarfile.open(fileobj=uploaded) as job,
        tarfile.open(fileobj=job.extractfile("inputs/0.tar")) as nested,
    ):
        assert "./auth.json" in nested.getnames()
    assert staging is not None and not staging.exists()


async def test_a_missing_template_fails_before_any_job_is_uploaded(tmp_path):
    claims = _Claims([ClaimState()])
    claims.missing = MissingTemplateError("no sandbox template builder-x")
    transfer = _Transfer(None)

    with pytest.raises(PodEngineError, match="no sandbox template"):
        await _run(_ops(claims, transfer), tmp_path)
    assert transfer.objects == {}
    assert claims.created == []


async def test_a_pod_whose_image_does_not_pull_fails_without_waiting_out_the_timeout(tmp_path):
    waiting = {
        "phase": "Pending",
        "containerStatuses": [{"state": {"waiting": {"reason": "ImagePullBackOff"}}}],
    }
    ops = _ops(_Claims([ClaimState()], waiting), _Transfer(None))

    with pytest.raises(PodEngineError, match="ImagePullBackOff"):
        await _run(ops, tmp_path)


async def test_a_finished_claim_without_a_result_reports_the_claim_reason(tmp_path):
    claims = _Claims([ClaimState(finished=True, reason="PodFailed", message="Pod failed")])
    ops = _ops(claims, _Transfer(None))

    with pytest.raises(PodEngineError, match="wrote no result.*PodFailed"):
        await _run(ops, tmp_path)


async def test_a_pod_that_never_starts_reports_why_it_was_not_scheduled(tmp_path):
    unschedulable = {
        "phase": "Pending",
        "conditions": [
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "0/1 nodes are available: 1 Insufficient cpu.",
            }
        ],
    }
    ops = _ops(_Claims([ClaimState()], unschedulable), _Transfer(None), start_timeout_seconds=0)

    with pytest.raises(PodEngineError, match="did not start.*Unschedulable.*Insufficient cpu"):
        await asyncio.wait_for(_run(ops, tmp_path), timeout=5)


async def test_create_replaces_a_claim_an_earlier_attempt_left(monkeypatch):
    from kubernetes.client.exceptions import ApiException

    calls: list[str] = []
    outcomes = iter([ApiException(status=409), None])

    class _Custom:
        def create_namespaced_custom_object(self, *args):
            calls.append("create")
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome

    claims = SandboxClaims(api_client=object())
    monkeypatch.setattr(claims, "_custom", _Custom)

    async def _delete(namespace, name, *, wait=False):
        calls.append(f"delete {namespace}/{name} wait={wait}")
        return True

    monkeypatch.setattr(claims, "delete", _delete)

    await claims.create(ClaimRequest(name="job-1", namespace="ns", warm_pool="builder"))

    assert calls == ["create", "delete ns/job-1 wait=True", "create"]


async def test_copy_out_extracts_only_inside_the_destination(tmp_path):
    escaping = io.BytesIO()
    with tarfile.open(fileobj=escaping, mode="w") as packed:
        info = tarfile.TarInfo("../outside.txt")
        info.size = 1
        packed.addfile(info, io.BytesIO(b"x"))
    claims = _Claims([ClaimState(finished=True, reason="PodSucceeded")])
    result = _tar({"exit": b"0", "output-0.tar": escaping.getvalue()})
    ops = _ops(claims, _Transfer(result))
    await ops.create(build_pod_manifest("job-1", "ns", "img"))
    await ops.exec_capture("job-1", "ns", "true", outputs=[("/workspace", "/workspace/.list")])

    with pytest.raises(tarfile.OutsideDestinationError):
        await ops.copy_out("job-1", "ns", "/workspace", str(tmp_path / "dest"), "/workspace/.list")
    assert not (tmp_path / "outside.txt").exists()


def test_a_ready_claim_reports_the_pod_address_the_controller_recorded():
    from services.orchestration.sandbox_claims import state_of

    claim = {
        "status": {
            "conditions": [{"type": "Ready", "status": "True", "reason": "DependenciesReady"}],
            "sandbox": {"name": "agent-sandbox-exec-1", "podIPs": ["10.244.0.88"]},
        }
    }

    state = state_of(claim)

    assert state.ready and state.pod_ips == ("10.244.0.88",)
