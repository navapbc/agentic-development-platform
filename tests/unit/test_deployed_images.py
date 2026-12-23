from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError
from scripts import deployed_images

REGISTRY = "111111111111.dkr.ecr.us-east-1.amazonaws.com"
DIGEST = "sha256:" + "a" * 64
PLATFORM = f"{REGISTRY}/agentic-platform/platform:0.3.0-abc-arm64@{DIGEST}"


class _Ecr:
    def __init__(self, *, missing: frozenset[str] = frozenset(), existing: bool = False) -> None:
        self.meta = SimpleNamespace(region_name="us-east-1")
        self.missing = missing
        self.existing = existing
        self.put: list[dict[str, Any]] = []

    def batch_get_image(self, **request: Any) -> dict[str, Any]:
        if request["repositoryName"] in self.missing:
            return {"images": []}
        return {"images": [{"imageManifest": "{}", "imageManifestMediaType": "index"}]}

    def put_image(self, **request: Any) -> None:
        if self.existing:
            error = {"Error": {"Code": "ImageAlreadyExistsException", "Message": "exists"}}
            raise ClientError(error, "PutImage")
        self.put.append(request)


def test_the_deploy_inputs_name_every_pinned_image_of_the_registry() -> None:
    inputs = {
        "images": {"platform": PLATFORM, "public": f"public.ecr.aws/x/y@{DIGEST}"},
        "runtime_images": [f"{REGISTRY}/agentic-platform/checks-go@{DIGEST}"],
        "unpinned": f"{REGISTRY}/agentic-platform/opa:1.23.3-arm64",
    }

    assert sorted(deployed_images.references_in(inputs)) == [
        f"{REGISTRY}/agentic-platform/checks-go@{DIGEST}",
        PLATFORM,
    ]


def test_each_deployed_image_gains_a_deployed_tag_of_its_own_tag_or_digest(capsys) -> None:
    ecr = _Ecr()
    untagged = f"{REGISTRY}/agentic-platform/checks-go@{DIGEST}"
    elsewhere = f"111111111111.dkr.ecr.us-west-2.amazonaws.com/agentic-platform/x@{DIGEST}"

    tagged = deployed_images.protect(ecr, [PLATFORM, untagged, elsewhere, PLATFORM], "[deploy]")

    assert tagged == [untagged, PLATFORM]
    assert [(put["repositoryName"], put["imageTag"]) for put in ecr.put] == [
        ("agentic-platform/checks-go", "deployed-aaaaaaaaaaaa"),
        ("agentic-platform/platform", "deployed-0.3.0-abc-arm64"),
    ]
    assert ecr.put[0]["imageDigest"] == DIGEST
    assert "tagged 2 deployed image(s)" in capsys.readouterr().out


def test_an_image_already_tagged_counts_as_tagged() -> None:
    assert deployed_images.protect(_Ecr(existing=True), [PLATFORM], "[deploy]") == [PLATFORM]


def test_an_image_gone_from_its_repository_is_named_and_skipped(capsys) -> None:
    ecr = _Ecr(missing=frozenset({"agentic-platform/platform"}))

    assert deployed_images.protect(ecr, [PLATFORM], "[deploy]") == []
    assert f"{PLATFORM} is no longer in its repository" in capsys.readouterr().out


def test_a_deploy_output_names_each_task_definition_it_moves() -> None:
    output = {
        "tasks": {"db-migrate": {"task_definition": "arn:td/migrate:3"}},
        "services": {"otel": {"task_definition": "arn:td/otel:5", "count": 1}},
        "server_task_definition": "arn:td/server:10",
    }

    assert sorted(deployed_images.task_definitions_in(output)) == [
        "arn:td/migrate:3",
        "arn:td/otel:5",
        "arn:td/server:10",
    ]


def test_a_reference_that_is_not_pinned_has_no_deployed_tag() -> None:
    with pytest.raises(ValueError, match="pinned by digest"):
        deployed_images.deployed_tag(f"{REGISTRY}/agentic-platform/opa:1.23.3-arm64")
