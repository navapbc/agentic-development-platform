"""Tag each image a deploy runs `deployed-<tag>`, which the repository lifecycle keeps.

The lifecycle policy of each repository the `ecr` module creates keeps the newest images by
architecture tag, so publishes alone could expire the image a deployment still runs, and its
pods could not start again. A rule ahead of those keeps the newest `deployed-*` images, and an
image a higher rule matches is never expired by a lower one. `inv platform-deploy`,
`inv temporal-deploy`, and `inv eks-deploy` tag each image they deploy once the deploy succeeds.
A reference outside the session's registry, such as a public image, is left alone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from botocore.exceptions import ClientError

PREFIX = "deployed-"
_TAG_LIMIT = 128
_REFERENCE = re.compile(
    r"^(?P<account>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com/"
    r"(?P<repository>[^:@]+)(?::(?P<tag>[\w][\w.-]*))?@(?P<digest>sha256:[0-9a-f]{64})$"
)
_MEDIA_TYPES = [
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
]
_EXISTING = frozenset({"ImageAlreadyExistsException", "ImageTagAlreadyExistsException"})


def references_in(value: Any) -> Iterator[str]:
    """Yield each ECR image reference pinned by digest anywhere in a JSON-like value."""
    if isinstance(value, str):
        if _REFERENCE.match(value):
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from references_in(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from references_in(item)


def task_definitions_in(value: Any) -> Iterator[str]:
    """Yield the value of every `task_definition` or `*_task_definition` key in a deploy output."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("task_definition") and isinstance(item, str):
                yield item
            else:
                yield from task_definitions_in(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from task_definitions_in(item)


def task_definition_images(ecs: Any, task_definitions: Iterable[str]) -> list[str]:
    """Return the images of the task definitions' containers and any images their settings name.

    The eks-deployer's DEPLOY_INPUTS setting names every image the EKS deploy runs.
    """
    images: list[str] = []
    for arn in sorted(set(task_definitions)):
        definition = ecs.describe_task_definition(taskDefinition=arn)["taskDefinition"]
        for container in definition["containerDefinitions"]:
            images.append(container["image"])
            for setting in container.get("environment") or []:
                if setting["value"].startswith(("{", "[")):
                    try:
                        images.extend(references_in(json.loads(setting["value"])))
                    except ValueError:
                        continue
    return images


def deployed_tag(reference: str) -> str:
    match = _REFERENCE.match(reference)
    if match is None:
        raise ValueError(f"{reference} is not an ECR image reference pinned by digest")
    tag = match["tag"] or match["digest"].removeprefix("sha256:")[:12]
    return f"{PREFIX}{tag}"[:_TAG_LIMIT]


def protect(ecr: Any, references: Iterable[str], log: str) -> list[str]:
    """Tag each reference of the client's account and region, returning the references tagged.

    A reference whose image no longer exists is named and skipped, since a deploy that ran it
    has already succeeded.
    """
    region = ecr.meta.region_name
    tagged: list[str] = []
    for reference in sorted(set(references)):
        match = _REFERENCE.match(reference)
        if match is None or match["region"] != region:
            continue
        repository, digest = match["repository"], match["digest"]
        identity = {"registryId": match["account"], "repositoryName": repository}
        images = ecr.batch_get_image(
            **identity, imageIds=[{"imageDigest": digest}], acceptedMediaTypes=_MEDIA_TYPES
        )["images"]
        if not images:
            print(f"{log} {reference} is no longer in its repository, so it is not tagged")
            continue
        try:
            ecr.put_image(
                **identity,
                imageManifest=images[0]["imageManifest"],
                imageManifestMediaType=images[0]["imageManifestMediaType"],
                imageTag=deployed_tag(reference),
                imageDigest=digest,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in _EXISTING:
                raise
        tagged.append(reference)
    if tagged:
        print(f"{log} tagged {len(tagged)} deployed image(s) {PREFIX}<tag>, which ECR keeps")
    return tagged
