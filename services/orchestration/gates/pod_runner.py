"""Run an external gate as an ephemeral build-and-run pod, no registry required.

The gate tool executes inside one throwaway pod started from a public buildah base image.
The pod builds the tool's own Dockerfile into its local image store (or uses a published image
when one is named), then runs it against the checkout under review with the tool source and the
checkout bind-mounted, writing its findings JSON to a file the runner reads back. The built image
never leaves the pod, so nothing is pushed to a registry, and the same path runs in Docker Desktop
Kubernetes and on EKS. Model calls route through the in-cluster LiteLLM gateway.

The run's model key reaches the pod as a file of its own job at MODEL_KEY_MOUNT, which is deleted
with the pod, and the script hands it to the engine. Neither the pod's spec nor the script carries
the key.
"""

from __future__ import annotations

import json
import re
import shlex
import tempfile
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from openhands.runtime.provisioner import node_pool_scheduling

from services.integration.image_resolution import recorded
from services.litellm_ca import (
    LITELLM_CA_MOUNT,
    LITELLM_CA_VOLUME,
    LITELLM_CA_VOLUME_MOUNT,
    REGISTRY_TRUST,
)
from services.operator_remedy import with_remedy
from services.orchestration.gates import image_admission
from services.orchestration.gates import registry_auth as registry_auth_script
from services.orchestration.gates.change_diff import CHANGES_ENV, CHANGES_FILE
from services.orchestration.gates.dockerfile_images import base_images, dockerfile_for

_NAME_SANITISE = re.compile(r"[^a-z0-9-]+")

_ENGINE_MOUNT = "/engine"
_WORKSPACE_MOUNT = "/workspace"
_OUTPUT_PATH = "/workspace/.gate-engine-out.json"
_CHANGES_MOUNT = "/gate-changes"
_BUILD_TAG = "gate-tool"
_HOST_GATEWAY_ALIAS = "host.docker.internal"
MODEL_KEY_MOUNT = "/run/gate-model-key"
MODEL_KEY_FILE = "key"
MODEL_KEY_ENVS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")

DEFAULT_BUILDER_IMAGE = (
    "quay.io/buildah/stable:v1.43.5"
    "@sha256:7c2b605262748ace2c5c57c5550942d0adad57aec82ede3070927722306c0ffb"
)
DEFAULT_NAMESPACE = "agent-sandbox"


class PodEngineError(RuntimeError):
    """The build-and-run pod failed to produce a parseable findings document."""


def _tail(text: str, limit: int = 2000) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return "...(truncated)... " + stripped[-limit:]


@dataclass(frozen=True)
class PodEngineSpec:
    name: str
    execution_id: str
    checkout_dir: str
    entrypoint: str
    base_ref: str
    source_path: str = ""
    image: str = ""
    tls_verify: bool = True
    env: Mapping[str, str] = field(default_factory=dict)
    changes_dir: str = ""
    model_key: str = field(default="", repr=False)


def pod_name_for(name: str, execution_id: str, prefix: str = "gate-engine") -> str:
    slug = _NAME_SANITISE.sub("-", f"{name}-{execution_id}".lower()).strip("-")
    return f"{prefix}-{slug or 'run'}"[:63].rstrip("-")


DEFAULT_POD_RESOURCES: dict[str, dict[str, str]] = {
    "requests": {"cpu": "500m", "memory": "1Gi"},
    "limits": {"cpu": "2", "memory": "4Gi"},
}

# A project's test suite runs under the same wall-clock assertions its authors wrote on a developer
# machine. Helpers such as testing-library's waitFor budget a fixed 1000ms that no jest flag
# overrides, so a CPU-starved pod fails tests that are not defective. Two CPUs reproduces those
# failures and six clears them.
CHECKS_POD_RESOURCES: dict[str, dict[str, str]] = {
    "requests": {"cpu": "2", "memory": "2Gi"},
    "limits": {"cpu": "6", "memory": "8Gi"},
}


# buildah unpacks layers and starts its chroot containers in a nested user namespace, which the
# RuntimeDefault seccomp profile permits only with CAP_SYS_ADMIN. hostUsers false maps the pod's
# root and its capabilities to an unprivileged host UID range.
BUILDER_SECURITY_CONTEXT: dict[str, Any] = {
    "runAsUser": 0,
    "allowPrivilegeEscalation": False,
    "seccompProfile": {"type": "RuntimeDefault"},
    "capabilities": {"add": ["SYS_ADMIN"]},
}


