"""Deploy the in-cluster platform workloads to the local Kubernetes cluster.

The platform, OPA, and LiteLLM images are built through the build command the publisher uses,
loaded into the cluster the way K8S_IMAGE_LOAD names, and rolled out from the rendered
manifests. Every API and kubectl call names K8S_CONTEXT, so a workstation with several
clusters configured deploys to the one the settings select. After the rollout, the deployment
validation of every tenant runs as a Job, and its failures are printed without failing the deploy.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import platform
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from services import process
from services.integration.credentials import env_config_dir

from scripts.build_capacity import BUILD_CACHE_LIMIT
from scripts.config import Settings, get_settings
from scripts.docker_api import Docker, DockerError
from scripts.kube_api import Kube, KubeError

if TYPE_CHECKING:
    from services.integration.repositories import RepositoryRegistry

LOG = "[k8s]"
REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_SANDBOX_CACHE = Path.home() / ".cache" / "agentic-dev-platform"
AGENT_SANDBOX_RELEASE_URL = (
    "https://github.com/kubernetes-sigs/agent-sandbox/releases/download/"
    "{version}/sandbox-with-extensions.yaml"
)
AGENT_SANDBOX_DOWNLOAD_SECONDS = 60
AGENT_SANDBOX_ROLLOUT_SECONDS = 300
WORKER = "activity-worker"
DEPLOYMENTS = ("litellm", "inbound-webhook")
GATEWAY = "mcp-gateway"
REVIEW_WORKER = "review-worker"
ROLLOUT_SECONDS = 600
SERVICE_DELETE_SECONDS = 120
CRICTL_TIMEOUT = "120s"
_ARCHES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
_PROBES = ("startupProbe", "readinessProbe", "livenessProbe")

Runner = Callable[..., process.CompletedProcess[Any]]


def kubectl(settings: Settings, *args: str) -> list[str]:
    return ["kubectl", "--context", settings.k8s_context, *args]


def cluster(settings: Settings) -> Kube:
    return Kube.from_kubeconfig(settings.k8s_context)


def node_names(kube: Kube) -> list[str]:
    return [node["metadata"]["name"] for node in kube.list("node")]


def namespaced(settings: Settings, *args: str) -> list[str]:
    return kubectl(settings, "--namespace", settings.k8s_namespace, *args)


def tenants(*, root: Path | None = None) -> list[str]:
    """Return the local tenants, the folders of config/local/tenants/ with their settings files."""
    from scripts import env_file
    from scripts.local_tenants import TenantLayoutError, local_tenant_names

    try:
        return local_tenant_names(env_config_dir(root=root or env_file.CHECKOUT_ROOT))
    except TenantLayoutError as exc:
        raise SystemExit(f"{LOG} {exc}") from exc


def worker_tenant(settings: Settings, *, root: Path | None = None) -> str:
    """Return the tenant whose activity worker host tasks reach.

    That is TENANT, which a host task sets from its --tenant flag, or else the one local tenant.
    With two or more local tenants and no TENANT, the task is refused.
    """
    from scripts.local_tenants import TenantLayoutError, select_tenant

    try:
        return select_tenant(settings.tenant, tenants(root=root))
    except TenantLayoutError as exc:
        raise SystemExit(f"{LOG} {exc}") from exc


def in_worker_namespace(settings: Settings, *args: str) -> list[str]:
    """Address the activity worker of the tenant worker_tenant selects."""
    from scripts.tenant_render import worker_namespace

    return kubectl(settings, "--namespace", worker_namespace(worker_tenant(settings)), *args)


def in_review_namespace(settings: Settings, *args: str) -> list[str]:
    """Address the review worker of the tenant worker_tenant selects."""
    from scripts.tenant_render import review_namespace

    return kubectl(settings, "--namespace", review_namespace(worker_tenant(settings)), *args)


def worker_registry(settings: Settings, root: Path) -> RepositoryRegistry:
    """Load the repositories of the tenant whose activity worker host tasks reach.

    The tenant's bundle, config/local/tenants/<tenant>/repositories.yaml, names them.
    """
    from services.integration.credentials import ConfigError
    from services.integration.repositories import load_repository_registry

    from scripts.repositories_compose import registry_config_dir

    tenant = worker_tenant(settings, root=root)
    try:
        config_dir = registry_config_dir(tenant, root=root)
    except ConfigError as exc:
        raise SystemExit(f"{LOG} {exc}") from exc
    return load_repository_registry(settings, directory=config_dir)


def deployments(settings: Settings, *, root: Path | None = None) -> list[tuple[str, str]]:
    """Return each deployment the local cluster runs, by namespace and name.

    The render reads the checkout's platform directory, so this list does too and ignores
    PLATFORM_ENV_CONFIG_DIR.
    """
    from services.integration.credentials import env_config_dir

    from scripts import env_file
    from scripts.tenant_render import review_namespace, worker_namespace
    from scripts.webhook_eks_render import SLACK_POSTER, environment_runs_slack_poster

    root = root or env_file.CHECKOUT_ROOT
    platform: list[str] = list(DEPLOYMENTS)
    if environment_runs_slack_poster(env_config_dir(root=root)):
        platform.append(SLACK_POSTER)
    return [(settings.k8s_namespace, name) for name in platform] + [
        deployment
        for name in tenants(root=root)
        for deployment in (
            (worker_namespace(name), WORKER),
            (worker_namespace(name), GATEWAY),
            (review_namespace(name), REVIEW_WORKER),
        )
    ]


def exec_argv(settings: Settings, command: Sequence[str], *, tty: bool) -> list[str]:
    """Run command in the activity worker container of the running deployment."""
    flags = ["-it"] if tty else ["-i"]
    return in_worker_namespace(
        settings, "exec", *flags, f"deploy/{WORKER}", "-c", WORKER, "--", *command
    )


def one_off_argv(
    settings: Settings, deployment: Mapping[str, Any], command: Sequence[str], name: str
) -> list[str]:
    """Run command in a new pod built from the activity worker's pod template.

    The command runs even when the worker itself does not start, for example while the ticket
    store's remote is wrong, because the pod carries none of the worker's probes.
    """
    spec = copy.deepcopy(deployment["spec"]["template"]["spec"])
    worker = next(c for c in spec["containers"] if c["name"] == WORKER)
    for probe in _PROBES:
        worker.pop(probe, None)
    worker.update({"name": name, "args": list(command), "stdin": True, "stdinOnce": True})
    spec["containers"] = [worker]
    spec["restartPolicy"] = "Never"
    overrides = json.dumps({"apiVersion": "v1", "spec": spec}, separators=(",", ":"))
    return in_worker_namespace(
        settings,
        "run",
        name,
        "--rm",
        "-i",
        "--restart=Never",
        f"--image={worker['image']}",
        f"--overrides={overrides}",
        "--pod-running-timeout=5m",
    )


def run_one_off(
    settings: Settings, kube: Kube, command: Sequence[str], run: Runner = process.run
) -> int:
    from scripts.tenant_render import worker_namespace

    namespace = worker_namespace(worker_tenant(settings))
    deployment = kube.get("deployment", WORKER, namespace)
    if deployment is None:
        raise SystemExit(f"{LOG} {namespace} runs no {WORKER} deployment")
    argv = one_off_argv(settings, deployment, command, f"{WORKER}-one-off")
    return run(argv, timeout=process.LONG_COMMAND_TIMEOUT_SECONDS).returncode


def local_arch() -> str:
    machine = platform.machine().lower()
    if machine not in _ARCHES:
        raise SystemExit(f"{LOG} no image platform for the machine architecture {machine}")
    return _ARCHES[machine]


def image_registry(settings: Settings) -> str:
    return settings.k8s_image_load_target if settings.k8s_image_load == "registry" else ""


def image_ref(settings: Settings, name: str, build_id: str) -> str:
    registry = image_registry(settings)
    return f"{registry.rstrip('/')}/{name}:{build_id}" if registry else f"{name}:{build_id}"


def build_images(settings: Settings, build_id: str, run: Runner = process.run) -> list[str]:
    """Put the platform, OPA, and LiteLLM images into the local image store and return them.

    OPA and LiteLLM are pulled from the platform ECR when a signed image of these sources is
    published there, and the rest are built.
    """
    from scripts.image_reuse import reuse, reuse_source
    from scripts.k8s_render import LITELLM_IMAGE, OPA_IMAGE, PLATFORM_IMAGE
    from scripts.publish_platform_images import LITELLM, OPA, PLATFORM, build_locally

    arch = local_arch()
    images = [
        (PLATFORM, image_ref(settings, PLATFORM_IMAGE, build_id), {"AGENT_BUILD_ID": build_id}),
        (OPA, image_ref(settings, OPA_IMAGE, build_id), {}),
        (LITELLM, image_ref(settings, LITELLM_IMAGE, build_id), {}),
    ]
    published = {spec.name: (spec, image) for spec, image, _ in images if spec is not PLATFORM}
    reused = reuse(published, reuse_source(arch, LOG))
    build_locally([entry for entry in images if entry[0].name not in reused], arch, REPO_ROOT, run)
    return [image for _, image, _ in images]


def load_images(
    settings: Settings,
    images: Sequence[str],
    run: Runner = process.run,
    docker: Docker | None = None,
) -> None:
    """Make the images available to the cluster the way K8S_IMAGE_LOAD names."""
    method, target = settings.k8s_image_load, settings.k8s_image_load_target
    if method == "shared":
        return
    if not target:
        raise SystemExit(f"{LOG} K8S_IMAGE_LOAD={method} needs K8S_IMAGE_LOAD_TARGET")
    client = docker or Docker(timeout=process.LONG_COMMAND_TIMEOUT_SECONDS)
    for image in images:
        if method == "kind":
            argv = ["kind", "load", "docker-image", image, "--name", target]
            run(argv, timeout=process.LONG_COMMAND_TIMEOUT_SECONDS, check=True)
        else:
            client.push(image)


def _crictl(docker: Docker, node: str, *args: str) -> str:
    result = docker.exec(node, ["crictl", *args])
    if result.exit_code != 0:
        raise DockerError(
            f"crictl {args[0]} on node {node} exited {result.exit_code}: {result.stderr.strip()}"
        )
    return result.stdout


def warm_shared_images(
    settings: Settings,
    images: Sequence[str],
    kube: Kube | None = None,
    docker: Docker | None = None,
) -> None:
    """Pull each image by tag into every node of a cluster that reads the Docker image store.

    Docker Desktop's nodes reach the Docker image store through a mirror that resolves a tag but
    not a digest, so a pod that names an image by digest finds it only once a node holds it.
    """
    nodes = node_names(kube or cluster(settings))
    client = docker or Docker(timeout=process.LONG_COMMAND_TIMEOUT_SECONDS)
    for node in nodes:
        for image in images:
            _crictl(client, node, "pull", image)


def _build_tag(reference: str, names: frozenset[str]) -> str | None:
    """Return the tag of a reference to one of the platform's build images, or None."""
    repository, _, tag = reference.rpartition(":")
    if not repository or "/" in tag:
        return None
    return tag if repository.rsplit("/", 1)[-1] in names else None


