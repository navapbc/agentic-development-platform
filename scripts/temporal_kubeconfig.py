"""Write the kubeconfig the local Temporal server reviews pods' service account tokens with.

The local Temporal server runs in Compose, outside the cluster, and reaches the Docker Desktop API
server at K8S_COMPOSE_ADDRESS. This applies the token reviewers ClusterRole and the
temporal-token-review service account, which may only create tokenreviews, waits for the
account's token, and writes a kubeconfig holding the API server's address, its CA, and that token
to the state directory the Compose server mounts. The server reads the kubeconfig at the first
review that finds it, so this may run after the server starts.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from services import process

from scripts.config import get_settings
from scripts.k8s_cluster import kubectl

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = (
    REPO_ROOT / "deploy" / "kubernetes" / "token-reviewers.yaml",
    REPO_ROOT / "deploy" / "kubernetes" / "local" / "temporal-token-review.yaml",
)
NAMESPACE = "agentic-dev-platform"
REVIEWER_CREDENTIAL_NAME = "temporal-token-review"
CONTEXT = "temporal-token-review"
TOKEN_WAIT_SECONDS = 60.0
KUBECTL_TIMEOUT_SECONDS = 60.0
LOG = "[temporal-kubeconfig]"


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "agentic-dev-platform" / "temporal-token-review"


def compose_kubeconfig(
    *, server: str, ca_data: str, token: str, compose_address: str
) -> dict[str, Any]:
    """Return a kubeconfig that reaches `server` at the Compose address and verifies its name.

    An API server named by an address is verified under localhost, which the Docker Desktop API
    server certificate names.
    """
    url = urlsplit(server)
    host = url.hostname or ""
    try:
        ipaddress.ip_address(host)
        server_name = "localhost"
    except ValueError:
        server_name = host
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": CONTEXT,
        "contexts": [{"name": CONTEXT, "context": {"cluster": CONTEXT, "user": CONTEXT}}],
        "clusters": [
            {
                "name": CONTEXT,
                "cluster": {
                    "server": f"https://{compose_address}:{url.port or 443}",
                    "certificate-authority-data": ca_data,
                    "tls-server-name": server_name,
                },
            }
        ],
        "users": [{"name": CONTEXT, "user": {"token": token}}],
    }


def write_kubeconfig(config: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle, sort_keys=False)
    path.chmod(0o600)


def _kubectl_json(settings: Any, *args: str) -> dict[str, Any]:
    result = process.run(
        kubectl(settings, *args, "-o", "json"),
        timeout=KUBECTL_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def _token(settings: Any) -> str:
    deadline = time.monotonic() + TOKEN_WAIT_SECONDS
    while True:
        secret = _kubectl_json(
            settings, "--namespace", NAMESPACE, "get", "secret", REVIEWER_CREDENTIAL_NAME
        )
        token = (secret.get("data") or {}).get("token", "")
        if token:
            return base64.b64decode(token).decode("utf-8")
        if time.monotonic() >= deadline:
            raise SystemExit(
                f"{LOG} the cluster wrote no token to secret "
                f"{NAMESPACE}/{REVIEWER_CREDENTIAL_NAME} within {TOKEN_WAIT_SECONDS:.0f} seconds"
            )
        time.sleep(1.0)


def main() -> None:
    settings = get_settings()
    for manifest in MANIFESTS:
        process.run(
            kubectl(settings, "apply", "-f", str(manifest)),
            timeout=KUBECTL_TIMEOUT_SECONDS,
            check=True,
        )
    view = _kubectl_json(settings, "config", "view", "--minify", "--raw")
    [cluster] = view["clusters"]
    path = state_dir() / "kubeconfig"
    write_kubeconfig(
        compose_kubeconfig(
            server=cluster["cluster"]["server"],
            ca_data=cluster["cluster"]["certificate-authority-data"],
            token=_token(settings),
            compose_address=settings.k8s_compose_address,
        ),
        path,
    )
    print(f"{LOG} wrote {path}")


if __name__ == "__main__":
    main()
