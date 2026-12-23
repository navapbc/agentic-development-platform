"""The Docker Engine API client finds the CLI's daemon and reads the daemon's streams."""

from __future__ import annotations

import hashlib
import json
import struct
import threading

import httpx
import pytest
from scripts import docker_api
from scripts.docker_api import Docker, DockerError, demultiplex, docker_host


def _context(tmp_path, name: str, host: str) -> None:
    meta = tmp_path / ".docker" / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest()
    meta.mkdir(parents=True)
    (meta / "meta.json").write_text(json.dumps({"Endpoints": {"docker": {"Host": host}}}))


def test_the_daemon_is_the_one_the_cli_would_use(tmp_path) -> None:
    _context(tmp_path, "desktop-linux", "unix:///run/desktop/docker.sock")
    (tmp_path / ".docker" / "config.json").write_text(
        json.dumps({"currentContext": "desktop-linux"})
    )

    assert docker_host({}, tmp_path) == "unix:///run/desktop/docker.sock"
    assert docker_host({"DOCKER_HOST": "tcp://10.0.0.1:2375"}, tmp_path) == "tcp://10.0.0.1:2375"
    assert docker_host({"DOCKER_CONTEXT": "default"}, tmp_path) == docker_api.DEFAULT_SOCKET
    assert docker_host({}, tmp_path / "no-home") == docker_api.DEFAULT_SOCKET


def test_a_context_without_an_endpoint_is_an_error_naming_it(tmp_path) -> None:
    with pytest.raises(DockerError, match="the docker context ci has no readable endpoint"):
        docker_host({"DOCKER_CONTEXT": "ci"}, tmp_path)


def _frame(stream: int, data: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(data)) + data


def test_a_multiplexed_stream_splits_into_stdout_and_stderr() -> None:
    body = _frame(1, b"out ") + _frame(2, b"err") + _frame(1, b"more")

    assert demultiplex(body) == ("out more", "err")


def _client(handler) -> Docker:
    return Docker(transport=httpx.MockTransport(handler))


def test_each_thread_calls_the_daemon_over_its_own_connection() -> None:
    docker = _client(lambda request: httpx.Response(200, json={"ID": "daemon"}))
    seen: list[tuple[str, int]] = []

    def call() -> None:
        seen.append((docker.info()["ID"], id(docker._http())))

    threads = [threading.Thread(target=call) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert [answer for answer, _ in seen] == ["daemon"] * 3
    assert len({client for _, client in seen}) == 3
    docker.close()
    assert docker._clients == []


def test_an_error_in_a_pull_stream_fails_the_pull_despite_status_200() -> None:
    lines = [{"status": "Pulling"}, {"error": "manifest unknown"}]
    body = "\n".join(json.dumps(line) for line in lines).encode()
    docker = _client(lambda request: httpx.Response(200, content=body))

    with pytest.raises(DockerError, match="manifest unknown"):
        docker.pull("registry.example/app:1")


def test_a_push_returns_the_digest_from_either_report_format() -> None:
    digest = "sha256:" + "a" * 64
    lines = [{"status": "Pushed"}, {"status": f"1: digest: {digest} size: 610"}]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())

    assert _client(handler).push("registry.example/app:1") == digest
    assert seen[0].url.path == "/images/registry.example/app/push"
    assert seen[0].url.params["tag"] == "1"

    lines = [{"aux": {"Tag": "1", "Digest": digest, "Size": 610}}]
    assert _client(handler).push("registry.example/app:1") == digest


def test_a_missing_image_is_none_and_another_refusal_raises_its_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "missing" in request.url.path:
            return httpx.Response(404, json={"message": "No such image"})
        return httpx.Response(500, json={"message": "disk full"})

    docker = _client(handler)

    assert docker.image("registry.example/missing:1") is None
    with pytest.raises(DockerError, match="disk full"):
        docker.image("registry.example/present:1")


def test_a_cache_limit_reads_as_the_docker_cli_reads_it() -> None:
    assert docker_api._bytes("20GB") == 20 * 1024**3
    assert docker_api._bytes("512m") == 512 * 1024**2
    assert docker_api._bytes("2GiB") == 2 * 1024**3


def test_ecr_credentials_come_from_the_authorization_token() -> None:
    import base64

    token = base64.b64encode(b"AWS:secret-password").decode()

    class _Ecr:
        def get_authorization_token(self):
            return {"authorizationData": [{"authorizationToken": token}]}

    auth = docker_api.ecr_auth(_Ecr(), "111111111111.dkr.ecr.us-east-1.amazonaws.com")

    header = json.loads(base64.urlsafe_b64decode(auth.header()))
    assert header == {
        "username": "AWS",
        "password": "secret-password",
        "serveraddress": "111111111111.dkr.ecr.us-east-1.amazonaws.com",
    }