def _node_build_images(
    node: str, names: frozenset[str], keep: frozenset[str], docker: Docker
) -> list[str]:
    """Return the IDs of the node's build images that no kept build tags and no container uses."""
    listed = _crictl(docker, node, "images", "-o", "json")
    containers = _crictl(docker, node, "ps", "-a", "-o", "json")
    used = {container["imageRef"] for container in json.loads(containers)["containers"]}
    stale = []
    for image in json.loads(listed)["images"]:
        tags = [_build_tag(reference, names) for reference in image.get("repoTags") or []]
        if tags and None not in tags and not keep & set(tags) and image["id"] not in used:
            stale.append(image["id"])
    return stale


def _build_names() -> frozenset[str]:
    from scripts.k8s_render import LITELLM_IMAGE, OPA_IMAGE, PLATFORM_IMAGE

    return frozenset({PLATFORM_IMAGE, OPA_IMAGE, LITELLM_IMAGE})


def _images(value: Any) -> Iterator[str]:
    """Yield every image an object names at any depth, as the jsonpath `..image` does."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "image" and isinstance(item, str):
                yield item
            else:
                yield from _images(item)
    elif isinstance(value, list):
        for item in value:
            yield from _images(item)


def live_builds(kube: Kube) -> set[str]:
    """Return the builds whose images the cluster's deployments and cron jobs name."""
    try:
        workloads = [*kube.list("deployment"), *kube.list("cronjob")]
    except KubeError:
        return set()
    names = _build_names()
    return {tag for image in _images(workloads) if (tag := _build_tag(image, names))}


