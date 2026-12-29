"""Deploy the EKS workloads from inside the VPC, restart them, or scale them for the night.

This is the entrypoint of the eks-deployer image, which `inv eks-deploy`, the secret store's
restart rule, and the off-hours automation start as a one-shot ECS task in the management tier.
The task definition carries the environment's values in DEPLOY_INPUTS, and the image carries
kubectl, helm, the EKS token minter, the Kubernetes Python client, the vendored AWS Load Balancer
Controller chart, and the AWS overlay, so the workstation needs none of them. kubectl renders and
applies the overlay and helm installs the chart, and every read, delete, patch, restart, rollout
wait, log read, and Job goes to the API server through the Python client.

- `deploy` decides the worker slots, installs or upgrades the Load Balancer Controller, renders
  the overlay for the environment, applies it, waits for each deployment, and waits for the load
  balancer of each tenant's MCP gateway Ingress. It lists every pod that is not host-networked
  and that no network policy selects, which strict network policy mode would deny, and ends by
  running the deployment validation of every tenant, whose failures it prints without failing the
  deploy.
- `preflight` checks the release, then decides the worker slots for the inputs' build and prints
  the decision without changing anything, and exits 1 when a worker has no slot.

Before `preflight` and `deploy` decide the slots, they check the release from the new platform
image. Every parked run on an older build must replay on it, or the release stops and names the
runs, unless --accept-unreplayable keeps them on their build's drain slot. The new build must not
be below the release floor it carries, and its floor must not be lower than the floor the last
completed deploy recorded in the `agentic-platform-release` config map, or than the outgoing
image's floor before any deploy recorded one, unless --accept-lower-floor allows the rollback.
A deploy that changes a runner image setting restarts each kept drain slot, so runs on an older
build use the new image.
- `restart` rolls the named deployments, `namespace/name` or a platform deployment by name,
  `tenant-workers` for every tenant's activity worker, `tenant-review-workers` for every tenant's
  review worker, and `mcp-gateway` for every tenant's MCP gateway, so their pods read the current
  secret values. A tenant secret, named `<prefix>/tenants/<tenant>/<secret>` or by its ARN, names
  each of that tenant's deployments whose secret provider mounts it.
- `check-policies` prints the pods no NetworkPolicy selects and exits 1 when there are any.
- `scale-down` records the replica count of each named deployment in an annotation, scales it to
  zero, and waits until none of its pods runs. The off-hours sleep runs it.
- `scale-up` restores the recorded replica count of each named deployment that has one, removes
  the annotation, and waits for the rollout. The off-hours wake runs it.
- `check-stopped` prints each running pod of the named deployments and exits 1 when there are any.
- `teardown-tenant <tenant>` deletes a removed tenant's worker, review, and sandbox namespaces and
  its workspace PersistentVolumes. It refuses a tenant the registry still lists.

Every command but `check-policies` reads the tenants from the tenant registry in the bucket that
`tenant_config_bucket` names, which the management plane writes, and ignores any tenants that
DEPLOY_INPUTS names. A removed tenant is left out, and a disabled tenant renders at zero replicas.
The deploy then sets each of its deployments and drain slots to zero replicas without the
off-hours annotation, sets its warm pools to zero, and deletes its sandbox claims. `scale-up` and
`restart` leave a disabled tenant alone. When the registry cannot be read, `deploy`, `preflight`,
and `teardown-tenant` stop, and the off-hours commands and `restart` act on the tenant
deployments found in the cluster and print an ALERT line, so `scale-up` restores only the
deployments that carry a recorded count. The deploy leaves out of each tenant's secret providers
the tenant secrets without a current value.

`deploy` and `teardown-tenant` hold the `eks-deploy` Lease in the platform namespace from before
the release check until they end, and renew it while they run. A second command waits for it, and
takes over a Lease its holder stopped renewing for longer than its duration.

Each tenant's activity worker and review worker runs in two slots, the current Deployment and a
`<name>-drain` Deployment that keeps the previous build while executions are pinned to it. The
decision reads each slot's build from its worker image and runs `scripts.pinned_executions` as a
Job for each build it must check. A build that differs from the current slot's build moves the
current slot's live spec into the drain slot first when runs are pinned to it, and the deploy
stops before any change when the drain slot holds a build with pinned runs too. The render holds
only the current slot, so the apply never changes a drain slot's image, and a drain slot whose
build has no pinned runs is deleted. Every command that names a tenant worker, directly or
through a group, also acts on its drain slot when one exists.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from services import process

from scripts import eks_token, kube_api
from scripts.eks_render import (
    PLATFORM_NAMESPACE,
    RenderError,
    is_active,
    render,
    secret_key,
    termination_grace,
    workloads_last,
)
from scripts.kube_api import NOT_FOUND, Kube, KubeError
from scripts.tenant_registry import (
    DEFAULT_SECRETS,
    DEPLOY_RESOURCES,
    GENERATED_SECRETS,
    WEBHOOK_SECRETS,
    RegistryStore,
    deploy_input,
)
from scripts.worker_slots import (
    PinnedRuns,
    SlotRefusal,
    SlotState,
    choose_slots,
    image_build,
    may_stop,
)

KUBECTL = "/usr/local/bin/kubectl"
HELM = "/usr/local/bin/helm"
TOKEN_MINTER = Path(__file__).with_name("eks_token.py")
ROOT = Path(os.environ.get("EKS_DEPLOYER_ROOT", "/opt/eks-deployer"))
OVERLAY = ROOT / "deploy" / "kubernetes" / "aws"
CHART = ROOT / "charts" / "aws-load-balancer-controller.tgz"
AGENT_SANDBOX_MANIFEST = ROOT / "manifests" / "agent-sandbox.yaml"
CONTROLLER = "aws-load-balancer-controller"
DEPLOYMENTS = ("litellm", "inbound-webhook")
COMMAND_TIMEOUT = 300
CLAIM_DELETE_SECONDS = 300
ROLLOUT_SECONDS = 600
ROLLOUT_TIMEOUT = f"{ROLLOUT_SECONDS}s"
SCALE_UP_SECONDS = 300
LOG = "[eks-deployer]"
RUNNING_POD = f"{LOG} running pod "
REPLICAS_ANNOTATION = "off-hours.agentic-dev-platform/replicas"
POD_EXIT_SECONDS = 300
POLL_SECONDS = 5
PINNED_ENTRY = "scripts.pinned_executions"
PINNED_EXIT_CODE = 3
REPLAY_ENTRY = "scripts.replay_parked"
UNREPLAYABLE_EXIT_CODE = 3
FLOOR_ENTRY = "scripts.release_floor_check"
BELOW_OWN_FLOOR_EXIT = 3
LOWER_FLOOR_EXIT = 4
NO_FLOOR = "none"
RUNNER_CONFIG = "agentic-platform-eks"
RELEASE_RECORD = "agentic-platform-release"
"""The config map in which each completed deploy records its build and its release floor."""
RUNNER_IMAGE_KEYS = (
    "SEMGREP_IMAGE",
    "TRIVY_IMAGE",
    "OSV_SCANNER_IMAGE",
    "GATE_ENGINE_BUILDER_IMAGE",
    "OPENHANDS_AGENT_SERVER_IMAGE",
    "SANDBOX_TLS_SIDECAR_IMAGE",
    "GATE_ENGINE_IMAGES",
    "RUNTIME_IMAGES",
)
PINNED_LOG_TAIL_LINES = 20
DIAGNOSE_LOG_TAIL_LINES = 60
TOKEN_RENEWAL_MARGIN = timedelta(minutes=1)
DEPLOY_LEASE = "eks-deploy"
LEASE_PATH = f"/apis/coordination.k8s.io/v1/namespaces/{PLATFORM_NAMESPACE}/leases"
LEASE_SECONDS = 120
LEASE_RENEW_SECONDS = 30
LEASE_WAIT_SECONDS = 3600
CONFLICT = 409
NAMESPACE_DELETE_SECONDS = 600
AGENT_SANDBOX_API = "/apis/extensions.agents.x-k8s.io/v1beta1"
FIPS_ENV_VAR = "AWS_USE_FIPS_ENDPOINT"
REVIEW_SIGNING_KEY = "review_signing_key"
TENANT_SECRET = re.compile(r"(?:^|[:/])tenants/([a-z][a-z0-9]{1,15})/[^/]+$")
# Commands that act on the tenant deployments in the cluster when the registry cannot be read.
CLUSTER_FALLBACK_COMMANDS = frozenset({"scale-down", "scale-up", "check-stopped", "restart"})
RENDER_COMMANDS = frozenset({"deploy", "preflight"})
# Annotations that kubectl and the Deployment controller write about the live current slot.
SERVER_ANNOTATIONS = (
    "kubectl.kubernetes.io/last-applied-configuration",
    "deployment.kubernetes.io/revision",
)


class DeployError(Exception):
    """A deploy step failed."""


class CachedToken:
    """The EKS bearer token of the cluster, minted again once it nears the end of its lifetime."""

    def __init__(
        self,
        cluster: Mapping[str, str],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._cluster = cluster
        self._now = now
        self._minted: tuple[datetime, str] | None = None

    def __call__(self) -> str:
        now = self._now()
        if self._minted is None or now - self._minted[0] > (
            eks_token.TOKEN_LIFETIME - TOKEN_RENEWAL_MARGIN
        ):
            minted = eks_token.token(
                self._cluster["name"], self._cluster["region"], eks_token.credentials(), now
            )
            self._minted = (now, minted)
        return self._minted[1]


_cluster: Mapping[str, str] = {}
_client: Kube | None = None


def use_cluster(cluster: Mapping[str, str]) -> None:
    """Point the API client at the cluster, which `kube` connects to on first use."""
    global _cluster, _client
    _cluster, _client = cluster, None


def kube() -> Kube:
    global _client
    if _client is None:
        if not _cluster:
            raise DeployError("no cluster is configured for the Kubernetes API client")
        _client = Kube.with_token(
            _cluster["endpoint"], _cluster["certificate_authority"], CachedToken(_cluster)
        )
    return _client


def run(args: list[str], *, stdin: str | None = None, timeout: int = COMMAND_TIMEOUT) -> str:
    result = process.run(args, input=stdin, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise DeployError(f"{Path(args[0]).name} {args[1]} failed: {result.stderr.strip()}")
    return result.stdout


def write_kubeconfig(cluster: Mapping[str, str], path: Path) -> None:
    """Write a kubeconfig whose token eks_token.py mints from the task role on each call."""
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": cluster["name"],
                "cluster": {
                    "server": cluster["endpoint"],
                    "certificate-authority-data": cluster["certificate_authority"],
                },
            }
        ],
        "users": [
            {
                "name": "eks-deployer",
                "user": {
                    "exec": {
                        "apiVersion": "client.authentication.k8s.io/v1beta1",
                        "command": sys.executable,
                        "args": [str(TOKEN_MINTER), "--cluster", cluster["name"]],
                        "env": [{"name": "AWS_REGION", "value": cluster["region"]}],
                        "interactiveMode": "Never",
                    }
                },
            }
        ],
        "contexts": [
            {"name": "eks", "context": {"cluster": cluster["name"], "user": "eks-deployer"}}
        ],
        "current-context": "eks",
    }
    path.write_text(json.dumps(config), encoding="utf-8")


def overlay_documents() -> list[dict[str, Any]]:
    rendered = run(
        [KUBECTL, "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(OVERLAY)]
    )
    return manifest_objects(rendered)


class _ManifestLoader(yaml.SafeLoader):
    """A safe loader that keeps timestamps as strings, as kubectl does, so the objects stay JSON."""


_ManifestLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def manifest_objects(text: str) -> list[dict[str, Any]]:
    """Read the objects of a multi-document YAML manifest, with each List expanded."""
    objects: list[dict[str, Any]] = []
    for document in yaml.load_all(text, Loader=_ManifestLoader):
        if not document:
            continue
        if document.get("kind") == "List":
            objects.extend(document.get("items") or [])
        else:
            objects.append(document)
    return objects


def apply(documents: list[dict[str, Any]]) -> None:
    listing = {"apiVersion": "v1", "kind": "List", "items": workloads_last(documents)}
    print(run([KUBECTL, "apply", "-f", "-"], stdin=json.dumps(listing)), end="")


def _remove_moved_controller(namespace: str) -> None:
    """Uninstall a controller release left in another namespace.

    Its webhook configurations are cluster-scoped objects that release owns, so the release in
    the new namespace cannot be installed beside it.
    """
    releases = json.loads(
        run([HELM, "list", "--all-namespaces", "--filter", f"^{CONTROLLER}$", "--output", "json"])
        or "[]"
    )
    for release in releases:
        if release["namespace"] != namespace:
            print(f"{LOG} uninstalling the controller release in {release['namespace']}")
            run([HELM, "uninstall", CONTROLLER, "--namespace", release["namespace"], "--wait"])


def install_controller(inputs: Mapping[str, Any], documents: list[dict[str, Any]]) -> None:
    """Install the controller after its namespace and the policies strict mode needs for it."""
    controller = inputs["load_balancer_controller"]
    cluster = inputs["cluster"]
    namespace = controller["namespace"]
    own = [
        document
        for document in documents
        if document["metadata"].get("namespace") == namespace
        or (document.get("kind") == "Namespace" and document["metadata"]["name"] == namespace)
    ]
    if own:
        apply(own)
    _remove_moved_controller(namespace)
    print(f"{LOG} installing the AWS Load Balancer Controller {controller['app_version']}")
    run(
        [
            HELM,
            "upgrade",
            "--install",
            CONTROLLER,
            str(CHART),
            "--namespace",
            controller["namespace"],
            "--set",
            f"clusterName={cluster['name']}",
            "--set",
            f"region={cluster['region']}",
            "--set",
            f"vpcId={cluster['vpc_id']}",
            "--set",
            "serviceAccount.create=true",
            "--set",
            f"serviceAccount.name={controller['service_account']}",
            "--set",
            f"image.repository={controller['image_repository']}",
            "--set",
            f"image.tag={controller['app_version']}",
            "--set",
            "enableServiceMutatorWebhook=false",
            "--set",
            "keepTLSSecret=true",
            "--set-json",
            f"nodeSelector={json.dumps({inputs['node_pool_label']: 'platform'})}",
            "--wait",
            "--timeout",
            ROLLOUT_TIMEOUT,
        ],
        timeout=900,
    )
    # The controller reads its webhook certificate at start, and a first install or a chart
    # change can replace the certificate the API server trusts, so the pods restart onto it.
    kube().restart(CONTROLLER, namespace)
    _wait_rollout(CONTROLLER, namespace, ROLLOUT_SECONDS)


def _wait_rollout(name: str, namespace: str, seconds: int) -> None:
    try:
        kube().wait_rollout(name, namespace, seconds)
    except KubeError as exc:
        raise DeployError(str(exc)) from exc


def install_agent_sandbox(inputs: Mapping[str, Any], documents: list[dict[str, Any]]) -> None:
    """Install the agent-sandbox controller after its namespace and the policies that admit it."""
    from scripts import agent_sandbox

    image = (inputs.get("agent_sandbox") or {}).get("image", "")
    if not image:
        raise DeployError(
            "eks_agent_sandbox_controller_image is empty, so no sandbox claim can start a pod. "
            "Run inv publish-platform-images, which mirrors the controller image and records it "
            "in images.auto.tfvars.json, then apply the composition root."
        )
    release = manifest_objects(AGENT_SANDBOX_MANIFEST.read_text(encoding="utf-8"))
    configured = agent_sandbox.configure(
        release, image=image, node_selector={inputs["node_pool_label"]: "platform"}
    )
    own = [
        document
        for document in documents
        if document["metadata"].get("namespace") == agent_sandbox.NAMESPACE
        or (
            document.get("kind") == "Namespace"
            and document["metadata"]["name"] == agent_sandbox.NAMESPACE
        )
    ]
    if own:
        apply(own)
    print(f"{LOG} installing the agent-sandbox controller {image}")
    listing = {"apiVersion": "v1", "kind": "List", "items": configured}
    print(
        run([KUBECTL, *agent_sandbox.apply_args()], stdin=json.dumps(listing), timeout=900), end=""
    )
    _wait_rollout(agent_sandbox.DEPLOYMENT, agent_sandbox.NAMESPACE, ROLLOUT_SECONDS)


def _namespaced(target: str) -> tuple[str, str]:
    """Split `namespace/name`, where a bare name is a deployment of the platform namespace."""
    namespace, _, name = target.rpartition("/")
    return namespace or PLATFORM_NAMESPACE, name


def registry_store(inputs: Mapping[str, Any]) -> RegistryStore:
    bucket = inputs.get("tenant_config_bucket") or ""
    if not bucket:
        raise DeployError("DEPLOY_INPUTS names no tenant_config_bucket, the tenant registry bucket")
    return RegistryStore.connect(bucket, inputs["cluster"]["region"])


def registry_tenants(inputs: Mapping[str, Any], *, rendered: bool = False) -> list[dict[str, Any]]:
    """Return the deployer entry of each registry tenant that is not removed, with its state.

    The management plane records a tenant's deploy entry once every resource it names exists.
    When the tenants are rendered, a tenant without one, such as an onboarding that stopped, is
    left out, since its manifests name resources that do not exist yet.
    """
    store = registry_store(inputs)
    entries = []
    for record in store.live_records():
        if rendered and not record.resources.get(DEPLOY_RESOURCES):
            print(
                f"{LOG} tenant {record.name} has no deploy entry, so the "
                f"{record.observed_state.value} tenant is left out until its onboarding records one"
            )
            continue
        entries.append(deploy_input(record, store.bucket))
    return entries


def cluster_tenants() -> list[dict[str, Any]]:
    """Return a tenant entry for each tenant that has a deployment in the cluster."""
    from scripts.tenant_render import TENANT_LABEL

    names = {
        (deployment["metadata"].get("labels") or {}).get(TENANT_LABEL, "")
        for deployment in kube().list("deployment", selector=TENANT_LABEL)
    }
    return [{"name": name} for name in sorted(names - {""})]


def with_registry_tenants(inputs: Mapping[str, Any], command: str) -> dict[str, Any]:
    """Return the inputs with the tenants the registry lists.

    A registry read failure stops a command that renders or deletes. An off-hours command or a
    restart then acts on the tenant deployments found in the cluster, and prints an ALERT line.
    """
    try:
        tenants = registry_tenants(inputs, rendered=command in RENDER_COMMANDS)
    except Exception as exc:
        if command not in CLUSTER_FALLBACK_COMMANDS:
            raise DeployError(
                f"the tenant registry could not be read, so {command} stops before any change: "
                f"{exc}"
            ) from exc
        tenants = cluster_tenants()
        found = ", ".join(entry["name"] for entry in tenants) or "none"
        print(
            f"{LOG} ALERT the tenant registry could not be read, so {command} acts on the tenant "
            f"deployments found in the cluster ({found}): {exc}",
            file=sys.stderr,
        )
    return {**inputs, "tenants": tenants}


def paused_namespaces(inputs: Mapping[str, Any]) -> set[str]:
    """Return the worker and review namespaces of each tenant that is not active."""
    from scripts.tenant_render import review_namespace, worker_namespace

    return {
        namespace(entry["name"])
        for entry in inputs.get("tenants") or []
        if not is_active(entry)
        for namespace in (worker_namespace, review_namespace)
    }


def pause_disabled(inputs: Mapping[str, Any]) -> None:
    """Hold each disabled tenant at zero replicas, with no off-hours count to wake it from.

    Every deployment and drain slot of the tenant goes to zero replicas, its warm pools go to
    zero, and its sandbox claims are deleted.
    """
    from scripts.tenant_render import (
        GATEWAY,
        REVIEW_WORKER,
        WORKER,
        review_namespace,
        sandbox_namespace,
        worker_namespace,
    )

    for entry in inputs.get("tenants") or []:
        if is_active(entry):
            continue
        tenant = entry["name"]
        workers = [
            f"{worker_namespace(tenant)}/{WORKER}",
            f"{review_namespace(tenant)}/{REVIEW_WORKER}",
        ]
        targets = [*workers, *map(drain_of, workers), f"{worker_namespace(tenant)}/{GATEWAY}"]
        for target in targets:
            deployment = get_deployment(target)
            if deployment is None:
                continue
            annotations = deployment["metadata"].get("annotations") or {}
            if deployment["spec"].get("replicas", 1) or REPLICAS_ANNOTATION in annotations:
                _patch(
                    target,
                    {
                        "metadata": {"annotations": {REPLICAS_ANNOTATION: None}},
                        "spec": {"replicas": 0},
                    },
                )
                print(f"{LOG} {target} held at 0, since tenant {tenant} is disabled")
        namespace = sandbox_namespace(tenant)
        for pool in _sandbox_objects(namespace, "sandboxwarmpools"):
            if pool.get("spec", {}).get("replicas"):
                name = pool["metadata"]["name"]
                kube().request(
                    "PATCH",
                    f"{AGENT_SANDBOX_API}/namespaces/{namespace}/sandboxwarmpools/{name}",
                    body={"spec": {"replicas": 0}},
                    content_type="application/merge-patch+json",
                )
                print(f"{LOG} warm pool {namespace}/{name} scaled to 0")
        for claim in _sandbox_objects(namespace, "sandboxclaims"):
            name = claim["metadata"]["name"]
            kube().request(
                "DELETE",
                f"{AGENT_SANDBOX_API}/namespaces/{namespace}/sandboxclaims/{name}",
                body={"propagationPolicy": "Background"},
            )
            print(f"{LOG} sandbox claim {namespace}/{name} deleted")


def _sandbox_objects(namespace: str, plural: str) -> list[dict[str, Any]]:
    try:
        listed = kube().request("GET", f"{AGENT_SANDBOX_API}/namespaces/{namespace}/{plural}")
    except KubeError as exc:
        if exc.status == NOT_FOUND:
            return []
        raise
    return (listed or {}).get("items") or []


def tenant_workers(inputs: Mapping[str, Any]) -> list[str]:
    from scripts.tenant_render import WORKER, worker_namespace

    return [f"{worker_namespace(entry['name'])}/{WORKER}" for entry in inputs.get("tenants") or []]


def tenant_review_workers(inputs: Mapping[str, Any]) -> list[str]:
    from scripts.tenant_render import REVIEW_WORKER, review_namespace

    return [
        f"{review_namespace(entry['name'])}/{REVIEW_WORKER}"
        for entry in inputs.get("tenants") or []
    ]


def tenant_gateways(inputs: Mapping[str, Any]) -> list[str]:
    from scripts.tenant_render import GATEWAY, worker_namespace

    return [f"{worker_namespace(entry['name'])}/{GATEWAY}" for entry in inputs.get("tenants") or []]


def rollout(
    targets: Iterable[str], seconds: int = ROLLOUT_SECONDS, *, replaces_pods: bool = True
) -> None:
    """Wait for each Deployment to roll out and for the pods it replaces to stop."""
    for target in targets:
        namespace, name = _namespaced(target)
        wait = seconds + (termination_grace(get_deployment(target)) if replaces_pods else 0)
        try:
            kube().wait_rollout(name, namespace, wait)
        except KubeError as exc:
            diagnose(name, namespace)
            raise DeployError(str(exc)) from exc
        print(f"{LOG} {namespace}/deployment/{name} is rolled out")


def replace_changed_claims(documents: list[dict[str, Any]]) -> dict[str, int]:
    """Delete each live claim whose access modes differ from its rendered claim, and its volume.

    A bound claim's spec is immutable, so an apply refuses the change. The claim's namespace
    scales its deployments to zero first, because the protection finalizer keeps a claim a pod
    mounts. The apply that follows recreates the claim and the volume and restores the replicas
    of the rendered deployments. A drain slot is not rendered, so this returns the replica count
    of each drain slot it scaled down, for `restore_replicas` after the apply.
    """
    drains: dict[str, int] = {}
    for claim in (d for d in documents if d.get("kind") == "PersistentVolumeClaim"):
        namespace, name = claim["metadata"]["namespace"], claim["metadata"]["name"]
        live = kube().get("pvc", name, namespace)
        if live is None:
            continue
        current = live["spec"]
        wanted = claim["spec"].get("accessModes")
        if current.get("accessModes") == wanted:
            continue
        print(
            f"{LOG} recreating {namespace}/{name}, whose access modes change from "
            f"{current.get('accessModes')} to {wanted}"
        )
        drains.update(_drain_replicas(namespace))
        for deployment in kube().list("deployment", namespace):
            kube().scale("deployment", deployment["metadata"]["name"], namespace, 0)
        seconds = CLAIM_DELETE_SECONDS + max(
            (
                termination_grace(d)
                for d in documents
                if d.get("kind") == "Deployment" and d["metadata"].get("namespace") == namespace
            ),
            default=0,
        )
        kube().delete("pvc", name, namespace, wait=seconds)
        if current.get("volumeName"):
            kube().delete("pv", current["volumeName"], wait=seconds)
    return drains


def _drain_replicas(namespace: str) -> dict[str, int]:
    from scripts.tenant_render import REVIEW_WORKER, WORKER

    replicas = {}
    for name in (WORKER, REVIEW_WORKER):
        target = drain_of(f"{namespace}/{name}")
        deployment = get_deployment(target)
        if deployment is not None and deployment["spec"].get("replicas"):
            replicas[target] = deployment["spec"]["replicas"]
    return replicas


def restore_replicas(replicas: Mapping[str, int]) -> None:
    for target, count in replicas.items():
        _patch(target, {"spec": {"replicas": count}})
        print(f"{LOG} {target} restored to {count} replica(s) after its claim was recreated")


def delete_retired() -> None:
    """Delete the objects earlier deployments rendered and the overlay no longer holds.

    An apply does not prune them. The deploy runs this after the apply, so a policy the overlay
    replaced is deleted only once its replacement is in place.
    """
    from scripts.tenant_render import RETIRED

    for kind, namespace, name in RETIRED:
        if kube().delete(kind, name, namespace):
            print(f'{LOG} {kind} "{name}" deleted')


def diagnose(name: str, namespace: str = PLATFORM_NAMESPACE) -> None:
    """Print the pods, warnings, and recent logs of a deployment that did not roll out.

    The operator has no kubectl, so the task log is where a failed rollout is explained. A
    deployment's log names one pod, which is often the old pod still serving, so the log of each
    pod that is not ready is printed, with its previous container's log after a restart.
    """
    selector = _pod_selector(get_deployment(f"{namespace}/{name}"), name)
    print(f"{LOG} deployment/{name} did not roll out")
    try:
        pods = kube().list("pod", namespace, selector=selector)
    except KubeError as exc:
        print(f"{LOG} {exc}")
        pods = []
    else:
        print(pod_table(pods), end="")
    try:
        events = kube().request(
            "GET",
            kube_api.kind("event").path(namespace),
            query={"fieldSelector": "type=Warning"},
        )["items"]
        print(event_table(events), end="")
    except KubeError as exc:
        print(f"{LOG} {exc}")
    for pod, container, previous in _unready_pod_logs(pods):
        try:
            print(f"{LOG} the {'previous ' if previous else ''}log of {container} in pod/{pod}")
            print(_pod_log(pod, namespace, container, previous=previous), end="")
        except KubeError as exc:
            print(f"{LOG} {exc}")


def _table(rows: list[list[str]]) -> str:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return "".join(
        "   ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        + "\n"
        for row in rows
    )


def pod_table(pods: Iterable[Mapping[str, Any]]) -> str:
    """Return the pods as `kubectl get pods -o wide` lists them, by phase, readiness, and node."""
    rows = [["NAME", "STATUS", "READY", "RESTARTS", "NODE"]]
    for pod in pods:
        status = pod.get("status") or {}
        statuses = status.get("containerStatuses") or []
        containers = (pod.get("spec") or {}).get("containers") or statuses
        rows.append(
            [
                pod["metadata"]["name"],
                status.get("phase", ""),
                f"{sum(1 for s in statuses if s.get('ready'))}/{len(containers)}",
                str(sum(s.get("restartCount", 0) for s in statuses)),
                (pod.get("spec") or {}).get("nodeName") or "<none>",
            ]
        )
    return _table(rows)


def event_table(events: Iterable[Mapping[str, Any]]) -> str:
    """Return the events oldest first, as `kubectl get events --sort-by=.lastTimestamp` does."""
    rows = [["LAST SEEN", "OBJECT", "REASON", "MESSAGE"]]
    for event in sorted(events, key=_event_time):
        involved = event.get("involvedObject") or {}
        rows.append(
            [
                _event_time(event) or "<unknown>",
                f"{involved.get('kind', '').lower()}/{involved.get('name', '')}",
                event.get("reason", ""),
                " ".join((event.get("message") or "").split()),
            ]
        )
    return _table(rows)


def _event_time(event: Mapping[str, Any]) -> str:
    return event.get("lastTimestamp") or event.get("eventTime") or ""


def _unready_pod_logs(pods: Iterable[Mapping[str, Any]]) -> list[tuple[str, str, bool]]:
    """Return each container log of the pods that are not ready, as `pod, container, previous`.

    Every container of such a pod is listed, as `kubectl logs --all-containers` reads them, and a
    container that restarted is listed again for the log of its previous instance.
    """
    logs = []
    for pod in pods:
        status = pod.get("status") or {}
        statuses = status.get("containerStatuses") or []
        if statuses and all(container.get("ready") for container in statuses):
            continue
        spec = pod.get("spec") or {}
        name = pod["metadata"]["name"]
        containers = [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]
        logs.extend((name, container["name"], False) for container in containers)
        restarted = [*(status.get("initContainerStatuses") or []), *statuses]
        logs.extend(
            (name, container["name"], True)
            for container in restarted
            if container.get("restartCount")
        )
    return logs


def _pod_log(pod: str, namespace: str, container: str, *, previous: bool) -> str:
    if not previous:
        return kube().logs(pod, namespace, container=container, tail=DIAGNOSE_LOG_TAIL_LINES)
    return kube().request(
        "GET",
        kube_api.kind("pod").path(namespace, pod) + "/log",
        query={
            "container": container,
            "tailLines": str(DIAGNOSE_LOG_TAIL_LINES),
            "previous": "true",
        },
        raw=True,
    )


def ingress_hostname(name: str, namespace: str = PLATFORM_NAMESPACE) -> str:
    try:
        ingress = kube().get("ingress", name, namespace)
    except KubeError:
        return ""
    if ingress is None:
        return ""
    entries = ingress.get("status", {}).get("loadBalancer", {}).get("ingress") or []
    return entries[0].get("hostname", "") if entries else ""


def wait_for_hostname(
    name: str, namespace: str = PLATFORM_NAMESPACE, attempts: int = 30, delay: int = 10
) -> str:
    for _ in range(attempts):
        hostname = ingress_hostname(name, namespace)
        if hostname:
            return hostname
        time.sleep(delay)
    return ""


def _matches(selector: Mapping[str, Any], labels: Mapping[str, str]) -> bool:
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for expression in selector.get("matchExpressions") or []:
        key, operator = expression["key"], expression["operator"]
        values = expression.get("values") or []
        present = key in labels
        if operator == "In" and not (present and labels[key] in values):
            return False
        if operator == "NotIn" and present and labels[key] in values:
            return False
        if operator == "Exists" and not present:
            return False
        if operator == "DoesNotExist" and present:
            return False
    return True


def unselected_pods(pods: list[dict[str, Any]], policies: list[dict[str, Any]]) -> list[str]:
    """Return `namespace/name` of each pod that is not host-networked and no NetworkPolicy selects.

    A ClusterNetworkPolicy does not count. The VPC CNI network policy agent admits the node's own
    address, where the kubelet probes come from, only in the NetworkPolicy tier, so strict mode
    fails the probes of a pod that only a ClusterNetworkPolicy selects.
    """
    missing = []
    for pod in pods:
        if pod["spec"].get("hostNetwork") or pod["status"].get("phase") in ("Succeeded", "Failed"):
            continue
        namespace = pod["metadata"]["namespace"]
        labels = pod["metadata"].get("labels") or {}
        if not any(
            policy["metadata"]["namespace"] == namespace
            and _matches(policy["spec"].get("podSelector") or {}, labels)
            for policy in policies
        ):
            missing.append(f"{namespace}/{pod['metadata']['name']}")
    return missing


def report_unselected() -> list[str]:
    missing = unselected_pods(kube().list("pod"), kube().list("networkpolicy"))
    if missing:
        print(f"{LOG} pods no NetworkPolicy selects, which strict mode would deny:")
        for pod in missing:
            print(f"{LOG}   {pod}")
    else:
        print(f"{LOG} every pod that is not host-networked is selected by a network policy")
    return missing


def deploy(inputs: Mapping[str, Any], omit_secrets: list[str], floor: str = NO_FLOOR) -> None:
    from scripts.tenant_render import GATEWAY, worker_namespace

    moves = plan_slots(inputs)
    paused = paused_namespaces(inputs)
    documents, skipped = render(overlay_documents(), inputs, ROOT, omit_secrets=omit_secrets)
    install_controller(inputs, documents)
    install_agent_sandbox(inputs, documents)
    for alias in skipped:
        print(f"{LOG} {alias} has no current value, so the workload starts without it")
    apply_config(documents)
    start_drains(moves)
    changed = runner_images_changed(documents)
    drains = replace_changed_claims(documents)
    recreate_current(moves)
    apply(documents)
    restore_replicas(
        {target: count for target, count in drains.items() if _namespaced(target)[0] not in paused}
    )
    pause_disabled(inputs)
    remove_drains(moves)
    restart_drains(moves, changed)
    delete_retired()
    from scripts.webhook_eks_render import SLACK_POSTER, runs_slack_poster

    platform = [*DEPLOYMENTS, *([SLACK_POSTER] if runs_slack_poster(inputs) else [])]
    rollout(
        [
            *platform,
            *tenant_workers(inputs),
            *tenant_review_workers(inputs),
            *(drain_of(move.worker) for move in moves if move.drain_build is not None),
            *tenant_gateways(inputs),
        ]
    )
    drain_late_pins(moves)
    tenants = {
        worker_namespace(entry["name"]): entry["name"] for entry in inputs.get("tenants") or []
    }
    for document in documents:
        namespace = document["metadata"].get("namespace", "")
        if (
            document.get("kind") != "Ingress"
            or document["metadata"]["name"] != GATEWAY
            or namespace not in tenants
        ):
            continue
        tenant = tenants[namespace]
        balancer = wait_for_hostname(GATEWAY, namespace)
        if not balancer:
            raise DeployError(
                f"the {tenant} mcp-gateway load balancer has no host name after five minutes"
            )
        host = document["spec"]["rules"][0]["host"]
        print(f"{LOG} the {tenant} MCP gateway serves https://{host}/mcp from {balancer}")
    report_unselected()
    validate()
    record_release(image_build(inputs["images"]["platform"]), floor)


def validate() -> None:
    from scripts.validation_job import report_after_rollout

    report_after_rollout(kube(), PLATFORM_NAMESPACE)


def pinned_workflow_ids(build_id: str) -> list[str]:
    """Return the workflow ids of the running executions pinned to ``build_id``.

    The check runs as a Job of the platform image, since this image carries no Temporal client.
    Its exit code follows `scripts.pinned_executions`, which lists each pinned id on an indented
    line after the line that names the build.
    """
    from scripts.validation_job import run_job

    result = run_job(kube(), PLATFORM_NAMESPACE, [build_id], entry=PINNED_ENTRY)
    if result.exit_code == 0:
        return []
    lines = result.report.splitlines()
    if result.exit_code == PINNED_EXIT_CODE:
        header = next((n for n, line in enumerate(lines) if f"pinned to {build_id}:" in line), None)
        listed = [] if header is None else lines[header + 1 :]
        ids = [line.strip() for line in listed if line.startswith("  ") and line.strip()]
        if ids:
            return ids
        raise DeployError(
            f"the pinned execution check of {build_id} exited {PINNED_EXIT_CODE} and listed no "
            f"workflow id in its log: {result.report.strip()}"
        )
    tail = "\n".join(lines[-PINNED_LOG_TAIL_LINES:])
    raise DeployError(
        f"the pinned execution check of {build_id} exited {result.exit_code}:\n{tail}"
    )


@dataclass(frozen=True)
class SlotMove:
    """What a deploy of `build` does to the current and drain slots of one tenant worker."""

    worker: str
    current: dict[str, Any] | None
    build: str
    drain_build: str | None
    copies_current: bool
    had_drain: bool
    replaced_build: str | None = None
    tenant: str = ""
    paused: bool = False

    @property
    def recreates_current(self) -> bool:
        """Report whether the live current selector lacks the slot label, which no apply adds."""
        from scripts.tenant_render import SLOT_LABEL

        if self.current is None:
            return False
        return SLOT_LABEL not in (self.current["spec"]["selector"].get("matchLabels") or {})

    @property
    def removes_drain(self) -> bool:
        return self.had_drain and self.drain_build is None

    def describe(self) -> str:
        taken = f"{self.worker} takes build {self.build}"
        if self.drain_build is not None:
            drain = drain_of(self.worker)
            return f"{taken}, and {drain} keeps build {self.drain_build} for its pinned runs"
        if self.had_drain:
            return f"{taken}, and {drain_of(self.worker)} is removed, since no run is pinned to it"
        return taken


def _slot_state(deployment: Mapping[str, Any] | None, container: str) -> SlotState:
    """Read a slot from whether its Deployment exists and from the build of its worker image.

    The off-hours sleep scales every slot to zero replicas, and a slot at zero keeps its build and
    the runs pinned to it, so the replica count does not tell whether the slot is in use.
    """
    if deployment is None:
        return SlotState(0, "")
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return SlotState(1, image_build(next(c["image"] for c in containers if c["name"] == container)))


def plan_slots(inputs: Mapping[str, Any]) -> list[SlotMove]:
    """Decide the slots of each tenant worker for the inputs' platform build, changing nothing.

    A worker keeps a drain slot only for its own tenant's pinned runs. Raises DeployError, naming
    each pinned build and its executions, when a worker has no slot for the build because both
    slots hold builds with pinned runs.
    """
    from scripts.tenant_render import CURRENT_SLOT, DRAIN_SLOT, review_namespace, worker_namespace

    build = image_build(inputs["images"]["platform"])
    pinned = PinnedRuns(pinned_workflow_ids)
    tenant_of = {
        namespace: entry["name"]
        for entry in inputs.get("tenants") or []
        for namespace in (worker_namespace(entry["name"]), review_namespace(entry["name"]))
    }
    paused = paused_namespaces(inputs)
    moves: list[SlotMove] = []
    refusals: list[str] = []
    for worker in [*tenant_workers(inputs), *tenant_review_workers(inputs)]:
        namespace, container = _namespaced(worker)
        tenant = tenant_of.get(namespace, "")
        tenant_pinned = PinnedRuns(lambda b, tenant=tenant: tenant_runs(pinned(b), tenant))
        current, drain = get_deployment(worker), get_deployment(drain_of(worker))
        slots = {
            CURRENT_SLOT: _slot_state(current, container),
            DRAIN_SLOT: _slot_state(drain, container),
        }
        plan = choose_slots(slots, build, tenant_pinned)
        if isinstance(plan, SlotRefusal):
            refusals.append(f"{worker} has no slot for build {build}, since {plan.describe()}.")
            continue
        draining = plan.drain is not None and not may_stop(slots[plan.drain], tenant_pinned)
        copies_current = draining and plan.drain == CURRENT_SLOT
        current_build = slots[CURRENT_SLOT].build
        moves.append(
            SlotMove(
                worker,
                current,
                build,
                slots[plan.drain].build if draining and plan.drain is not None else None,
                copies_current,
                drain is not None,
                current_build if current_build not in ("", build) and not copies_current else None,
                tenant,
                namespace in paused,
            )
        )
    if refusals:
        raise DeployError(
            " ".join(
                [
                    "The release stops before any worker moves.",
                    *refusals,
                    "Decide each named run with Redo or Reject on its post, then release again.",
                ]
            )
        )
    return moves


def drain_copy(live: Mapping[str, Any], *, paused: bool = False) -> dict[str, Any]:
    """Return the live current slot of a worker as its drain slot, which serves only pinned runs.

    The copy keeps the name label and the ServiceAccount, so every policy and binding that selects
    the worker selects the drain too. A drain copied with `paused`, for a disabled tenant, has zero
    replicas.
    """
    from scripts.tenant_render import DRAIN_SLOT, SLOT_ENV, SLOT_LABEL

    metadata = live["metadata"]
    annotations = metadata.get("annotations") or {}
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": drain_of(metadata["name"]),
            "namespace": metadata["namespace"],
            "labels": dict(metadata.get("labels") or {}),
            "annotations": {k: v for k, v in annotations.items() if k not in SERVER_ANNOTATIONS},
        },
        "spec": copy.deepcopy(live["spec"]),
    }
    spec = deployment["spec"]
    if paused:
        spec["replicas"] = 0
    spec["selector"]["matchLabels"] = {
        **(spec["selector"].get("matchLabels") or {}),
        SLOT_LABEL: DRAIN_SLOT,
    }
    template = spec["template"]
    template.setdefault("metadata", {}).setdefault("labels", {})[SLOT_LABEL] = DRAIN_SLOT
    worker = next(c for c in template["spec"]["containers"] if c["name"] == metadata["name"])
    worker["env"] = [
        *(variable for variable in worker.get("env", []) if variable["name"] != SLOT_ENV),
        {"name": SLOT_ENV, "value": DRAIN_SLOT},
    ]
    return deployment


CONFIG_KINDS = frozenset({"Namespace", "ConfigMap", "SecretProviderClass"})


def apply_config(documents: list[dict[str, Any]]) -> None:
    """Apply the namespaces, ConfigMaps, and SecretProviderClasses before any drain slot starts.

    A drain slot copies the live current slot, whose pods mount these, so a config change that a
    pod needs to start reaches the drain before the deploy waits for it. The current slot's pods
    read the changed ConfigMap files without a restart either way.
    """
    config = [document for document in documents if document.get("kind") in CONFIG_KINDS]
    if config:
        apply(config)


def start_drains(moves: Iterable[SlotMove]) -> None:
    """Copy each live current slot that keeps pinned runs into its drain slot and await it."""
    copying = [
        (move, move.current) for move in moves if move.copies_current and move.current is not None
    ]
    if not copying:
        return
    for move, _ in copying:
        print(f"{LOG} {drain_of(move.worker)} takes build {move.drain_build} for its pinned runs")
    apply([drain_copy(current, paused=move.paused) for move, current in copying])
    rollout([drain_of(move.worker) for move, _ in copying])


def tenant_runs(entries: Iterable[str], tenant: str) -> list[str]:
    """The pinned runs a tenant's workers serve, from `<workflow id> <task queue>` entries.

    The worker deployment spans every tenant, and a run's task queue ends with its tenant. An
    entry without a queue, as an earlier build's report lists it, counts for every tenant.
    """
    runs = []
    for entry in entries:
        workflow_id, _, queue = entry.partition(" ")
        if not queue or not tenant or queue.endswith(f"-{tenant}"):
            runs.append(workflow_id)
    return runs


def drain_late_pins(moves: Iterable[SlotMove]) -> None:
    """Serve the runs that pinned to a build the apply replaced in place while the rollout ran.

    The plan found no run pinned to that build, but it stayed the current version until the new
    workers started, so intake could start runs on it. Each worker whose tenant has such runs
    gets a drain slot copied from the live current slot the plan read, unless its drain slot
    already serves another build.
    """
    pinned = PinnedRuns(pinned_workflow_ids)
    replaced = [move for move in moves if move.replaced_build]
    late: list[tuple[SlotMove, list[str]]] = []
    for move in replaced:
        build = move.replaced_build or ""
        try:
            runs = tenant_runs(pinned(build), move.tenant)
        except DeployError as exc:
            raise DeployError(
                f"The check for runs that pinned to build {build} during the rollout failed, so "
                f"{move.worker} may have left runs without a worker. Run "
                f"`python -m scripts.pinned_executions {build}` in the platform image to list "
                f"them, and restart each with `inv restart --issue <issue>`. {exc}"
            ) from exc
        if runs:
            late.append((move, runs))
    copying = [(move, runs) for move, runs in late if move.drain_build is None and move.current]
    for move, runs in copying:
        print(
            f"{LOG} {drain_of(move.worker)} takes build {move.replaced_build} for the runs that "
            f"pinned to it during the rollout: {', '.join(runs)}"
        )
    if copying:
        apply(
            [
                drain_copy(move.current, paused=move.paused)
                for move, _ in copying
                if move.current is not None
            ]
        )
        rollout([drain_of(move.worker) for move, _ in copying])
    copied = {id(move) for move, _ in copying}
    stranded = [(move, runs) for move, runs in late if id(move) not in copied]
    if stranded:
        raise DeployError(
            " ".join(
                f"{', '.join(runs)} pinned to build {move.replaced_build} during the rollout, "
                f"and {drain_of(move.worker)} still serves build {move.drain_build}, so no "
                "worker serves them. Restart each run with `inv restart --issue <issue>`."
                for move, runs in stranded
            )
        )


def recreate_current(moves: Iterable[SlotMove]) -> None:
    """Delete each current slot whose selector lacks the slot label, for the apply to recreate."""
    for move in moves:
        if not move.recreates_current:
            continue
        namespace, name = _namespaced(move.worker)
        print(f"{LOG} recreating {move.worker}, whose selector gains the slot label")
        seconds = POD_EXIT_SECONDS + termination_grace(move.current)
        _delete_in_foreground("deployment", name, namespace, seconds)


def _delete_in_foreground(kind: str, name: str, namespace: str, seconds: int) -> None:
    """Delete the object once the objects it owns are gone, as `--cascade=foreground` does."""
    try:
        kube().request(
            "DELETE",
            kube_api.kind(kind).path(namespace, name),
            body={"propagationPolicy": "Foreground"},
        )
        deadline = time.monotonic() + seconds
        while kube().get(kind, name, namespace) is not None:
            if time.monotonic() >= deadline:
                raise DeployError(f"{kind} {namespace}/{name} still exists after {seconds}s")
            time.sleep(POLL_SECONDS)
    except KubeError as exc:
        raise DeployError(str(exc)) from exc


def remove_drains(moves: Iterable[SlotMove]) -> None:
    for move in moves:
        if not move.removes_drain:
            continue
        namespace, name = _namespaced(drain_of(move.worker))
        print(f"{LOG} removing {namespace}/{name}, since no run is pinned to its build")
        kube().delete("deployment", name, namespace)


def release_job(
    args: list[str], *, entry: str, image: str = "", cronjob: Mapping[str, Any] | None = None
) -> Any:
    from scripts.validation_job import run_job

    return run_job(kube(), PLATFORM_NAMESPACE, args, entry=entry, image=image, cronjob=cronjob)


REVIEWER_GRANT = "agentic-dev-platform-token-reviewers"


def release_documents(inputs: Mapping[str, Any]) -> list[dict[str, Any]]:
    documents, _ = render(overlay_documents(), inputs, ROOT)
    return documents


def prepare_release_checks(documents: list[dict[str, Any]]) -> dict[str, Any]:
    """Grant the Temporal server its token reviews and return the rendered validation CronJob.

    The new image's checks run as Jobs of the CronJob this deploy renders, because the CronJob
    the cluster holds carries the outgoing release's pod spec, which may lack a credential the new
    image needs, such as the Temporal token. Temporal verifies that token with a TokenReview, so
    the grant the apply would make is made first.
    """
    from scripts.validation_job import CRONJOB

    apply(
        [
            document
            for document in documents
            if document["kind"] in ("ClusterRole", "ClusterRoleBinding")
            and document["metadata"]["name"] == REVIEWER_GRANT
        ]
    )
    return next(
        document
        for document in documents
        if document["kind"] == "CronJob"
        and document["metadata"]["name"] == CRONJOB
        and document["metadata"].get("namespace") == PLATFORM_NAMESPACE
    )


def check_release(
    inputs: Mapping[str, Any], *, accept_unreplayable: bool, accept_lower_floor: bool
) -> str:
    """Refuse a release that strands parked runs, is below its own floor, or lowers the floor."""
    image = inputs["images"]["platform"]
    build = image_build(image)
    template = prepare_release_checks(release_documents(inputs))
    replay = release_job(["--build-id", build], entry=REPLAY_ENTRY, image=image, cronjob=template)
    if replay.exit_code == UNREPLAYABLE_EXIT_CODE:
        runs = [line.strip() for line in replay.report.splitlines() if line.startswith("  ")]
        listed = "\n".join(f"  {run}" for run in runs)
        if not accept_unreplayable:
            raise DeployError(
                f"build {build} cannot replay these parked runs:\n{listed}\nFix the patch guard "
                "and release again, or pass --accept-unreplayable to keep them on their build's "
                "drain slot, where Redo restarts each from its plan."
            )
        print(f"{LOG} these parked runs stay on their build's drain slot:\n{listed}")
    elif replay.exit_code != 0:
        raise DeployError(
            f"the replay check of build {build} exited {replay.exit_code}:\n{replay.report}"
        )
    own = release_job(["--build", build], entry=FLOOR_ENTRY, image=image, cronjob=template)
    if own.exit_code == BELOW_OWN_FLOOR_EXIT:
        raise DeployError(f"build {build} is below the release floor it carries:\n{own.report}")
    if own.exit_code != 0:
        raise DeployError(f"the floor check of build {build} exited {own.exit_code}:\n{own.report}")
    floor = _printed_floor(own.report)
    recorded = recorded_release_floor()
    if recorded is not None:
        if _floor_lowered(recorded, floor) and not accept_lower_floor:
            raise DeployError(
                f"build {build} has floor {floor}, lower than floor {recorded} of the last "
                "completed deploy. Pass --accept-lower-floor to roll back anyway."
            )
        return floor
    outgoing = release_job(["--not-above", floor], entry=FLOOR_ENTRY)
    if outgoing.exit_code == LOWER_FLOOR_EXIT and not accept_lower_floor:
        raise DeployError(
            f"build {build} has floor {floor}, lower than the image it replaces:\n"
            f"{outgoing.report}\nPass --accept-lower-floor to roll back anyway."
        )
    if outgoing.exit_code in (0, LOWER_FLOOR_EXIT):
        return floor
    report = outgoing.report
    if outgoing.exit_code == 1 and "No module named" in report and FLOOR_ENTRY in report:
        print(f"{LOG} the outgoing image predates the release floor, so the rollback check passes")
        return floor
    if not accept_lower_floor:
        raise DeployError(
            f"the floor check of the outgoing image exited {outgoing.exit_code}:\n"
            f"{outgoing.report}\nPass --accept-lower-floor to release without it."
        )
    return floor


def recorded_release_floor() -> str | None:
    """The floor the last completed deploy recorded, or None before any deploy recorded one.

    A deploy that fails records nothing, so the rollback check compares against the release
    the cluster last completed rather than against an image a failed deploy already applied.
    """
    try:
        live = kube().get("configmap", RELEASE_RECORD, PLATFORM_NAMESPACE)
    except KubeError:
        return None
    floor = ((live or {}).get("data") or {}).get("floor")
    return str(floor) if floor else None


def record_release(build: str, floor: str) -> None:
    apply(
        [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": RELEASE_RECORD, "namespace": PLATFORM_NAMESPACE},
                "data": {"build": build, "floor": floor},
            }
        ]
    )


def _build_order(build: str) -> tuple[int, ...]:
    # The same digit order as services.orchestration.suspension.is_newer_build, which the
    # deployer image does not carry.
    return tuple(int(part) for part in re.findall(r"\d+", build))


def _floor_lowered(recorded: str, floor: str) -> bool:
    if recorded == NO_FLOOR:
        return False
    return floor == NO_FLOOR or _build_order(recorded) > _build_order(floor)


def _printed_floor(report: str) -> str:
    for line in report.splitlines():
        _, marker, floor = line.partition("[release-floor] floor ")
        if marker:
            return floor.strip() or NO_FLOOR
    return NO_FLOOR


def runner_images_changed(documents: Iterable[Mapping[str, Any]]) -> list[str]:
    rendered = next(
        (
            document.get("data") or {}
            for document in documents
            if document.get("kind") == "ConfigMap" and document["metadata"]["name"] == RUNNER_CONFIG
        ),
        None,
    )
    if rendered is None:
        return []
    try:
        config = kube().get("configmap", RUNNER_CONFIG, PLATFORM_NAMESPACE)
    except KubeError:
        return []
    if config is None:
        return []
    live = config.get("data") or {}
    return [key for key in RUNNER_IMAGE_KEYS if rendered.get(key) != live.get(key)]


def restart_drains(moves: Iterable[SlotMove], changed: list[str]) -> None:
    if not changed:
        return
    for move in moves:
        if move.drain_build is None:
            continue
        namespace, name = _namespaced(drain_of(move.worker))
        kube().restart(name, namespace)
        print(f"{LOG} restarted {namespace}/{name}, since {', '.join(changed)} changed")


def preflight(inputs: Mapping[str, Any]) -> None:
    for move in plan_slots(inputs):
        print(f"{LOG} {move.describe()}")


def restart(targets: list[str], inputs: Mapping[str, Any]) -> None:
    """Restart each deployment.

    `tenant-workers` names every tenant's activity worker, `tenant-review-workers` every tenant's
    review worker, and `mcp-gateway` every tenant's MCP gateway, since the platform namespace runs
    no gateway and no review worker. A tenant secret names the tenant's deployments that mount it.
    A tenant worker's drain slot restarts with it, and a disabled tenant does not restart.
    """
    expanded = expand(targets, inputs, active_only=True)
    for target in expanded:
        namespace, name = _namespaced(target)
        kube().restart(name, namespace)
    rollout(expanded)


def expand(
    targets: Iterable[str], inputs: Mapping[str, Any], *, active_only: bool = False
) -> list[str]:
    """Return the deployments the targets name, each tenant worker followed by its drain slot.

    With `active_only`, the deployments of a tenant that is not active are left out.
    """
    skipped = paused_namespaces(inputs) if active_only else set()
    if active_only:
        inputs = {**inputs, "tenants": [e for e in inputs.get("tenants") or [] if is_active(e)]}
    groups = {
        "tenant-workers": tenant_workers(inputs),
        "tenant-review-workers": tenant_review_workers(inputs),
        "mcp-gateway": tenant_gateways(inputs),
    }
    deployments = [
        deployment
        for target in targets
        for deployment in (
            secret_deployments(target) if is_tenant_secret(target) else groups.get(target, [target])
        )
        if _namespaced(deployment)[0] not in skipped
    ]
    return list(
        dict.fromkeys(slot for target in deployments for slot in (target, *_live_drain(target)))
    )


def is_tenant_secret(target: str) -> bool:
    return TENANT_SECRET.search(target) is not None


def _secret_names(identifier: str) -> set[str]:
    """Return the names a secret ARN or name may stand for, with and without the ARN suffix.

    Secrets Manager ends each full ARN with a hyphen and six random characters.
    """
    _, marker, name = identifier.partition(":secret:")
    if not marker:
        return {identifier}
    return {name, re.sub(r"-[A-Za-z0-9]{6}$", "", name)}


def _mounted_provider(deployment: Mapping[str, Any]) -> str:
    for volume in deployment["spec"]["template"]["spec"].get("volumes") or []:
        attributes = (volume.get("csi") or {}).get("volumeAttributes") or {}
        if attributes.get("secretProviderClass"):
            return attributes["secretProviderClass"]
    return ""


def secret_deployments(secret: str) -> list[str]:
    """Return the tenant's deployments whose secret provider mounts the tenant secret."""
    from scripts.tenant_render import DRAIN_SLOT, review_namespace, worker_namespace

    match = TENANT_SECRET.search(secret)
    if match is None:
        return []
    tenant = match.group(1)
    names = _secret_names(secret)
    targets = []
    for namespace in (worker_namespace(tenant), review_namespace(tenant)):
        mounting = {
            provider["metadata"]["name"]
            for provider in kube().list("secretproviderclass", namespace)
            if any(
                _secret_names(entry["objectName"]) & names
                for entry in json.loads(provider["spec"]["parameters"]["objects"])
            )
        }
        targets += [
            f"{namespace}/{deployment['metadata']['name']}"
            for deployment in kube().list("deployment", namespace)
            if not deployment["metadata"]["name"].endswith(f"-{DRAIN_SLOT}")
            and _mounted_provider(deployment) in mounting
        ]
    if not targets:
        print(f"{LOG} no deployment of tenant {tenant} mounts {secret}")
    return targets


