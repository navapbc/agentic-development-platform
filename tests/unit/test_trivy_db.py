"""The activity worker delivers Trivy's database to scanner pods through the ECR Public mirror."""

from __future__ import annotations

import hashlib
import os
import time

import httpx
import pytest
from services.orchestration.gates.registry_mirrors import RegistryConfig
from services.orchestration.gates.trivy_db import (
    ARCHIVE,
    REFRESH_SECONDS,
    RETRY_SECONDS,
    STALE_LIMIT_SECONDS,
    TrivyDatabase,
    TrivyDatabaseError,
    mirrored_repository,
)

HOST = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
REPOSITORY = "p-ecr-public/aquasecurity/trivy-db"


class _Registry:
    def __init__(self, layer: bytes, *, digest: str | None = None) -> None:
        self.layer = layer
        self.digest = digest or f"sha256:{hashlib.sha256(layer).hexdigest()}"
        self.requests: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        assert request.headers["Authorization"] == "Basic ecr-token"
        if request.url.path.endswith("/manifests/2"):
            layer = {"mediaType": "application/vnd.aquasec.trivy.db.layer.v1.tar+gzip"}
            return httpx.Response(200, json={"layers": [{**layer, "digest": self.digest}]})
        if request.url.path.endswith(f"/blobs/{self.digest}"):
            return httpx.Response(200, content=self.layer)
        return httpx.Response(404)


def _database(registry: _Registry, root, clock=lambda: 1_000_000.0) -> TrivyDatabase:
    return TrivyDatabase(
        HOST,
        REPOSITORY,
        root,
        token=lambda account, region: "ecr-token",
        clock=clock,
        transport=httpx.MockTransport(registry.handler),
    )


def test_the_mirror_of_ecr_public_names_the_trivy_db_repository():
    config = RegistryConfig(mode="aws", mirrors={"public.ecr.aws": f"{HOST}/p-ecr-public"})

    assert mirrored_repository(config) == (HOST, REPOSITORY)
    assert mirrored_repository(RegistryConfig(mode="aws")) is None
    assert mirrored_repository(None) is None


def test_the_layer_is_downloaded_once_and_reused_until_the_refresh(tmp_path):
    registry = _Registry(b"layer-one")
    now = [1_000_000.0]

    first = _database(registry, tmp_path, clock=lambda: now[0]).current()
    os.utime(tmp_path / "current", (now[0], now[0]))
    again = _database(registry, tmp_path, clock=lambda: now[0] + 60).current()

    assert (first / ARCHIVE).read_bytes() == b"layer-one"
    assert again == first
    assert sum(path.endswith("/manifests/2") for path in registry.requests) == 1

    now[0] += REFRESH_SECONDS + 1
    refreshed = _database(registry, tmp_path, clock=lambda: now[0]).current()

    assert refreshed == first
    assert sum("/blobs/" in path for path in registry.requests) == 1


def test_a_new_layer_replaces_the_old_and_the_previous_one_is_kept(tmp_path):
    def clock() -> float:
        return time.time() + 2 * REFRESH_SECONDS

    paths = [_database(_Registry(body), tmp_path, clock=clock).current() for body in (b"a", b"b")]
    _database(_Registry(b"c"), tmp_path, clock=clock).current()

    layers = sorted(p.name for p in tmp_path.glob("sha256-*"))
    assert paths[0].name not in layers
    assert paths[1].name in layers and len(layers) == 2


def test_a_layer_that_does_not_match_its_digest_is_refused(tmp_path):
    registry = _Registry(b"tampered", digest=f"sha256:{hashlib.sha256(b'expected').hexdigest()}")

    with pytest.raises(TrivyDatabaseError, match="does not match"):
        _database(registry, tmp_path).current()
    assert not list(tmp_path.glob("sha256-*"))


@pytest.mark.parametrize(
    ("age", "falls_back"),
    [(REFRESH_SECONDS + 1, True), (STALE_LIMIT_SECONDS + 1, False)],
)
def test_a_failed_refresh_scans_with_the_recorded_layer_until_it_is_stale(
    tmp_path, age, falls_back
):
    recorded = _database(_Registry(b"layer-one"), tmp_path, clock=lambda: 1_000_000.0).current()
    os.utime(tmp_path / "current", (1_000_000.0, 1_000_000.0))
    outage = _Registry(b"layer-two")
    outage.handler = lambda request: httpx.Response(503, text="unavailable")
    later = _database(outage, tmp_path, clock=lambda: 1_000_000.0 + age)

    if falls_back:
        assert later.current() == recorded
    else:
        with pytest.raises(TrivyDatabaseError, match="answered 503"):
            later.current()


def test_a_failed_refresh_skips_the_mirror_until_the_retry_window_passes(tmp_path):
    recorded = _database(_Registry(b"layer-one"), tmp_path, clock=lambda: 1_000_000.0).current()
    os.utime(tmp_path / "current", (1_000_000.0, 1_000_000.0))
    outage = _Registry(b"layer-two")

    def unavailable(request: httpx.Request) -> httpx.Response:
        outage.requests.append(request.url.path)
        return httpx.Response(503)

    outage.handler = unavailable
    failed_at = 1_000_000.0 + REFRESH_SECONDS + 1

    assert _database(outage, tmp_path, clock=lambda: failed_at).current() == recorded
    assert _database(outage, tmp_path, clock=lambda: failed_at + 60).current() == recorded
    assert len(outage.requests) == 1

    recovered = _Registry(b"layer-two")
    later = _database(recovered, tmp_path, clock=lambda: failed_at + RETRY_SECONDS)

    assert (later.current() / ARCHIVE).read_bytes() == b"layer-two"
    assert not (tmp_path / "refresh-failed").exists()