def prune_build_images(
    settings: Settings,
    keep: Iterable[str],
    kube: Kube | None = None,
    docker: Docker | None = None,
) -> None:
    """Remove the platform build images of other builds, the dangling images, and old build cache.

    The host keeps the tags of the kept builds, and each node of a cluster that reads the Docker
    image store or loads images through kind keeps them and every image a container uses. Each
    reload pulls a new build into the nodes, which nothing else removes. The build cache is pruned
    least recently used first down to BUILD_CACHE_LIMIT, so the layers of the last builds stay.
    """
    names = _build_names()
    kept = frozenset(keep)
    client = docker or Docker(timeout=process.LONG_COMMAND_TIMEOUT_SECONDS)
    listed = [tag for image in client.images() for tag in image.get("RepoTags") or []]
    stale = [ref for ref in listed if (tag := _build_tag(ref, names)) and tag not in kept]
    for reference in stale:
        try:
            client.remove_image(reference)
        except DockerError as exc:
            print(f"{LOG} kept {reference}: {exc}")
    if settings.k8s_image_load in ("shared", "kind"):
        for node in node_names(kube or cluster(settings)):
            ids = _node_build_images(node, names, kept, client)
            if ids:
                client.exec(node, ["crictl", "--timeout", CRICTL_TIMEOUT, "rmi", *ids])
    client.prune_images()
    client.prune_build_cache(max_used_space=BUILD_CACHE_LIMIT)
    print(f"{LOG} removed {len(stale)} host build image tag(s) of builds other than {sorted(kept)}")