def drain_of(target: str) -> str:
    from scripts.tenant_render import DRAIN_SLOT

    return f"{target}-{DRAIN_SLOT}"


def _live_drain(target: str) -> list[str]:
    """Return the drain slot of a tenant worker when one runs beside it."""
    from scripts.tenant_render import REVIEW_WORKER, WORKER

    if _namespaced(target)[1] not in (WORKER, REVIEW_WORKER):
        return []
    drain = drain_of(target)
    return [drain] if get_deployment(drain) is not None else []


def get_deployment(target: str) -> dict[str, Any] | None:
    namespace, name = _namespaced(target)
    return kube().get("deployment", name, namespace)


def _patch(target: str, patch: Mapping[str, Any]) -> None:
    namespace, name = _namespaced(target)
    kube().patch("deployment", name, namespace, patch)


def scale_down(targets: list[str], inputs: Mapping[str, Any]) -> list[str]:
    """Record each running deployment's replica count, scale it to zero, and await its pods.

    A deployment already at zero keeps the count an earlier scale-down recorded. Returns the
    pods still running once POD_EXIT_SECONDS pass.
    """
    deployments = expand(targets, inputs)
    for target in deployments:
        deployment = get_deployment(target)
        if deployment is None:
            print(f"{LOG} {target} does not exist, skipping")
            continue
        replicas = deployment["spec"].get("replicas", 1)
        if replicas:
            _patch(
                target,
                {
                    "metadata": {"annotations": {REPLICAS_ANNOTATION: str(replicas)}},
                    "spec": {"replicas": 0},
                },
            )
            print(f"{LOG} {target} scaled from {replicas} to 0")
    return wait_for_no_pods(deployments)


