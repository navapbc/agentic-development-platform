"""PodOps over SandboxClaims: a builder pod runs each job at start, with no exec session.

The gate, checks, scanner, and image verification paths stage their inputs with `copy_in`, run one
script with `exec_capture`, and read declared files back with `copy_out`. Here `copy_in` only
records the directory, and `exec_capture` packs the staged directories and the script into one
job archive in the transfer store, claims a pod from the builder warm pool with presigned URLs
for that archive and for the result, and waits for the controller to report the pod finished.
The pod's `sandbox-job` entrypoint unpacks each directory where `copy_in` named it, runs the
script, and writes its exit code, output, and the files each declared output lists.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from services import process
from services.litellm_ca import LITELLM_CA_FILE
from services.operator_remedy import with_remedy
from services.orchestration.gates.pod_runner import (
    _IMAGE_WAIT_REASONS,
    PodEngineError,
    describe_pod_not_ready,
)
from services.orchestration.sandbox_claims import ClaimRequest, MissingTemplateError, SandboxClaims
from services.orchestration.sandbox_templates import pod_template
from services.orchestration.sandbox_transfer import TransferStore, keys_for

BUILDER_PREFIX = "builder"
JOB_URL_ENV = "JOB_URL"
RESULT_URL_ENV = "RESULT_URL"
RESULT_KMS_KEY_ENV = "RESULT_KMS_KEY_ID"
# curl in the builder pod verifies the transfer store against this bundle.
CURL_CA_BUNDLE_ENV = "CURL_CA_BUNDLE"
START_TIMEOUT_SECONDS = 180.0
POLL_SECONDS = 2.0
RESULT_GRACE_SECONDS = 600
PLATFORM_LABELS = {"app.kubernetes.io/part-of": "agentic-dev-platform"}


def inspect_the_claim(pod: str, namespace: str) -> str:
    return (
        f"Run `kubectl describe sandboxclaim -n {namespace} {pod}` against the gate cluster to "
        "read the claim conditions, then rerun the gate."
    )


def describe_missing_result(pod: str, namespace: str, detail: str) -> str:
    return with_remedy(
        f"The sandbox job {namespace}/{pod} wrote no result ({detail}).",
        "Check that pods in the sandbox namespace can reach the transfer store and that "
        "SANDBOX_TRANSFER_BUCKET names an existing bucket, then rerun the gate. "
        + inspect_the_claim(pod, namespace),
    )


def describe_unfinished(pod: str, namespace: str, seconds: float) -> str:
    return with_remedy(
        f"The sandbox job {namespace}/{pod} did not finish within {int(seconds)}s.",
        inspect_the_claim(pod, namespace),
    )


def builder_pool(manifest: Mapping[str, Any]) -> str:
    """Return the warm pool whose template is the pod the manifest describes."""
    return pod_template(BUILDER_PREFIX, manifest).name


@dataclass
class _Job:
    namespace: str
    pool: str
    inputs: list[tuple[Path, str]] = field(default_factory=list)
    outputs: dict[tuple[str, str], bytes] = field(default_factory=dict)
    keys: tuple[str, ...] = ()
    staging: Path | None = None

    def discard_inputs(self) -> None:
        if self.staging is not None:
            shutil.rmtree(self.staging, ignore_errors=True)
            self.staging = None


def _member(archive: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(time.time())
    archive.addfile(info, io.BytesIO(data))


def stage_input(source: str, directory: Path, index: int) -> Path:
    """Archive a directory to disk, rather than memory, as the job's input `index`.

    A checkout can be larger than the worker should hold at once.
    """
    path = directory / f"{index}.tar"
    with tarfile.open(path, mode="w") as nested:
        nested.add(source, arcname=".")
    return path


def job_archive(
    script: str,
    inputs: Sequence[tuple[Path, str]],
    outputs: Sequence[tuple[str, str]],
    directory: Path,
) -> Path:
    """Write the job archive sandbox-job reads into `directory` and return its path.

    `inputs` pairs each archive `stage_input` wrote with the directory it unpacks into.
    """
    path = directory / "job.tar"
    with tarfile.open(path, mode="w") as archive:
        _member(archive, "run.sh", script.encode(), 0o755)
        listed = "".join(f"{index}\t{dest}\n" for index, (_, dest) in enumerate(inputs))
        _member(archive, "inputs.list", listed.encode())
        for index, (staged, _) in enumerate(inputs):
            archive.add(staged, arcname=f"inputs/{index}.tar")
        declared = "".join(
            f"{index}\t{source}\t{manifest}\n" for index, (source, manifest) in enumerate(outputs)
        )
        _member(archive, "outputs.list", declared.encode())
    return path


@dataclass(frozen=True)
class JobResult:
    exit_code: int
    stdout: str
    stderr: str
    outputs: Mapping[int, bytes]


def parse_result(data: bytes) -> JobResult:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as archive:
        for member in archive.getmembers():
            if member.isfile():
                extracted = archive.extractfile(member)
                if extracted is not None:
                    files[member.name.removeprefix("./")] = extracted.read()
    try:
        code = int(files["exit"].decode().strip())
    except (KeyError, ValueError) as exc:
        raise PodEngineError("the sandbox job result carries no exit code") from exc
    outputs = {
        int(name.removeprefix("output-").removesuffix(".tar")): body
        for name, body in files.items()
        if name.startswith("output-") and name.endswith(".tar")
    }
    return JobResult(
        exit_code=code,
        stdout=files.get("stdout", b"").decode("utf-8", "replace"),
        stderr=files.get("stderr", b"").decode("utf-8", "replace"),
        outputs=outputs,
    )


class ClaimPodOps:
    """PodOps whose pods are claimed from the builder warm pools and run one job each."""

    def __init__(
        self,
        claims: SandboxClaims | None = None,
        transfer: TransferStore | None = None,
        *,
        tenant: str = "",
        start_timeout_seconds: float = START_TIMEOUT_SECONDS,
        run_timeout_seconds: float = process.LONG_COMMAND_TIMEOUT_SECONDS,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._claims = claims or SandboxClaims()
        self._transfer = transfer or TransferStore()
        self._tenant = tenant or os.environ.get("TENANT", "")
        self._start_timeout = start_timeout_seconds
        self._run_timeout = run_timeout_seconds
        self._poll = poll_seconds
        self._jobs: dict[tuple[str, str], _Job] = {}

    async def create(self, manifest: dict) -> None:
        metadata = manifest["metadata"]
        key = (metadata["namespace"], metadata["name"])
        self._jobs[key] = _Job(namespace=metadata["namespace"], pool=builder_pool(manifest))

    async def wait_ready(self, pod: str, namespace: str) -> None:
        self._job(pod, namespace)

    async def copy_in(self, pod: str, namespace: str, source_dir: str, dest_dir: str) -> None:
        """Archive the directory now, so the caller may remove it once this returns."""
        job = self._job(pod, namespace)
        if job.staging is None:
            job.staging = Path(tempfile.mkdtemp(prefix="sandbox-inputs-"))
        staged = await asyncio.to_thread(stage_input, source_dir, job.staging, len(job.inputs))
        job.inputs.append((staged, dest_dir))

    async def exec_capture(
        self, pod: str, namespace: str, script: str, outputs: Sequence[tuple[str, str]] = ()
    ) -> tuple[int, str, str]:
        job = self._job(pod, namespace)
        try:
            await self._claims.wait_for_pool(namespace, job.pool)
        except MissingTemplateError as exc:
            raise PodEngineError(str(exc)) from exc
        keys = keys_for(self._tenant, namespace, pod)
        job.keys = (keys.job, keys.result)
        try:
            with tempfile.TemporaryDirectory(prefix="sandbox-job-") as directory:
                archive = await asyncio.to_thread(
                    job_archive, script, job.inputs, outputs, Path(directory)
                )
                await asyncio.to_thread(self._transfer.put_file, keys.job, archive)
        finally:
            job.discard_inputs()
        lifetime = int(self._start_timeout + self._run_timeout + RESULT_GRACE_SECONDS)
        deadline = datetime.now(UTC) + timedelta(seconds=lifetime)
        await self._claims.create(
            ClaimRequest(
                name=pod,
                namespace=namespace,
                warm_pool=job.pool,
                env={
                    JOB_URL_ENV: self._transfer.url("get_object", keys.job, lifetime),
                    RESULT_URL_ENV: self._transfer.url("put_object", keys.result, lifetime),
                    **(
                        {RESULT_KMS_KEY_ENV: self._transfer.kms_key_id}
                        if self._transfer.kms_key_id
                        else {}
                    ),
                    **(
                        {CURL_CA_BUNDLE_ENV: LITELLM_CA_FILE}
                        if self._transfer.private_endpoint
                        else {}
                    ),
                },
                labels=dict(PLATFORM_LABELS),
                ttl_seconds_after_finished=RESULT_GRACE_SECONDS,
                shutdown_time=deadline,
            )
        )
        await self._wait_finished(pod, namespace)
        data = await asyncio.to_thread(self._transfer.get, keys.result)
        if data is None:
            state = await self._claims.get(namespace, pod)
            detail = f"{state.reason}: {state.message}" if state else "the claim is gone"
            raise PodEngineError(describe_missing_result(pod, namespace, detail))
        result = parse_result(data)
        job.outputs = {outputs[i]: body for i, body in result.outputs.items() if i < len(outputs)}
        return result.exit_code, result.stdout, result.stderr

    async def _wait_finished(self, pod: str, namespace: str) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        running = False
        while True:
            state = await self._claims.get(namespace, pod)
            if state is not None and state.finished:
                return
            if not running:
                status = await self._claims.pod_status(namespace, pod)
                running = bool(status) and status.get("phase") in ("Running", "Succeeded")
                if status:
                    for container in status.get("containerStatuses") or []:
                        waiting = (container.get("state") or {}).get("waiting") or {}
                        if waiting.get("reason") in _IMAGE_WAIT_REASONS:
                            raise PodEngineError(describe_pod_not_ready(status, pod, namespace))
                if not running and loop.time() - started > self._start_timeout:
                    raise PodEngineError(
                        f"the sandbox job pod {namespace}/{pod} did not start within "
                        f"{int(self._start_timeout)}s. "
                        + describe_pod_not_ready(status or {}, pod, namespace)
                    )
            if loop.time() - started > self._start_timeout + self._run_timeout:
                raise PodEngineError(describe_unfinished(pod, namespace, self._run_timeout))
            await asyncio.sleep(self._poll)

    async def copy_out(
        self, pod: str, namespace: str, source_dir: str, dest_dir: str, manifest_path: str
    ) -> None:
        body = self._job(pod, namespace).outputs.get((source_dir, manifest_path))
        if body is None:
            raise PodEngineError(
                f"the sandbox job {pod} declared no output for {manifest_path} in {source_dir}"
            )
        await asyncio.to_thread(_extract, body, dest_dir)

    async def delete(self, pod: str, namespace: str) -> None:
        job = self._jobs.pop((namespace, pod), None)
        if job is not None:
            job.discard_inputs()
        await self._claims.delete(namespace, pod)
        if job is not None and job.keys:
            await asyncio.to_thread(self._transfer.delete, *job.keys)

    def _job(self, pod: str, namespace: str) -> _Job:
        try:
            return self._jobs[(namespace, pod)]
        except KeyError as exc:
            raise PodEngineError(f"no sandbox job was created for {namespace}/{pod}") from exc


def _extract(body: bytes, dest_dir: str) -> None:
    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(body), mode="r") as archive:
        for member in archive.getmembers():
            archive.extract(member, dest_dir, filter="data")


def pod_ops(settings: Any) -> ClaimPodOps:
    """The claim transport for the settings' cluster, tenant, and transfer store."""
    return ClaimPodOps(
        SandboxClaims(in_cluster=settings.openhands_in_cluster),
        TransferStore(settings),
        tenant=settings.tenant,
    )
