"""Building, attaching, and listing the in-toto provenance statement of an image."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess

import httpx
import pytest
from scripts import provenance
from services.integration import oci_referrers

REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
REPOSITORY = "agentic-platform/semgrep"
IMAGE_DIGEST = "sha256:" + "a" * 64
IMAGE = f"{REGISTRY}/{REPOSITORY}@{IMAGE_DIGEST}"
IMAGE_MANIFEST = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json"}'
EMPTY_DIGEST = "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
CLAIMS = {
    "iss": "https://token.actions.githubusercontent.com",
    "repository": "example-org/agentic-development-platform",
    "repository_id": "912345678",
    "ref": "refs/tags/v0.3.0",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "workflow_ref": (
        "example-org/agentic-development-platform/.github/workflows/publish-images.yml@refs/tags/v0.3.0"
    ),
    "job_workflow_ref": (
        "example-org/agentic-development-platform/.github/workflows/sign-provenance.yml"
        "@refs/tags/v0.3.0"
    ),
    "runner_environment": "github-hosted",
}


def _token(claims: dict[str, str]) -> str:
    def part(value: dict[str, str]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2lnbmF0dXJl"


def test_the_statement_names_the_image_digest_and_the_token_claims() -> None:
    statement = provenance.statement(
        IMAGE, provenance.token_claims(_token(CLAIMS)), "https://github.com"
    )

    assert statement == {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": f"{REGISTRY}/{REPOSITORY}", "digest": {"sha256": "a" * 64}}],
        "predicateType": "https://slsa.dev/provenance/v1",
        "predicate": {
            "buildDefinition": {
                "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                "externalParameters": {
                    "workflow": {
                        "ref": "refs/tags/v0.3.0",
                        "repository": "https://github.com/example-org/agentic-development-platform",
                        "path": ".github/workflows/publish-images.yml",
                    }
                },
                "internalParameters": {
                    "github": {
                        "repository_id": "912345678",
                        "runner_environment": "github-hosted",
                        "workflow_ref": CLAIMS["workflow_ref"],
                        "job_workflow_ref": CLAIMS["job_workflow_ref"],
                    }
                },
                "resolvedDependencies": [
                    {
                        "uri": (
                            "git+https://github.com/example-org/agentic-development-platform"
                            "@refs/tags/v0.3.0"
                        ),
                        "digest": {"gitCommit": "0123456789abcdef0123456789abcdef01234567"},
                    }
                ],
            },
            "runDetails": {
                "builder": {
                    "id": (
                        "https://github.com/example-org/agentic-development-platform/.github/"
                        "workflows/sign-provenance.yml@refs/tags/v0.3.0"
                    )
                }
            },
        },
    }


@pytest.mark.parametrize("claim", ["job_workflow_ref", "runner_environment"])
def test_a_token_without_a_required_claim_is_refused_by_name(claim: str) -> None:
    claims = {name: value for name, value in CLAIMS.items() if name != claim}

    with pytest.raises(provenance.ProvenanceError, match=claim):
        provenance.statement(IMAGE, claims, "https://github.com")


class _Registry:
    """Answer the OCI distribution calls for one repository, holding the blobs and manifests."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[str, bytes] = {IMAGE_DIGEST: IMAGE_MANIFEST}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == "Basic dG9rZW4="
        base = f"/v2/{REPOSITORY}"
        path = request.url.path
        if request.method == "GET" and path.startswith(f"{base}/manifests/"):
            body = self.manifests[path.rsplit("/", 1)[1]]
            media_type = json.loads(body)["mediaType"]
            return httpx.Response(200, content=body, headers={"Content-Type": media_type})
        if request.method == "POST" and path == f"{base}/blobs/uploads/":
            return httpx.Response(202, headers={"Location": f"{base}/blobs/uploads/session-1"})
        if request.method == "PUT" and path == f"{base}/blobs/uploads/session-1":
            self.blobs[request.url.params["digest"]] = request.content
            return httpx.Response(201)
        if request.method == "PUT" and path.startswith(f"{base}/manifests/"):
            reference = path.rsplit("/", 1)[1]
            self.manifests[reference] = request.content
            digest = "sha256:" + hashlib.sha256(request.content).hexdigest()
            return httpx.Response(201, headers={"Docker-Content-Digest": digest})
        return httpx.Response(405)