def build_pod_manifest(
    pod: str,
    namespace: str,
    builder_image: str,
    resources: dict[str, dict[str, str]] | None = None,
    node_pool: str = "",
    service_account: str = "",
) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod,
            "namespace": namespace,
            "labels": {
                "app": "gate-engine",
                "app.kubernetes.io/part-of": "agentic-dev-platform",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "hostUsers": False,
            **({"serviceAccountName": service_account} if service_account else {}),
            "containers": [
                {
                    "name": "builder",
                    "image": builder_image,
                    "command": ["sandbox-job"],
                    "env": [
                        {"name": "STORAGE_DRIVER", "value": "vfs"},
                        {"name": "BUILDAH_ISOLATION", "value": "chroot"},
                    ],
                    "securityContext": deepcopy(BUILDER_SECURITY_CONTEXT),
                    "resources": deepcopy(resources or DEFAULT_POD_RESOURCES),
                    "volumeMounts": [dict(LITELLM_CA_VOLUME_MOUNT)],
                }
            ],
            "volumes": [deepcopy(LITELLM_CA_VOLUME)],
            **node_pool_scheduling(node_pool),
        },
    }


_IMAGE_WAIT_REASONS = frozenset({"ErrImagePull", "ImagePullBackOff", "InvalidImageName"})


def _inspect_the_pod(pod: str, namespace: str) -> str:
    return (
        f"Run `kubectl describe pod -n {namespace} {pod}` against the gate cluster to read the "
        "pod events, then rerun the gate."
    )


def describe_pod_not_ready(status: Mapping[str, Any], pod: str, namespace: str) -> str:
    """Explain why a pod has not become Ready, from its phase, conditions, and container state.

    `kubectl wait` reports only that the condition was not met, so an unschedulable pod and a pod
    whose image will not pull are indistinguishable from its output alone.
    """
    phase = str(status.get("phase") or "unknown")
    for condition in status.get("conditions") or []:
        if condition.get("type") != "PodScheduled" or condition.get("status") == "True":
            continue
        reason = str(condition.get("reason") or "Unschedulable").strip()
        message = str(condition.get("message") or "").strip().rstrip(".")
        scheduler = f" The scheduler reported {message}." if message else ""
        return with_remedy(
            f"The pod is {phase} and the scheduler has not placed it, reason {reason}.{scheduler}",
            "Give the cluster node more CPU or memory, then rerun the gate. Lowering the pod "
            "requests instead means changing the DEFAULT_POD_RESOURCES and CHECKS_POD_RESOURCES "
            "constants, which needs a new build.",
        )
    for container in status.get("containerStatuses") or []:
        waiting = (container.get("state") or {}).get("waiting") or {}
        reason = str(waiting.get("reason") or "").strip()
        if not reason:
            continue
        message = str(waiting.get("message") or "").strip().rstrip(".")
        kubelet = f" The kubelet reported {message}." if message else ""
        remedy = (
            "Check that GATE_ENGINE_BUILDER_IMAGE names an image the cluster can pull, and that "
            "the cluster can reach the registry, then rerun the gate."
            if reason in _IMAGE_WAIT_REASONS
            else _inspect_the_pod(pod, namespace)
        )
        return with_remedy(
            f"The pod is {phase} and its container is waiting, reason {reason}.{kubelet}", remedy
        )
    return with_remedy(
        f"The pod is {phase} and no scheduling or container condition explains it.",
        _inspect_the_pod(pod, namespace),
    )


# The engine is a third-party tool that verifies TLS with its own runtime's trust, so it gets the
# platform CA beside the builder's system roots. Node adds NODE_EXTRA_CA_CERTS to its roots, and
# Python reads the layered bundle from SSL_CERT_FILE or REQUESTS_CA_BUNDLE.
_ENGINE_TRUST_DIR = "/engine-trust"
_ENGINE_TRUST = (
    'trust=""\n'
    f"ca={LITELLM_CA_MOUNT}/ca.pem\n"
    'if [ -f "$ca" ]; then\n'
    f"  mkdir -p {_ENGINE_TRUST_DIR}\n"
    "  for roots in /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt; do\n"
    '    [ -f "$roots" ] && break\n'
    "  done\n"
    f'  cat "$roots" "$ca" > {_ENGINE_TRUST_DIR}/bundle.pem\n'
    f'  cp "$ca" {_ENGINE_TRUST_DIR}/ca.pem\n'
    f'  trust="-v {_ENGINE_TRUST_DIR}:{LITELLM_CA_MOUNT}:ro '
    f"-e NODE_EXTRA_CA_CERTS={LITELLM_CA_MOUNT}/ca.pem "
    f"-e SSL_CERT_FILE={LITELLM_CA_MOUNT}/bundle.pem "
    f'-e REQUESTS_CA_BUNDLE={LITELLM_CA_MOUNT}/bundle.pem"\n'
    "fi\n"
)