def scale_up(targets: list[str], inputs: Mapping[str, Any]) -> None:
    """Restore the replica count scale-down recorded on each deployment and await the rollout.

    A disabled tenant's deployments stay at zero.
    """
    restored = []
    for target in expand(targets, inputs, active_only=True):
        deployment = get_deployment(target)
        annotations = (deployment or {}).get("metadata", {}).get("annotations") or {}
        if REPLICAS_ANNOTATION not in annotations:
            continue
        replicas = int(annotations[REPLICAS_ANNOTATION])
        _patch(
            target,
            {
                "metadata": {"annotations": {REPLICAS_ANNOTATION: None}},
                "spec": {"replicas": replicas},
            },
        )
        print(f"{LOG} {target} scaled to {replicas}")
        restored.append(target)
    rollout(restored, SCALE_UP_SECONDS, replaces_pods=False)


def running_pods(targets: Iterable[str]) -> list[str]:
    """Return `namespace/name` of each pod of the deployments that has not finished.

    A terminating pod counts, because its containers keep their connections until they exit.
    """
    running = []
    for target in targets:
        deployment = get_deployment(target)
        if deployment is None:
            continue
        namespace, name = _namespaced(target)
        selector = _pod_selector(deployment, name)
        pods = kube().list("pod", namespace, selector=selector)
        running.extend(
            f"{namespace}/{pod['metadata']['name']}"
            for pod in pods
            if pod["status"].get("phase") not in ("Succeeded", "Failed")
        )
    return running


