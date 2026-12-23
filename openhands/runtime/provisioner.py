"""Per-execution agent-server sandbox provisioning on Kubernetes."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import math
import re
import shlex
import socket
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from openhands.runtime.sandbox_contract import (
    HEALTH_PATH,
    SANDBOX_HOME,
    SANDBOX_TMP,
    SANDBOX_UID,
    SANDBOX_WORKSPACE,
    SERVER_PORT,
    TEMP_ENV,
    server_args,
)
from openhands.runtime.sandbox_tls import (
    CERTIFICATE_ENV,
    KEY_ENV,
    SIDECAR,
    TLS_PORT,
    SandboxAuthority,
    SandboxCertificate,
    sandbox_url,
    service_name,
    trusted_authority,
)
from services import process
from services.litellm_ca import LITELLM_CA_FILE, LITELLM_CA_VOLUME, LITELLM_CA_VOLUME_MOUNT
from services.orchestration.sandbox_claims import ClaimRequest, ClaimState, SandboxClaims
from services.orchestration.sandbox_templates import PodTemplate, pod_template

_NAME_SANITISE = re.compile(r"[^a-z0-9-]+")
_BASE_TAG = "__openhands_base"
# Untracked paths matching these never reach the patch. A pattern excludes only untracked files,
# so an edit to a tracked file under one of them still does.
BUILD_ARTIFACT_EXCLUDES = (
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    "node_modules/",
    "target/",
    "build/",
    "dist/",
    ".venv/",
)
# The eks-cluster module labels its nodes with the pool name and taints the sandbox pool.
NODE_POOL_LABEL = "agentic-dev-platform/node-pool"
SANDBOX_TAINT_KEY = "agentic-dev-platform/sandbox"
PLATFORM_LABEL = "app.kubernetes.io/part-of"
PLATFORM_LABEL_VALUE = "agentic-dev-platform"
PLATFORM_LABEL_SELECTOR = f"{PLATFORM_LABEL}={PLATFORM_LABEL_VALUE}"
EXECUTION_LABEL = "agentic-dev-platform/execution-id"
SANDBOX_READY_TIMEOUT_SECONDS = 600.0
AGENT_SERVER = "agent-server"
SIDECAR_UID = 65532
PATCH_EXTRACTION_TIMEOUT_SECONDS = process.MEDIUM_COMMAND_TIMEOUT_SECONDS
# Covers the phases with no bound of their own in the deadline: the copy-in, which has no timeout,
# the port-forward wait, and the overrun of the soft wall-clock cap, which stops the conversation
# only after its current model call and tool call finish.
SANDBOX_DEADLINE_BUFFER_SECONDS = 900
AGENT_TEMPLATE_PREFIX = "agent"
COPY_IN_TIMEOUT_SECONDS = process.MEDIUM_COMMAND_TIMEOUT_SECONDS


class SandboxExecError(RuntimeError):
    """Raised when the copy-in or the patch extraction fails in the sandbox."""


@dataclass(frozen=True)
class WorkspaceBinding:
    mount_path: str = SANDBOX_WORKSPACE


@dataclass(frozen=True)
class SandboxSpec:
    execution_id: str
    image: str
    runtime_class: str = ""
    namespace: str = "agent-sandbox"
    server_port: int = SERVER_PORT
    litellm_base_url: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    workspace: WorkspaceBinding | None = None
    session_api_key: str = ""
    node_pool: str = ""
    max_wall_clock_seconds: float = 1800.0
    tls_sidecar_image: str = ""


@dataclass(frozen=True)
class SandboxHandle:
    name: str
    namespace: str
    base_url: str
    session_api_key: str = ""


def pod_name_for(execution_id: str) -> str:
    slug = _NAME_SANITISE.sub("-", execution_id.lower()).strip("-")
    return f"agent-sandbox-{slug or 'exec'}"[:63].rstrip("-")


def active_deadline_seconds(
    max_wall_clock_seconds: float, ready_timeout_seconds: float = SANDBOX_READY_TIMEOUT_SECONDS
) -> int:
    """Bound a sandbox pod's life, counted from pod start, by the sum of its phases' limits."""
    bounded = ready_timeout_seconds + max_wall_clock_seconds + PATCH_EXTRACTION_TIMEOUT_SECONDS
    return math.ceil(bounded) + SANDBOX_DEADLINE_BUFFER_SECONDS


def _workspace_volume(binding: WorkspaceBinding) -> tuple[dict, dict]:
    mount = {"name": "agent-workspace", "mountPath": binding.mount_path}
    volume = {"name": "agent-workspace", "emptyDir": {}}
    return volume, mount


def node_pool_scheduling(node_pool: str) -> dict:
    """Return the pod spec fields that place a pod on the tainted node pool, or none without one."""
    if not node_pool:
        return {}
    return {
        "nodeSelector": {NODE_POOL_LABEL: node_pool},
        "tolerations": [{"key": SANDBOX_TAINT_KEY, "operator": "Exists", "effect": "NoSchedule"}],
    }


def _tls_sidecar(spec: SandboxSpec) -> dict:
    return {
        "name": SIDECAR,
        "image": spec.tls_sidecar_image,
        "args": [
            "proxy",
            "-listen",
            f":{TLS_PORT}",
            "-upstream",
            f"http://127.0.0.1:{spec.server_port}",
            "-cert-env",
            CERTIFICATE_ENV,
            "-key-env",
            KEY_ENV,
        ],
        "ports": [{"name": "https", "containerPort": TLS_PORT}],
        "resources": {
            "requests": {"cpu": "50m", "memory": "32Mi"},
            "limits": {"cpu": "500m", "memory": "128Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": SIDECAR_UID,
            "runAsGroup": SIDECAR_UID,
            "capabilities": {"drop": ["ALL"]},
        },
        "readinessProbe": {
            "tcpSocket": {"port": TLS_PORT},
            "periodSeconds": 2,
            "failureThreshold": 60,
        },
    }


def build_pod_manifest(spec: SandboxSpec) -> dict:
    """Return the sandbox pod the spec's image, runtime, and placement describe.

    The pod holds nothing of a single run, so one template serves every run of the image. The
    run's session key, model endpoint, environment, TLS certificate, execution label, and deadline
    reach the pod through its claim. The agent server binds loopback only, and the TLS sidecar
    is the pod's one listening port.
    """
    if not spec.tls_sidecar_image:
        raise ValueError(
            "SANDBOX_TLS_SIDECAR_IMAGE is empty, so the sandbox pod would serve the agent server "
            "without TLS. Set it to the tls-sidecar image pinned by its digest."
        )
    labels = {
        "app": "openhands-sandbox",
        PLATFORM_LABEL: PLATFORM_LABEL_VALUE,
        **dict(spec.labels),
    }
    workspace = spec.workspace or WorkspaceBinding()
    env = [
        {"name": "HOME", "value": SANDBOX_HOME},
        {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
        *({"name": key, "value": value} for key, value in TEMP_ENV.items()),
        {"name": "WORKSPACE_BASE", "value": workspace.mount_path},
        {"name": "SSL_VERIFY", "value": LITELLM_CA_FILE},
    ]
    volume, workspace_mount = _workspace_volume(workspace)
    container = {
        "name": AGENT_SERVER,
        "image": spec.image,
        "args": server_args(spec.server_port),
        "workingDir": workspace.mount_path,
        "env": env,
        "resources": {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"cpu": "2", "memory": "4Gi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": SANDBOX_UID,
            "runAsGroup": SANDBOX_UID,
            "capabilities": {"drop": ["ALL"]},
        },
        "readinessProbe": {
            "exec": {
                "command": [
                    "curl",
                    "-fsS",
                    "-o",
                    "/dev/null",
                    f"http://127.0.0.1:{spec.server_port}{HEALTH_PATH}",
                ]
            },
            "initialDelaySeconds": 2,
            "periodSeconds": 2,
            "timeoutSeconds": 3,
            "failureThreshold": 60,
        },
        "volumeMounts": [
            {"name": "agent-home", "mountPath": SANDBOX_HOME},
            {"name": "agent-tmp", "mountPath": SANDBOX_TMP},
            dict(LITELLM_CA_VOLUME_MOUNT),
            workspace_mount,
        ],
    }
    spec_body: dict = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [container, _tls_sidecar(spec)],
        "volumes": [
            {"name": "agent-home", "emptyDir": {}},
            {"name": "agent-tmp", "emptyDir": {}},
            deepcopy(LITELLM_CA_VOLUME),
            volume,
        ],
        **node_pool_scheduling(spec.node_pool),
    }
    if spec.runtime_class:
        spec_body["runtimeClassName"] = spec.runtime_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name_for(spec.execution_id),
            "namespace": spec.namespace,
            "labels": labels,
        },
        "spec": spec_body,
    }


def sandbox_template(spec: SandboxSpec) -> PodTemplate:
    return pod_template(AGENT_TEMPLATE_PREFIX, build_pod_manifest(spec), service=True)


def shutdown_time(
    spec: SandboxSpec, now: datetime, ready_timeout_seconds: float = SANDBOX_READY_TIMEOUT_SECONDS
) -> datetime:
    deadline = active_deadline_seconds(spec.max_wall_clock_seconds, ready_timeout_seconds)
    return now + timedelta(seconds=deadline)


def claim_request(
    spec: SandboxSpec,
    certificate: SandboxCertificate,
    *,
    now: datetime,
    ready_timeout_seconds: float = SANDBOX_READY_TIMEOUT_SECONDS,
) -> ClaimRequest:
    """Return the claim that starts the spec's sandbox with the run's own settings.

    The certificate and its key go to the TLS sidecar alone, and the run's settings to the agent
    server alone.
    """
    env = {"LLM_BASE_URL": spec.litellm_base_url, **dict(spec.env)}
    # The agent server requires the session key on every call once it is set.
    if spec.session_api_key:
        env["SESSION_API_KEY"] = spec.session_api_key
    return ClaimRequest(
        name=pod_name_for(spec.execution_id),
        namespace=spec.namespace,
        warm_pool=sandbox_template(spec).name,
        container_env={AGENT_SERVER: env, SIDECAR: certificate.sidecar_env()},
        labels={PLATFORM_LABEL: PLATFORM_LABEL_VALUE, EXECUTION_LABEL: spec.execution_id},
        shutdown_time=shutdown_time(spec, now, ready_timeout_seconds),
    )


@runtime_checkable
class SandboxProvisioner(Protocol):
    async def provision(self, spec: SandboxSpec) -> SandboxHandle: ...

    async def teardown(self, handle: SandboxHandle) -> None: ...

    async def copy_in(self, handle: SandboxHandle, source_dir: str, dest_dir: str) -> None: ...

    async def extract_patch(self, handle: SandboxHandle, project_dir: str) -> str: ...


async def _discard(provisioner: SandboxProvisioner, handle: SandboxHandle) -> None:
    """Tear down a sandbox whose provisioning failed without masking the provisioning error.

    The caller receives no handle from a failed provision, so it cannot tear the pod down itself.
    """
    with contextlib.suppress(Exception):
        await provisioner.teardown(handle)


@dataclass(frozen=True)
class SandboxPod:
    name: str
    namespace: str
    execution_id: str
    uid: str = ""


class KubernetesSandboxPods:
    """List and delete the platform-labelled sandbox claims of a namespace, and their pods."""

    def __init__(self, *, in_cluster: bool = True, claims: SandboxClaims | None = None) -> None:
        self._claims = claims or SandboxClaims(in_cluster=in_cluster)

    async def list_platform_pods(self, namespace: str) -> list[SandboxPod]:
        return [
            SandboxPod(
                name=claim.name,
                namespace=namespace,
                execution_id=claim.labels.get(EXECUTION_LABEL, ""),
                uid=claim.uid,
            )
            for claim in await self._claims.list(namespace, PLATFORM_LABEL_SELECTOR)
        ]

    async def delete_pod(self, pod: SandboxPod) -> bool:
        """Delete the listed claim, returning False when it is gone or its name now holds another.

        The uid precondition keeps a claim created under the same name after the listing, which
        the provisioner does when it replaces a conflicting claim, from being deleted in its place.
        """
        return await self._claims.delete(pod.namespace, pod.name, uid=pod.uid)


def _ready_service(state: ClaimState | None) -> str:
    if state is None or not state.ready:
        return ""
    return state.service_fqdn


class KubernetesSandboxProvisioner:
    """Start each sandbox by claiming it from its image's warm pool, and reach it over TLS.

    The sandbox's TLS sidecar serves a certificate for the claim's service name from this
    process's sandbox CA, which the SDK clients verify before they send the session key.
    """

    def __init__(
        self,
        *,
        in_cluster: bool = True,
        ready_timeout_seconds: float = 120.0,
        poll_interval_seconds: float = 1.0,
        claims: SandboxClaims | None = None,
        authority: Callable[[str], SandboxAuthority] = trusted_authority,
    ) -> None:
        self._claims = claims or SandboxClaims(in_cluster=in_cluster)
        self._ready_timeout = ready_timeout_seconds
        self._poll_interval = poll_interval_seconds
        self._authority = authority

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        now = datetime.now(UTC)
        name = pod_name_for(spec.execution_id)
        certificate = self._authority(spec.namespace).issue(
            name, shutdown_time(spec, now, self._ready_timeout)
        )
        request = claim_request(
            spec, certificate, now=now, ready_timeout_seconds=self._ready_timeout
        )
        await self._claims.wait_for_pool(spec.namespace, request.warm_pool)
        pending = SandboxHandle(name=request.name, namespace=spec.namespace, base_url="")
        # The claim name comes from the execution id, so a claim already holding it belongs to an
        # earlier attempt of this stage, which create replaces.
        await self._claims.create(request)
        try:
            await self._wait_ready(request.name, spec.namespace)
        except BaseException:
            await _discard(self, pending)
            raise
        return SandboxHandle(
            name=request.name,
            namespace=spec.namespace,
            base_url=sandbox_url(request.name, spec.namespace),
            session_api_key=spec.session_api_key,
        )

    async def _wait_ready(self, name: str, namespace: str) -> None:
        deadline = asyncio.get_running_loop().time() + self._ready_timeout
        while True:
            state = await self._claims.get(namespace, name)
            if state is not None and state.finished:
                raise RuntimeError(
                    f"sandbox {name} finished before it became ready: {state.reason} "
                    f"{state.message}".strip()
                )
            service = _ready_service(state)
            if service:
                if service != service_name(name, namespace):
                    raise RuntimeError(
                        f"sandbox {name} reports service {service}, not the "
                        f"{service_name(name, namespace)} its certificate names"
                    )
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"sandbox {name} not ready within {self._ready_timeout}s")
            await asyncio.sleep(self._poll_interval)

    async def teardown(self, handle: SandboxHandle) -> None:
        await self._claims.delete(
            handle.namespace, handle.name, wait=True, timeout=self._ready_timeout
        )

    def _workspace(self, handle: SandboxHandle, working_dir: str) -> Any:
        from openhands.sdk.workspace.remote.async_remote_workspace import AsyncRemoteWorkspace

        return AsyncRemoteWorkspace(
            host=handle.base_url, api_key=handle.session_api_key or None, working_dir=working_dir
        )

    async def copy_in(self, handle: SandboxHandle, source_dir: str, dest_dir: str) -> None:
        remote = f"{SANDBOX_TMP}/copy-in-{uuid.uuid4().hex}.tar"
        with tempfile.TemporaryDirectory(prefix="sandbox-copy-in-") as directory:
            archive = Path(directory) / "copy-in.tar"
            await asyncio.to_thread(_pack, source_dir, archive)
            async with self._workspace(handle, SANDBOX_HOME) as workspace:
                uploaded = await workspace.file_upload(archive, remote)
                if not uploaded.success:
                    raise SandboxExecError(uploaded.error or "copy_in upload failed")
                result = await workspace.execute_command(
                    _copy_in_script(remote, dest_dir), timeout=COPY_IN_TIMEOUT_SECONDS
                )
        if result.exit_code or result.timeout_occurred:
            raise SandboxExecError(result.stderr.strip() or "copy_in failed")

    async def extract_patch(self, handle: SandboxHandle, project_dir: str) -> str:
        remote = f"{SANDBOX_TMP}/patch-{uuid.uuid4().hex}.diff"
        with tempfile.TemporaryDirectory(prefix="sandbox-patch-") as directory:
            local = Path(directory) / "patch.diff"
            async with self._workspace(handle, project_dir) as workspace:
                result = await workspace.execute_command(
                    _patch_script(project_dir, remote), timeout=PATCH_EXTRACTION_TIMEOUT_SECONDS
                )
                if result.exit_code or result.timeout_occurred:
                    raise SandboxExecError(result.stderr.strip() or "extract_patch failed")
                downloaded = await workspace.file_download(remote, local)
                if not downloaded.success:
                    raise SandboxExecError(downloaded.error or "extract_patch download failed")
            return local.read_text(encoding="utf-8")


def _pack(source_dir: str, archive: Path) -> None:
    with tarfile.open(archive, "w") as packed:
        packed.add(source_dir, arcname=".")


def _copy_in_script(archive: str, dest_dir: str) -> str:
    # The base tag has to name the tree as copied in, not the checkout's HEAD. A reused repair
    # workspace arrives dirty with an earlier attempt's edits, and tagging HEAD would put those
    # edits inside the extracted patch, which then fails to apply back onto the workspace that
    # already contains them.
    # Signing and hooks are disabled because the copied-in .git carries the project's own
    # configuration, and neither a signing key nor a hook toolchain exists in the sandbox.
    quoted_dest = shlex.quote(dest_dir)
    quoted_archive = shlex.quote(archive)
    return (
        f"mkdir -p {quoted_dest} && "
        f"tar xmf {quoted_archive} --no-overwrite-dir --no-same-owner -C {quoted_dest} && "
        f"rm -f {quoted_archive} && "
        f"cd {quoted_dest} && "
        f'git config user.email "openhands@all-hands.dev" && '
        f'git config user.name "openhands" && '
        f"git add -A && "
        f"git -c commit.gpgsign=false commit --no-verify -q --allow-empty "
        f'-m "openhands base" && '
        f"git tag -f {_BASE_TAG} HEAD"
    )


def _patch_script(project_dir: str, output: str) -> str:
    quoted_output = shlex.quote(output)
    return (
        f"cd {shlex.quote(project_dir)} && excludes=$(mktemp) && "
        f"printf '%s\\n' {' '.join(shlex.quote(p) for p in BUILD_ARTIFACT_EXCLUDES)} "
        f'> "$excludes" && git -c core.excludesFile="$excludes" add -A && '
        f"(git diff --cached --binary {_BASE_TAG} > {quoted_output} 2>/dev/null || "
        f"git diff --cached --binary > {quoted_output})"
    )


class FakeSandboxProvisioner:
    def __init__(self, *, base_url: str = "http://fake-sandbox:8000", patch: str = "") -> None:
        self._base_url = base_url
        self._patch = patch
        self.provisioned: list[SandboxHandle] = []
        self.torn_down: list[SandboxHandle] = []
        self.specs: list[SandboxSpec] = []
        self.copied_in: list[tuple[str, str, str]] = []
        self.patched: list[tuple[str, str]] = []

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        handle = SandboxHandle(
            name=pod_name_for(spec.execution_id),
            namespace=spec.namespace,
            base_url=self._base_url,
            session_api_key=spec.session_api_key,
        )
        self.specs.append(spec)
        self.provisioned.append(handle)
        return handle

    async def teardown(self, handle: SandboxHandle) -> None:
        self.torn_down.append(handle)

    async def copy_in(self, handle: SandboxHandle, source_dir: str, dest_dir: str) -> None:
        self.copied_in.append((handle.name, source_dir, dest_dir))

    async def extract_patch(self, handle: SandboxHandle, project_dir: str) -> str:
        self.patched.append((handle.name, project_dir))
        return self._patch


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_ready(port: int, path: str = HEALTH_PATH) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", path)
        connection.getresponse()
        return True
    except http.client.HTTPException, OSError:
        return False
    finally:
        connection.close()


class PortForwardSandboxProvisioner:
    """Expose an inner provisioner's sandbox over a local kubectl port-forward.

    The Kubernetes provisioner returns a base URL on the sandbox's service name, which resolves
    only inside the cluster. A host-run driver (a laptop against Docker Desktop Kubernetes)
    reaches the agent server's loopback port through a `kubectl port-forward`, which tunnels
    through the API server's TLS connection, and a `127.0.0.1` base URL instead.
    """

    def __init__(
        self,
        inner: SandboxProvisioner | None = None,
        *,
        kubectl: str = "kubectl",
        ready_timeout_seconds: float = 120.0,
    ) -> None:
        self._inner = inner or KubernetesSandboxProvisioner(in_cluster=False)
        self._kubectl = kubectl
        self._ready_timeout = ready_timeout_seconds
        self._forwards: dict[str, process.Popen] = {}

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        handle = await self._inner.provision(spec)
        try:
            local_port = _free_port()
            proc = await asyncio.to_thread(
                process.Popen,
                [
                    self._kubectl,
                    "port-forward",
                    "-n",
                    handle.namespace,
                    f"pod/{handle.name}",
                    f"{local_port}:{spec.server_port}",
                ],
                stdout=process.DEVNULL,
                stderr=process.DEVNULL,
            )
            self._forwards[handle.name] = proc
            await self._wait_forward(local_port, proc)
        except BaseException:
            await _discard(self, handle)
            raise
        return SandboxHandle(
            name=handle.name,
            namespace=handle.namespace,
            base_url=f"http://127.0.0.1:{local_port}",
            session_api_key=handle.session_api_key,
        )

    async def _wait_forward(self, port: int, proc: process.Popen) -> None:
        deadline = asyncio.get_running_loop().time() + self._ready_timeout
        while True:
            if proc.poll() is not None:
                raise RuntimeError("kubectl port-forward exited before becoming ready")
            if await asyncio.to_thread(_http_ready, port):
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"port-forward to 127.0.0.1:{port} not ready in time")
            await asyncio.sleep(0.25)

    async def teardown(self, handle: SandboxHandle) -> None:
        proc = self._forwards.pop(handle.name, None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5)
            except process.TimeoutExpired:
                proc.kill()
        await self._inner.teardown(handle)

    async def copy_in(self, handle: SandboxHandle, source_dir: str, dest_dir: str) -> None:
        await self._inner.copy_in(handle, source_dir, dest_dir)

    async def extract_patch(self, handle: SandboxHandle, project_dir: str) -> str:
        return await self._inner.extract_patch(handle, project_dir)