def _run_script(
    spec: PodEngineSpec,
    registry: registry_auth_script.RegistrySetup = registry_auth_script.NO_REGISTRY,
) -> str:
    """The build-and-run script executed inside the pod.

    Builds the tool image from the copied source when no published image is named, mounts the tool
    source and the checkout into the run, executes the entrypoint against the base ref, and writes
    the findings JSON to a file the runner reads back. Exit status is the entrypoint's, and the
    engines treat 0 and 1 as success (findings or none) and any other code as a failure.
    """
    env = dict(spec.env)
    changes_mount = ""
    changes_readable = ""
    if spec.changes_dir:
        env[CHANGES_ENV] = f"{_CHANGES_MOUNT}/{CHANGES_FILE}"
        changes_mount = f"-v {_CHANGES_MOUNT}:{_CHANGES_MOUNT}:ro "
        changes_readable = f"chmod -R a+rX {_CHANGES_MOUNT}\n"
    env_flags = " ".join(
        f"-e {shlex.quote(f'{key}={value}')}" for key, value in sorted(env.items())
    )
    read_key = ""
    if spec.model_key:
        read_key = f"model_key=$(cat {shlex.quote(f'{MODEL_KEY_MOUNT}/{MODEL_KEY_FILE}')})\n"
        env_flags = " ".join(
            [env_flags, *(f'-e "{name}=$model_key"' for name in MODEL_KEY_ENVS)]
        ).strip()
    ownership_flags = (
        "-e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0=*"
    )
    entrypoint = f"{_ENGINE_MOUNT}/{spec.entrypoint.lstrip('/')}"
    invoke = (
        f"bash {shlex.quote(entrypoint)} "
        f"--against {shlex.quote(spec.base_ref)} "
        f"--json-out {shlex.quote(_OUTPUT_PATH)}"
    )
    # The agent's change is the uncommitted working tree in the copied checkout, so commit it as a
    # snapshot before the review. The engine reviews `git diff <base_ref> HEAD`, which sees the
    # change only once it is a commit on top of the base ref. Runs as root because the checkout is
    # copied in root-owned while the engine image runs as a non-root user.
    snapshot = (
        f"cd {_WORKSPACE_MOUNT} && git add -A && "
        "git -c user.email=gate@agentic.local -c user.name=gate "
        "commit -q -m gate-review-snapshot 2>/dev/null || true"
    )
    if spec.image:
        acquire = f"img={shlex.quote(spec.image)}"
    else:
        acquire = (
            f"buildah bud {registry.build_flags()}-t {_BUILD_TAG} {shlex.quote(_ENGINE_MOUNT)} >&2 "
            f"&& img={_BUILD_TAG}"
        )
    # TLS verification is only relevant to the registry pull in image mode. The build path never
    # touches a registry.
    tls_flag = "--tls-verify=false " if spec.image and not spec.tls_verify else ""
    # An image-mode engine carries its harness at the engine path, which a mount would hide.
    engine_mount = f"-v {_ENGINE_MOUNT}:{_ENGINE_MOUNT} " if spec.source_path else ""
    return (
        "set -e\n"
        f"{read_key}"
        f"{_ENGINE_TRUST}"
        f"{REGISTRY_TRUST}"
        f"{registry.before_pull()}"
        f"{acquire}\n"
        'hostflag=""\n'
        f"gw=$(getent hosts {_HOST_GATEWAY_ALIAS} 2>/dev/null | awk '{{print $1}}' | head -1)\n"
        f'if [ -n "$gw" ]; then hostflag="--add-host {_HOST_GATEWAY_ALIAS}:$gw"; fi\n'
        f'ctr=$(buildah from {tls_flag}$hostflag "$img")\n'
        f"{registry.after_pull()}"
        # The checkout is copied in as root, but the engine image runs as a non-root user, so make
        # the mount directory writable for the engine to create its --json-out file.
        f"chmod 0777 {shlex.quote(_WORKSPACE_MOUNT)}\n"
        # The change file keeps the owner-only mode of the worker's temporary directory.
        f"{changes_readable}"
        "set +e\n"
        f"buildah run --user root -v {_WORKSPACE_MOUNT}:{_WORKSPACE_MOUNT} {ownership_flags} "
        f'"$ctr" -- sh -c {shlex.quote(snapshot)} >&2\n'
        f"buildah run --net host {engine_mount}{changes_mount}$trust "
        f"-v {_WORKSPACE_MOUNT}:{_WORKSPACE_MOUNT} {ownership_flags} {env_flags} "
        f'"$ctr" -- {invoke} >&2\n'
        "rc=$?\n"
        f'if [ $rc -ne 0 ] && [ $rc -ne 1 ]; then echo "engine exited $rc" >&2; exit $rc; fi\n'
        f"cat {shlex.quote(_OUTPUT_PATH)}\n"
    )