def _pod_selector(deployment: Mapping[str, Any] | None, name: str) -> str:
    """Return the label selector of a deployment's pods, by name label when it does not exist.

    A worker's selector carries its slot, so it resolves only the pods of that slot.
    """
    from scripts.tenant_render import NAME_LABEL

    labels = (
        deployment["spec"]["selector"].get("matchLabels") or {}
        if deployment is not None
        else {NAME_LABEL: name}
    )
    return ",".join(f"{key}={value}" for key, value in sorted(labels.items()))


def wait_for_no_pods(targets: list[str], seconds: int = POD_EXIT_SECONDS) -> list[str]:
    deadline = time.monotonic() + seconds
    while True:
        running = running_pods(targets)
        if not running or time.monotonic() >= deadline:
            return running
        time.sleep(POLL_SECONDS)


def report_running(pods: list[str]) -> bool:
    for pod in pods:
        print(f"{RUNNING_POD}{pod}")
    return bool(pods)


def teardown_tenant(tenant: str, inputs: Mapping[str, Any]) -> None:
    """Delete a removed tenant's namespaces, then its workspace PersistentVolumes.

    The volumes are static, so deleting one keeps the data on the file system.
    """
    from scripts.tenant_render import (
        TENANT_LABEL,
        review_namespace,
        sandbox_namespace,
        worker_namespace,
    )

    listed = {entry["name"]: entry for entry in inputs.get("tenants") or []}
    if tenant in listed:
        raise DeployError(
            f"tenant {tenant} is {listed[tenant].get('state', 'active')} in the tenant list, and "
            "teardown-tenant deletes only a removed tenant"
        )
    for namespace in (
        worker_namespace(tenant),
        review_namespace(tenant),
        sandbox_namespace(tenant),
    ):
        if kube().delete("namespace", namespace, wait=NAMESPACE_DELETE_SECONDS):
            print(f"{LOG} namespace {namespace} deleted")
    volumes = {f"tenant-{tenant}-workspace", f"tenant-{tenant}-review-workspace"} | {
        volume["metadata"]["name"]
        for volume in kube().list("persistentvolume", selector=f"{TENANT_LABEL}={tenant}")
    }
    for volume in sorted(volumes):
        if kube().delete("persistentvolume", volume, wait=NAMESPACE_DELETE_SECONDS):
            print(f"{LOG} persistentvolume {volume} deleted")