def rendered(settings: Settings, build_id: str, compose_files: Sequence[str]) -> list[dict]:
    from scripts.cluster_env import compose_config, compose_network
    from scripts.env_file import platform_env_values
    from scripts.k8s_render import RenderInputs, render

    return render(
        RenderInputs(
            settings=settings,
            env=platform_env_values(),
            network=compose_network(compose_config(list(compose_files))),
            build_id=build_id,
            image_registry=image_registry(settings),
            root=REPO_ROOT,
        )
    )


def apply(settings: Settings, documents: Sequence[dict], run: Runner = process.run) -> None:
    from scripts.eks_render import workloads_last
    from scripts.k8s_render import dump

    run(
        kubectl(settings, "apply", "-f", "-"),
        input=dump(workloads_last(documents)),
        text=True,
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        check=True,
    )


def _service_ports(service: Mapping[str, Any]) -> set[tuple[int, str]]:
    return {
        (port["port"], port.get("protocol", "TCP"))
        for port in (service.get("spec") or {}).get("ports") or []
    }


def replace_moved_load_balancers(settings: Settings, documents: Sequence[dict], kube: Kube) -> None:
    """Delete each live LoadBalancer Service whose rendered ports differ, so the apply recreates it.

    Docker Desktop publishes a LoadBalancer Service's ports on the host when the Service is
    created, and keeps the host on the old port after an in-place port change.
    """
    for document in documents:
        if document["kind"] != "Service" or document["spec"].get("type") != "LoadBalancer":
            continue
        name = document["metadata"]["name"]
        namespace = document["metadata"].get("namespace") or settings.k8s_namespace
        live = kube.get("service", name, namespace)
        if live is None or _service_ports(live) == _service_ports(document):
            continue
        kube.delete("service", name, namespace, wait=SERVICE_DELETE_SECONDS)
        print(f'{LOG} service "{name}" deleted, because its ports changed', flush=True)


class AgentSandboxReleaseError(RuntimeError):
    """The release manifest could not be fetched as pinned."""


def fetch_agent_sandbox(version: str, sha256: str, cache: Path) -> Path:
    """Return the cached release manifest of the version, downloading it when absent."""
    path = cache / f"agent-sandbox-{version}.yaml"
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
        return path
    import httpx

    url = AGENT_SANDBOX_RELEASE_URL.format(version=version)
    response = httpx.get(url, timeout=AGENT_SANDBOX_DOWNLOAD_SECONDS, follow_redirects=True)
    response.raise_for_status()
    body = response.content
    digest = hashlib.sha256(body).hexdigest()
    if digest != sha256:
        raise AgentSandboxReleaseError(f"{url} has sha256 {digest}, not the pinned {sha256}")
    cache.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def install_agent_sandbox(
    settings: Settings, kube: Kube, run: Runner = process.run, cache: Path = AGENT_SANDBOX_CACHE
) -> None:
    """Install the pinned agent-sandbox controller release, which the sandbox claims need."""
    import yaml

    from scripts import agent_sandbox, base_versions

    pins = base_versions.load()
    path = fetch_agent_sandbox(
        pins["AGENT_SANDBOX_VERSION"], pins["AGENT_SANDBOX_MANIFEST_SHA256"], cache
    )
    release = [document for document in yaml.safe_load_all(path.read_text()) if document]
    configured = agent_sandbox.configure(release, image=pins["AGENT_SANDBOX_CONTROLLER_IMAGE"])
    run(
        kubectl(settings, *agent_sandbox.apply_args()),
        input=json.dumps({"apiVersion": "v1", "kind": "List", "items": configured}),
        text=True,
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        check=True,
    )
    kube.wait_rollout(
        agent_sandbox.DEPLOYMENT, agent_sandbox.NAMESPACE, AGENT_SANDBOX_ROLLOUT_SECONDS
    )