def test_the_statement_is_pushed_as_an_untagged_artifact_whose_subject_is_the_image() -> None:
    registry = _Registry()
    client = httpx.Client(transport=httpx.MockTransport(registry))
    statement = provenance.statement(IMAGE, CLAIMS, "https://github.com")

    artifact = provenance.attach(IMAGE, statement, "dG9rZW4=", client)

    manifest_puts = [
        request
        for request in registry.requests
        if request.method == "PUT" and "/manifests/" in request.url.path
    ]
    assert len(manifest_puts) == 1
    body = manifest_puts[0].content
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    assert manifest_puts[0].url.path == f"/v2/{REPOSITORY}/manifests/{digest}"
    assert manifest_puts[0].headers["Content-Type"] == "application/vnd.oci.image.manifest.v1+json"
    assert artifact == f"{REGISTRY}/{REPOSITORY}@{digest}"
    manifest = json.loads(body)
    assert manifest["artifactType"] == "application/vnd.in-toto+json"
    assert manifest["subject"] == {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": IMAGE_DIGEST,
        "size": len(IMAGE_MANIFEST),
    }
    assert manifest["config"] == {
        "mediaType": "application/vnd.oci.empty.v1+json",
        "digest": EMPTY_DIGEST,
        "size": 2,
    }
    [layer] = manifest["layers"]
    assert layer["mediaType"] == "application/vnd.in-toto+json"
    assert json.loads(registry.blobs[layer["digest"]]) == statement
    assert layer["size"] == len(registry.blobs[layer["digest"]])
    assert registry.blobs[EMPTY_DIGEST] == b"{}"


def test_the_referrer_listing_follows_pagination_and_keeps_only_statements() -> None:
    statement_one = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": "application/vnd.in-toto+json",
        "digest": "sha256:" + "1" * 64,
        "size": 586,
    }
    statement_two = {**statement_one, "digest": "sha256:" + "2" * 64}
    signature = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": "application/vnd.cncf.notary.signature",
        "digest": "sha256:" + "3" * 64,
        "size": 1204,
    }
    pages = {
        "": (
            [statement_one, signature],
            f'</v2/{REPOSITORY}/referrers/{IMAGE_DIGEST}?last=x>; rel="next"',
        ),
        "x": ([signature, statement_two], ""),
    }
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == f"/v2/{REPOSITORY}/referrers/{IMAGE_DIGEST}"
        manifests, link = pages[request.url.params.get("last", "")]
        index = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": manifests,
        }
        return httpx.Response(200, json=index, headers={"Link": link} if link else {})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    found = oci_referrers.referrers(IMAGE, "dG9rZW4=", client)

    assert found == [statement_one, statement_two]
    assert len(requests) == 2
    assert requests[0].url.params["artifactType"] == "application/vnd.in-toto+json"


def test_the_command_attaches_and_signs_one_statement_per_image(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from scripts import image_signing, publish_platform_images
    from scripts.docker_api import Completed
    from services.orchestration.gates import registry_auth
    from tests.unit._docker_client_fake import FakeDocker

    registry = _Registry()
    client = httpx.Client(transport=httpx.MockTransport(registry))
    monkeypatch.setattr(provenance.httpx, "Client", lambda **_: client)
    monkeypatch.setattr(registry_auth, "ecr_token", lambda account, region: "dG9rZW4=")
    ecr = SimpleNamespace(
        get_authorization_token=lambda: {
            "authorizationData": [{"authorizationToken": base64.b64encode(b"AWS:pw").decode()}]
        }
    )
    credentials = SimpleNamespace(access_key="AKIA", secret_key="secret", token="session")
    session = SimpleNamespace(
        region_name="us-east-1",
        client=lambda name: ecr,
        get_credentials=lambda: SimpleNamespace(get_frozen_credentials=lambda: credentials),
    )
    monkeypatch.setattr("boto3.Session", lambda region_name: session)
    commands: list[list[str]] = []

    def run(command, **_):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    def notation(command, **_):
        return Completed(0, json.dumps({"Signatures": []}) if "inspect" in command else "", "")

    monkeypatch.setattr(publish_platform_images.process, "run", run)
    FakeDocker(commands, on_run=notation).install(monkeypatch, image_signing)
    token = tmp_path / "token"
    token.write_text(_token(CLAIMS))
    builder = f"{REGISTRY}/agentic-platform/buildah:1@sha256:{'d' * 64}"
    profile = "arn:aws:signer:us-east-1:123456789012:/signing-profiles/production"

    status = provenance.main(
        [
            "--token-file",
            str(token),
            "--images",
            json.dumps([IMAGE]),
            "--signing-profile",
            profile,
            "--region",
            "us-east-1",
            "--builder",
            builder,
            "--server-url",
            "https://github.com",
        ]
    )

    assert status == 0
    [artifact] = [
        reference
        for reference, body in registry.manifests.items()
        if reference != IMAGE_DIGEST and json.loads(body)["subject"]["digest"] == IMAGE_DIGEST
    ]
    [layer] = json.loads(registry.manifests[artifact])["layers"]
    assert json.loads(registry.blobs[layer["digest"]]) == provenance.statement(
        IMAGE, CLAIMS, "https://github.com"
    )
    [sign] = [command for command in commands if "sign" in command]
    assert sign[-3:] == ["--id", profile, f"{REGISTRY}/{REPOSITORY}@{artifact}"]
    assert sign[sign.index("--entrypoint") + 2] == builder