@runtime_checkable
class PodOps(Protocol):
    async def create(self, manifest: dict) -> None: ...

    async def wait_ready(self, pod: str, namespace: str) -> None: ...

    async def copy_in(self, pod: str, namespace: str, source_dir: str, dest_dir: str) -> None: ...

    async def copy_out(
        self, pod: str, namespace: str, source_dir: str, dest_dir: str, manifest_path: str
    ) -> None: ...

    async def exec_capture(
        self, pod: str, namespace: str, script: str, outputs: Sequence[tuple[str, str]] = ()
    ) -> tuple[int, str, str]: ...

    async def delete(self, pod: str, namespace: str) -> None: ...


class PodEngineRunner:
    def __init__(
        self,
        ops: PodOps,
        *,
        namespace: str = DEFAULT_NAMESPACE,
        builder_image: str = DEFAULT_BUILDER_IMAGE,
        node_pool: str = "",
    ) -> None:
        self._ops = ops
        self._namespace = namespace
        self._builder_image = builder_image
        self._node_pool = node_pool

    async def run_engine(self, spec: PodEngineSpec) -> dict[str, Any]:
        pod = pod_name_for(spec.name, spec.execution_id)
        builder_image = recorded(self._builder_image)
        spec = replace(spec, image=recorded(spec.image))
        manifest = build_pod_manifest(
            pod,
            self._namespace,
            builder_image,
            node_pool=self._node_pool,
            service_account=image_admission.pod_service_account(),
        )
        build_images = (
            base_images(dockerfile_for(Path(spec.source_path)))
            if spec.source_path and not spec.image
            else []
        )
        await self._ops.create(manifest)
        try:
            await self._ops.wait_ready(pod, self._namespace)
            if spec.source_path:
                await self._ops.copy_in(pod, self._namespace, spec.source_path, _ENGINE_MOUNT)
            await self._ops.copy_in(pod, self._namespace, spec.checkout_dir, _WORKSPACE_MOUNT)
            if spec.changes_dir:
                await self._ops.copy_in(pod, self._namespace, spec.changes_dir, _CHANGES_MOUNT)
            if spec.model_key:
                await self._copy_model_key(pod, spec.model_key)
            registry = await registry_auth_script.install(
                self._ops,
                pod,
                self._namespace,
                [spec.image, builder_image, *build_images],
                execution_id=spec.execution_id,
            )
            code, stdout, stderr = await self._ops.exec_capture(
                pod, self._namespace, _run_script(spec, registry)
            )
            if code != 0:
                raise PodEngineError(
                    f"gate {spec.name!r} engine pod exited {code}: {_tail(stderr)}"
                )
            try:
                return json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise PodEngineError(
                    f"gate {spec.name!r} engine produced no parseable JSON: {exc}"
                ) from exc
        finally:
            await self._ops.delete(pod, self._namespace)

    async def _copy_model_key(self, pod: str, model_key: str) -> None:
        with tempfile.TemporaryDirectory(prefix="gate-model-key-") as directory:
            path = Path(directory) / MODEL_KEY_FILE
            path.write_text(model_key, encoding="utf-8")
            path.chmod(0o600)
            await self._ops.copy_in(pod, self._namespace, directory, MODEL_KEY_MOUNT)