def _micro_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class DeployLease:
    """The `eks-deploy` Lease, which one deploy holds at a time.

    The holder renews it every LEASE_RENEW_SECONDS. A Lease whose holder has not renewed it within
    its duration is taken over, so a task that was killed blocks no later deploy.
    """

    def __init__(
        self,
        holder: str = "",
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        wait_seconds: int = LEASE_WAIT_SECONDS,
    ) -> None:
        self.holder = holder or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self._now = now
        self._sleep = sleep
        self._wait_seconds = wait_seconds
        self._version = ""
        self._stop = threading.Event()
        self._renewer: threading.Thread | None = None

    def __enter__(self) -> DeployLease:
        self.acquire()
        self._renewer = threading.Thread(target=self._renew_until_stopped, daemon=True)
        self._renewer.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        if self._renewer is not None:
            self._renewer.join()
        self.release()

    def acquire(self) -> None:
        deadline = self._now() + timedelta(seconds=self._wait_seconds)
        announced = ""
        while True:
            lease = self._read()
            now = self._now()
            spec = (lease or {}).get("spec") or {}
            holder = spec.get("holderIdentity") or ""
            if lease is not None and holder not in ("", self.holder) and not _expired(spec, now):
                if now >= deadline:
                    raise DeployError(
                        f"{holder} has held the {DEPLOY_LEASE} Lease for {self._wait_seconds}s, "
                        "so this command stops before any change"
                    )
                if announced != holder:
                    print(f"{LOG} waiting for {holder} to release the {DEPLOY_LEASE} Lease")
                    announced = holder
                self._sleep(POLL_SECONDS)
                continue
            if holder not in ("", self.holder):
                print(f"{LOG} taking over the {DEPLOY_LEASE} Lease, which {holder} let expire")
            try:
                self._write(lease, now, acquired=True)
            except KubeError as exc:
                if exc.status != CONFLICT:
                    raise
                continue
            print(f"{LOG} {self.holder} holds the {DEPLOY_LEASE} Lease")
            return

    def renew(self) -> None:
        lease = self._read()
        holder = ((lease or {}).get("spec") or {}).get("holderIdentity")
        if holder != self.holder:
            raise DeployError(f"{holder or 'no one'} holds the {DEPLOY_LEASE} Lease")
        self._write(lease, self._now(), acquired=False)

    def release(self) -> None:
        try:
            kube().request(
                "DELETE",
                f"{LEASE_PATH}/{DEPLOY_LEASE}",
                body={"preconditions": {"resourceVersion": self._version}},
            )
        except KubeError as exc:
            if exc.status not in (NOT_FOUND, CONFLICT):
                raise
            print(f"{LOG} the {DEPLOY_LEASE} Lease was not released: {exc}")

    def _renew_until_stopped(self) -> None:
        while not self._stop.wait(LEASE_RENEW_SECONDS):
            try:
                self.renew()
            except (DeployError, KubeError, eks_token.TokenError) as exc:
                print(f"{LOG} the {DEPLOY_LEASE} Lease was not renewed: {exc}")

    def _read(self) -> dict[str, Any] | None:
        try:
            return kube().request("GET", f"{LEASE_PATH}/{DEPLOY_LEASE}")
        except KubeError as exc:
            if exc.status == NOT_FOUND:
                return None
            raise

    def _write(self, lease: Mapping[str, Any] | None, now: datetime, *, acquired: bool) -> None:
        stamp = _micro_time(now)
        spec = {**((lease or {}).get("spec") or {})}
        spec.update(holderIdentity=self.holder, leaseDurationSeconds=LEASE_SECONDS, renewTime=stamp)
        if acquired:
            spec["acquireTime"] = stamp
        metadata: dict[str, Any] = {"name": DEPLOY_LEASE, "namespace": PLATFORM_NAMESPACE}
        body = {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "spec": spec}
        if lease is None:
            written = kube().request("POST", LEASE_PATH, body={**body, "metadata": metadata})
        else:
            metadata["resourceVersion"] = lease["metadata"]["resourceVersion"]
            written = kube().request(
                "PUT", f"{LEASE_PATH}/{DEPLOY_LEASE}", body={**body, "metadata": metadata}
            )
        self._version = written["metadata"]["resourceVersion"]