def roll(settings: Settings, kube: Kube) -> None:
    """Wait for each deployment to roll out the applied manifests and become ready.

    The renderer stamps each pod template with a digest of the images and generated config,
    so the apply itself rolls a deployment whose inputs changed.
    """
    from scripts.eks_render import termination_grace

    for namespace, name in deployments(settings):
        seconds = ROLLOUT_SECONDS + termination_grace(kube.get("deployment", name, namespace))
        print(f"{LOG} {namespace}: {kube.wait_rollout(name, namespace, seconds)}", flush=True)


def delete_retired(settings: Settings, kube: Kube) -> None:
    """Delete the objects a deployment rendered before tenants, which an apply does not prune."""
    from scripts.k8s_render import RETIRED_PLATFORM_REVIEW_OBJECTS
    from scripts.tenant_render import PLATFORM_NAMESPACE, RETIRED, SANDBOX_NAMESPACE

    moved = {
        PLATFORM_NAMESPACE: settings.k8s_namespace,
        SANDBOX_NAMESPACE: settings.openhands_sandbox_namespace,
    }
    for kind, namespace, name in (*RETIRED, *RETIRED_PLATFORM_REVIEW_OBJECTS):
        if kind == "namespace":
            name = moved.get(name, name)
        # A workstation cluster serves no SecretProviderClass, and its delete finds nothing.
        if kube.delete(kind, name, moved.get(namespace, namespace)):
            print(f'{LOG} {kind} "{name}" deleted')


KEPT_KINDS = frozenset(
    {"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}
)


def removable(documents: Sequence[dict], *, volumes: bool) -> list[dict]:
    """Return the resources a delete removes, keeping the namespaces and, unless asked, volumes.

    A PersistentVolume bound to a kept claim holds its pv-protection finalizer until the claim
    goes, so a delete that keeps the claims keeps their volumes too. The admission policies and
    their bindings stay too: before Kubernetes 1.38 the API server stops a ConfigMap param
    informer once no binding references it and reuses it stopped when a binding returns, so every
    binding then denies with no params found (kubernetes/kubernetes#133827).
    """
    kept = KEPT_KINDS if volumes else KEPT_KINDS | {"PersistentVolumeClaim", "PersistentVolume"}
    return [document for document in documents if document["kind"] not in kept]


def refuse_invalid_bundles(names: Sequence[str]) -> None:
    """Refuse to deploy while a tenant's worker would refuse its bundle and fail to start."""
    from scripts.tenant_config import local_bundle_problems

    refused = {name: problems for name in names if (problems := local_bundle_problems(name))}
    if refused:
        raise SystemExit(
            "\n".join(
                f"{LOG} tenant {name} is not deployed, because its worker would refuse "
                f"config/local/tenants/{name}/. {problems}"
                for name, problems in refused.items()
            )
        )


def credential_secrets(settings: Settings) -> list[dict]:
    """Return the aws-credentials Secrets inv aws-login writes, which no rendered manifest holds."""
    from scripts.aws_login import (
        CREDENTIALS_OBJECT,
        credential_namespaces,
        retired_credential_namespaces,
    )

    return [
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": CREDENTIALS_OBJECT, "namespace": namespace},
        }
        for namespace in [
            *credential_namespaces(settings),
            *retired_credential_namespaces(settings),
        ]
    ]


