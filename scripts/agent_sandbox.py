"""The agent-sandbox controller release, which starts every sandbox and builder pod from a claim.

The release manifest is third-party and never enters the repository. The eks-deployer image adds
it by the checksum docker/al2023/versions.env pins, and the local cluster setup downloads it and
checks it against the same pin. Both apply it server side, because its CRDs outgrow the annotation
a client-side apply writes, after setting the controller's image, placement, resources, and
security context.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any

NAMESPACE = "agent-sandbox-system"
DEPLOYMENT = "agent-sandbox-controller"
FIELD_MANAGER = "agentic-dev-platform"
CONTROLLER_UID = 65532
PART_OF = {"app.kubernetes.io/part-of": "agentic-dev-platform"}
RESOURCES = {
    "requests": {"cpu": "50m", "memory": "128Mi"},
    "limits": {"cpu": "500m", "memory": "512Mi"},
}


def configure(
    documents: Iterable[Mapping[str, Any]],
    *,
    image: str,
    node_selector: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return the release objects with the controller set to run as the platform runs its pods."""
    configured = []
    for document in documents:
        document = copy.deepcopy(dict(document))
        metadata = document.setdefault("metadata", {})
        if document.get("kind") == "Namespace" and metadata.get("name") == NAMESPACE:
            metadata["labels"] = {**(metadata.get("labels") or {}), **PART_OF}
        if document.get("kind") == "Deployment" and metadata.get("name") == DEPLOYMENT:
            _harden(document["spec"]["template"]["spec"], image, node_selector or {})
        configured.append(document)
    return configured


def _harden(spec: dict[str, Any], image: str, node_selector: Mapping[str, str]) -> None:
    spec["securityContext"] = {
        "runAsNonRoot": True,
        "runAsUser": CONTROLLER_UID,
        "runAsGroup": CONTROLLER_UID,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    if node_selector:
        spec["nodeSelector"] = dict(node_selector)
    for container in spec["containers"]:
        container["image"] = image
        container["resources"] = copy.deepcopy(RESOURCES)
        container["securityContext"] = {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }


def apply_args() -> list[str]:
    return [
        "apply",
        "--server-side",
        "--force-conflicts",
        f"--field-manager={FIELD_MANAGER}",
        "-f",
        "-",
    ]