def _expired(spec: Mapping[str, Any], now: datetime) -> bool:
    renewed = spec.get("renewTime") or spec.get("acquireTime")
    if not renewed:
        return True
    duration = timedelta(seconds=int(spec.get("leaseDurationSeconds") or 0))
    return datetime.fromisoformat(renewed) + duration <= now


def secrets_client(inputs: Mapping[str, Any]) -> Any:
    import boto3

    return boto3.client("secretsmanager", region_name=inputs["cluster"]["region"])


def unset_tenant_secrets(tenants: Iterable[Mapping[str, Any]], secretsmanager: Any) -> list[str]:
    """Return `<tenant>:<key>` for each tenant secret without an AWSCURRENT version."""
    unset = []
    for tenant in tenants:
        for key, arn in sorted((tenant.get("secrets") or {}).items()):
            stages = secretsmanager.describe_secret(SecretId=arn).get("VersionIdsToStages") or {}
            if not any("AWSCURRENT" in labels for labels in stages.values()):
                unset.append(f"{tenant['name']}:{key}")
    return unset


def mounted_secret_keys(providers: Path = OVERLAY) -> list[str]:
    """Return the secret key of every object a SecretProviderClass of the AWS overlay mounts."""
    keys: set[str] = set()
    for path in sorted(providers.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if document and document.get("kind") == "SecretProviderClass":
                for entry in yaml.safe_load(document["spec"]["parameters"]["objects"]):
                    keys.add(secret_key(entry["objectName"]))
    return sorted(keys)


def _has_value(arn: str, secretsmanager: Any) -> bool:
    stages = secretsmanager.describe_secret(SecretId=arn).get("VersionIdsToStages") or {}
    return any("AWSCURRENT" in labels for labels in stages.values())


def unset_secrets(keys: list[str], arns: Mapping[str, str], secretsmanager: Any) -> list[str]:
    """Return the keys whose secret has no AWSCURRENT version, which no pod could mount."""
    unset = []
    for key in keys:
        arn = arns.get(key)
        if not arn:
            raise DeployError(f"DEPLOY_INPUTS names no secret for {key}")
        if not _has_value(arn, secretsmanager):
            unset.append(key)
    return unset


TENANT_SECRET_KEYS = frozenset((*DEFAULT_SECRETS, *WEBHOOK_SECRETS, *GENERATED_SECRETS))


def platform_mounted_keys(mounted: list[str], arns: Mapping[str, str]) -> list[str]:
    """Return the mounted keys the platform secrets must cover.

    A tenant secret key the platform has no secret for mounts only in tenant namespaces, from each
    tenant's own secret, such as the token of each tenant's MCP gateway, so the platform deploys
    before any tenant is onboarded. tenant_omissions checks each tenant's own secrets.
    """
    return [key for key in mounted if key in arns or key not in TENANT_SECRET_KEYS]


def platform_omissions(inputs: Mapping[str, Any]) -> list[str]:
    """Return the platform secrets the overlay mounts that have no current value, for the render
    to leave out, so a deploy the management plane starts omits them as an operator's does."""
    arns = inputs.get("secrets") or {}
    if not arns:
        return []
    keys = platform_mounted_keys(mounted_secret_keys(), arns)
    unset = unset_secrets(keys, arns, secrets_client(inputs))
    for key in unset:
        print(f"{LOG} {key} has no value, so the pods that mount it start without it")
    return unset


def tenant_omissions(inputs: Mapping[str, Any]) -> list[str]:
    """Return the tenant secrets without a current value, for the render to leave out."""
    unset = unset_tenant_secrets(inputs.get("tenants") or [], secrets_client(inputs))
    for key in unset:
        tenant, _, name = key.partition(":")
        if name == REVIEW_SIGNING_KEY:
            print(
                f"{LOG} {key} has no value, so the review worker of {tenant} refuses to start "
                "while review signing is enabled. Write the key to the tenant's "
                "review-signing-key secret and add its public key to the trust root under tenant "
                f"{tenant}."
            )
        else:
            print(f"{LOG} {key} has no value, so the pods that mount it start without it")
    return unset


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    deploying = commands.add_parser("deploy")
    deploying.add_argument("--omit-secret", action="append", default=[], dest="omit_secrets")
    preflighting = commands.add_parser("preflight")
    for checked in (deploying, preflighting):
        checked.add_argument("--accept-unreplayable", action="store_true")
        checked.add_argument("--accept-lower-floor", action="store_true")
    restarting = commands.add_parser("restart")
    restarting.add_argument("deployments", nargs="+")
    commands.add_parser("check-policies")
    for command in ("scale-down", "scale-up", "check-stopped"):
        commands.add_parser(command).add_argument("deployments", nargs="+")
    commands.add_parser("teardown-tenant").add_argument("tenant")
    args = parser.parse_args(argv)

    inputs = json.loads(os.environ["DEPLOY_INPUTS"])
    fips = (inputs.get("platform_environment") or {}).get(FIPS_ENV_VAR, "")
    if str(fips).lower() == "true":
        os.environ.setdefault(FIPS_ENV_VAR, "true")
    with tempfile.TemporaryDirectory(prefix="eks-deployer-") as directory:
        kubeconfig = Path(directory) / "kubeconfig"
        write_kubeconfig(inputs["cluster"], kubeconfig)
        os.environ["KUBECONFIG"] = str(kubeconfig)
        use_cluster(inputs["cluster"])
        try:
            if args.command != "check-policies":
                inputs = with_registry_tenants(inputs, args.command)
            if args.command == "deploy":
                with DeployLease():
                    floor = check_release(
                        inputs,
                        accept_unreplayable=args.accept_unreplayable,
                        accept_lower_floor=args.accept_lower_floor,
                    )
                    omissions = [*platform_omissions(inputs), *tenant_omissions(inputs)]
                    deploy(inputs, [*args.omit_secrets, *omissions], floor)
            elif args.command == "preflight":
                check_release(
                    inputs,
                    accept_unreplayable=args.accept_unreplayable,
                    accept_lower_floor=args.accept_lower_floor,
                )
                preflight(inputs)
            elif args.command == "teardown-tenant":
                with DeployLease():
                    teardown_tenant(args.tenant, inputs)
            elif args.command == "restart":
                restart(args.deployments, inputs)
            elif args.command == "scale-down":
                report_running(scale_down(args.deployments, inputs))
            elif args.command == "scale-up":
                scale_up(args.deployments, inputs)
            elif args.command == "check-stopped":
                if report_running(running_pods(expand(args.deployments, inputs))):
                    return 1
            elif report_unselected():
                return 1
        except (DeployError, RenderError, KubeError, eks_token.TokenError) as exc:
            print(f"{LOG} {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