def delete(
    settings: Settings, documents: Sequence[dict], *, volumes: bool, run: Runner = process.run
) -> None:
    """Delete the rendered resources, and with ``volumes`` the session credentials as well."""
    from scripts.k8s_render import dump

    removed = removable(documents, volumes=volumes)
    if volumes:
        removed = [*removed, *credential_secrets(settings)]
    manifest = dump(removed)
    if volumes:
        # A worker pod drains for its termination grace period, longer than the delete waits,
        # and its workspace claim stays until it goes. A delete with the volumes discards the
        # workspaces, so it stops the pods at once instead of letting them drain, once their
        # controllers are gone and cannot start them again.
        run(
            kubectl(settings, "delete", "--ignore-not-found", "--wait=false", "-f", "-"),
            input=manifest,
            text=True,
            timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
            check=True,
        )
        for namespace in workload_namespaces(removed):
            run(
                kubectl(
                    settings,
                    "-n",
                    namespace,
                    "wait",
                    "--for=delete",
                    POD_CONTROLLER_KINDS,
                    "-l",
                    PLATFORM_SELECTOR,
                    f"--timeout={POD_CONTROLLER_WAIT_SECONDS}s",
                ),
                timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
                check=True,
            )
            run(
                kubectl(
                    settings,
                    "-n",
                    namespace,
                    "delete",
                    "pods",
                    "-l",
                    PLATFORM_SELECTOR,
                    "--ignore-not-found",
                    "--grace-period=0",
                    "--force",
                ),
                timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
                check=True,
            )
    run(
        kubectl(settings, "delete", "--ignore-not-found", "-f", "-"),
        input=manifest,
        text=True,
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        check=True,
    )


WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"})
POD_CONTROLLER_KINDS = "replicaset,statefulset,daemonset,job"
POD_CONTROLLER_WAIT_SECONDS = 300
PLATFORM_SELECTOR = "app.kubernetes.io/part-of=agentic-dev-platform"


def workload_namespaces(documents: Sequence[dict]) -> list[str]:
    return sorted(
        {
            document["metadata"]["namespace"]
            for document in documents
            if document["kind"] in WORKLOAD_KINDS and document.get("metadata", {}).get("namespace")
        }
    )


def scale(settings: Settings, kube: Kube, replicas: int) -> None:
    for namespace, name in deployments(settings):
        kube.scale("deployment", name, namespace, replicas)


def suspend_cron_jobs(settings: Settings, kube: Kube) -> None:
    """Suspend the stack's CronJobs, which the manifests resume on the next apply."""
    namespaces = {settings.k8s_namespace, *(namespace for namespace, _ in deployments(settings))}
    for namespace in sorted(namespaces):
        for cron_job in kube.list("cronjob", namespace):
            name = cron_job["metadata"]["name"]
            kube.patch("cronjob", name, namespace, {"spec": {"suspend": True}})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("reload", "deploy", "delete", "stop", "one-off"))
    parser.add_argument("--build-id", default="")
    parser.add_argument("--compose-file", action="append", default=[], dest="compose_files")
    parser.add_argument("--volumes", action="store_true", help="Delete the workspace volume.")
    parser.add_argument(
        "--keep-build",
        action="append",
        default=[],
        help="A build whose images a reload keeps beside its own, such as the outgoing build.",
    )
    parser.add_argument("command", nargs="*", help="The one-off command, after --.")
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.action not in ("stop", "one-off") and not args.build_id:
        parser.error(f"{args.action} needs --build-id")
    try:
        return _act(settings, args)
    except KubeError as exc:
        print(f"{LOG} {exc}", file=sys.stderr)
        return 1


def _act(settings: Settings, args: argparse.Namespace) -> int:
    if args.action == "one-off":
        return run_one_off(settings, cluster(settings), args.command)
    if args.action == "stop":
        kube = cluster(settings)
        scale(settings, kube, 0)
        suspend_cron_jobs(settings, kube)
        return 0
    if args.action in ("reload", "deploy"):
        refuse_invalid_bundles(tenants())
    documents = rendered(settings, args.build_id, args.compose_files)
    if args.action == "delete":
        delete(settings, documents, volumes=args.volumes)
        return 0
    kube = cluster(settings)
    running: set[str] = set()
    if args.action == "reload":
        running = live_builds(kube)
        images = build_images(settings, args.build_id)
        load_images(settings, images)
    install_agent_sandbox(settings, kube)
    replace_moved_load_balancers(settings, documents, kube)
    apply(settings, documents)
    delete_retired(settings, kube)
    roll(settings, kube)
    print(f"{LOG} {settings.k8s_context}/{settings.k8s_namespace} runs build {args.build_id}")
    if args.action == "reload":
        try:
            prune_build_images(settings, {args.build_id, *args.keep_build, *running}, kube)
        except Exception as exc:  # noqa: BLE001  a failed prune leaves the deployed build running
            print(f"{LOG} could not remove the images of other builds: {exc}")
    from scripts.validation_job import report_after_rollout

    report_after_rollout(kube, settings.k8s_namespace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
