"""The Docker Engine API over the daemon's socket, in place of the docker CLI.

The socket is the one the docker CLI would use: DOCKER_HOST, else the endpoint of the current
context, read from DOCKER_CONTEXT or ~/.docker/config.json, else /var/run/docker.sock. A pull or
push carries the registry credentials its caller passes. The CLI's credential store is not read,
so an image from a registry no caller authenticates to is pulled anonymously.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

DEFAULT_SOCKET = "unix:///var/run/docker.sock"
DEFAULT_CONTEXT = "default"
CONNECT_SECONDS = 10.0
STREAM_STDOUT = 1
STREAM_STDERR = 2
# The containerd image store reports the digest only in the final status line of a push.
_PUSHED_DIGEST = re.compile(r"digest: (sha256:[0-9a-f]{64})")
_NO_AUTH = base64.urlsafe_b64encode(b"{}").decode()


class DockerError(RuntimeError):
    """The daemon refused a request or reported an error in its response stream."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RegistryAuth:
    username: str
    password: str
    server: str

    def header(self) -> str:
        document = {"username": self.username, "password": self.password}
        document["serveraddress"] = self.server
        return base64.urlsafe_b64encode(json.dumps(document).encode()).decode()


@dataclass(frozen=True)
class Completed:
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Mount:
    source: str
    target: str
    read_only: bool = False

    def bind(self) -> str:
        return f"{self.source}:{self.target}{':ro' if self.read_only else ''}"


def docker_host(environ: Mapping[str, str] | None = None, home: Path | None = None) -> str:
    """Return the daemon endpoint the docker CLI would connect to."""
    environ = os.environ if environ is None else environ
    if environ.get("DOCKER_HOST"):
        return environ["DOCKER_HOST"]
    config_dir = Path(environ.get("DOCKER_CONFIG") or (home or Path.home()) / ".docker")
    context = environ.get("DOCKER_CONTEXT", "")
    if not context:
        try:
            context = json.loads((config_dir / "config.json").read_text()).get("currentContext", "")
        except OSError, ValueError:
            context = ""
    if not context or context == DEFAULT_CONTEXT:
        return DEFAULT_SOCKET
    digest = hashlib.sha256(context.encode()).hexdigest()
    meta = config_dir / "contexts" / "meta" / digest / "meta.json"
    try:
        host = json.loads(meta.read_text())["Endpoints"]["docker"]["Host"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DockerError(
            f"the docker context {context} has no readable endpoint in {meta}"
        ) from exc
    return str(host)


def _transport(host: str) -> tuple[httpx.HTTPTransport, str]:
    if host.startswith("unix://"):
        return httpx.HTTPTransport(uds=host.removeprefix("unix://")), "http://docker"
    if host.startswith("tcp://"):
        return httpx.HTTPTransport(), "http://" + host.removeprefix("tcp://")
    raise DockerError(f"DOCKER_HOST {host} is neither a unix socket nor a tcp address")


def _reference(image: str) -> tuple[str, str]:
    """Split an image reference into the name and the tag or digest the pull API takes."""
    if "@" in image:
        name, digest = image.split("@", 1)
        return name, digest
    slash = image.rfind("/")
    colon = image.rfind(":")
    if colon > slash:
        return image[:colon], image[colon + 1 :]
    return image, "latest"


def demultiplex(body: bytes) -> tuple[str, str]:
    """Split the multiplexed stream a container without a TTY writes into stdout and stderr."""
    streams = {STREAM_STDOUT: bytearray(), STREAM_STDERR: bytearray()}
    offset = 0
    while offset + 8 <= len(body):
        kind, length = struct.unpack_from(">BxxxI", body, offset)
        offset += 8
        streams.setdefault(kind, bytearray()).extend(body[offset : offset + length])
        offset += length
    decode = lambda data: bytes(data).decode("utf-8", "replace")  # noqa: E731
    return decode(streams[STREAM_STDOUT]), decode(streams[STREAM_STDERR])


@dataclass
class Docker:
    """A client of one daemon, whose calls each wait at most `timeout` seconds.

    Each thread holds its own connection, so threads may share one client.
    """

    timeout: float = 900.0
    host: str = ""
    transport: httpx.BaseTransport | None = field(default=None, repr=False)
    _local: threading.local = field(default_factory=threading.local, init=False, repr=False)
    _clients: list[httpx.Client] = field(default_factory=list, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _http(self) -> httpx.Client:
        client: httpx.Client | None = getattr(self._local, "client", None)
        if client is None or client.is_closed:
            if self.transport is not None:
                transport, base = self.transport, "http://docker"
            else:
                transport, base = _transport(self.host or docker_host())
            client = httpx.Client(
                transport=transport,
                base_url=base,
                timeout=httpx.Timeout(self.timeout, connect=CONNECT_SECONDS),
            )
            self._local.client = client
            with self._lock:
                self._clients.append(client)
        return client

    def close(self) -> None:
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            client.close()

    def __enter__(self) -> Docker:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http().request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise DockerError(f"the docker daemon did not answer {method} {path}: {exc}") from exc
        if response.status_code >= 400:
            raise DockerError(self._message(response), response.status_code)
        return response

    @staticmethod
    def _message(response: httpx.Response) -> str:
        try:
            return str(response.json().get("message", response.text)).strip()
        except ValueError:
            return response.text.strip()

    def _stream(self, method: str, path: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Read a JSON progress stream, which reports a failure in a line with status 200."""
        events = []
        try:
            with self._http().stream(method, path, **kwargs) as response:
                if response.status_code >= 400:
                    response.read()
                    raise DockerError(self._message(response), response.status_code)
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if event.get("error"):
                        raise DockerError(str(event["error"]))
                    events.append(event)
        except httpx.HTTPError as exc:
            raise DockerError(f"the docker daemon did not answer {method} {path}: {exc}") from exc
        return events

    def info(self) -> dict[str, Any]:
        return self._request("GET", "/info").json()

    def image(self, image: str) -> dict[str, Any] | None:
        """Return the image's inspect document, or None when the daemon holds no such image."""
        try:
            return self._request("GET", f"/images/{quote(image, safe='/:@')}/json").json()
        except DockerError as exc:
            if exc.status == httpx.codes.NOT_FOUND:
                return None
            raise

    def images(self) -> list[dict[str, Any]]:
        return self._request("GET", "/images/json").json()

    def tag(self, source: str, target: str) -> None:
        name, tag = _reference(target)
        self._request(
            "POST", f"/images/{quote(source, safe='/:@')}/tag", params={"repo": name, "tag": tag}
        )

    def pull(self, image: str, platform: str = "", auth: RegistryAuth | None = None) -> None:
        name, reference = _reference(image)
        params = {"fromImage": name, "tag": reference}
        if platform:
            params["platform"] = platform
        headers = {"X-Registry-Auth": auth.header()} if auth else {}
        self._stream("POST", "/images/create", params=params, headers=headers)

    def push(self, image: str, auth: RegistryAuth | None = None) -> str:
        """Push the image and return the digest the registry reported."""
        name, tag = _reference(image)
        headers = {"X-Registry-Auth": auth.header() if auth else _NO_AUTH}
        events = self._stream(
            "POST", f"/images/{quote(name, safe='/:@')}/push", params={"tag": tag}, headers=headers
        )
        for event in reversed(events):
            digest = (event.get("aux") or {}).get("Digest") or ""
            match = _PUSHED_DIGEST.search(str(event.get("status") or ""))
            if digest:
                return str(digest)
            if match:
                return match.group(1)
        return ""

    def save(self, image: str, path: Path, platform: str = "") -> None:
        """Write the image as the tar archive `docker save` writes, of one platform when named."""
        params = {}
        if platform:
            os_name, _, architecture = platform.partition("/")
            params["platform"] = json.dumps({"os": os_name, "architecture": architecture})
        url = f"/images/{quote(image, safe='/:@')}/get"
        try:
            with self._http().stream("GET", url, params=params) as response:
                if response.status_code >= 400:
                    response.read()
                    raise DockerError(self._message(response), response.status_code)
                with path.open("wb") as archive:
                    for chunk in response.iter_bytes():
                        archive.write(chunk)
        except httpx.HTTPError as exc:
            raise DockerError(f"the docker daemon did not answer GET {url}: {exc}") from exc

    def remove_image(self, image: str, *, force: bool = False) -> None:
        self._request(
            "DELETE", f"/images/{quote(image, safe='/:@')}", params={"force": str(force).lower()}
        )

    def prune_images(self) -> dict[str, Any]:
        return self._request("POST", "/images/prune").json()

    def prune_build_cache(self, *, max_used_space: str = "") -> dict[str, Any]:
        params = {"all": "true"}
        if max_used_space:
            params["max-used-space"] = str(_bytes(max_used_space))
        return self._request("POST", "/build/prune", params=params).json()

    def create(
        self,
        image: str,
        command: Sequence[str] = (),
        *,
        entrypoint: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        mounts: Iterable[Mount] = (),
        name: str = "",
        platform: str = "",
        user: str = "",
        read_only: bool = False,
        tmpfs: Mapping[str, str] | None = None,
        auto_remove: bool = False,
        working_dir: str = "",
    ) -> str:
        host_config: dict[str, Any] = {
            "Binds": [mount.bind() for mount in mounts],
            "ReadonlyRootfs": read_only,
            "AutoRemove": auto_remove,
        }
        if tmpfs:
            host_config["Tmpfs"] = dict(tmpfs)
        body: dict[str, Any] = {
            "Image": image,
            "Env": [f"{key}={value}" for key, value in (env or {}).items()],
            "HostConfig": host_config,
        }
        if user:
            body["User"] = user
        if working_dir:
            body["WorkingDir"] = working_dir
        if command:
            body["Cmd"] = list(command)
        if entrypoint is not None:
            body["Entrypoint"] = list(entrypoint)
        params = {key: value for key, value in (("name", name), ("platform", platform)) if value}
        return self._request("POST", "/containers/create", params=params, json=body).json()["Id"]

    def containers(
        self, *, all: bool = False, filters: Mapping[str, Sequence[str]] | None = None
    ) -> list[dict[str, Any]]:
        """List containers as `docker ps` does, all of them with `all`, matching `filters`."""
        params = {"all": str(all).lower()}
        if filters:
            params["filters"] = json.dumps({key: list(values) for key, values in filters.items()})
        return self._request("GET", "/containers/json", params=params).json()

    def start(self, container: str) -> None:
        self._request("POST", f"/containers/{container}/start")

    def wait(self, container: str) -> int:
        return int(self._request("POST", f"/containers/{container}/wait").json()["StatusCode"])

    def logs(self, container: str) -> tuple[str, str]:
        response = self._request(
            "GET", f"/containers/{container}/logs", params={"stdout": "1", "stderr": "1"}
        )
        return demultiplex(response.content)

    def remove_container(self, container: str, *, force: bool = True) -> None:
        try:
            self._request(
                "DELETE", f"/containers/{container}", params={"force": str(force).lower()}
            )
        except DockerError as exc:
            if exc.status != httpx.codes.NOT_FOUND:
                raise

    def run(
        self,
        image: str,
        command: Sequence[str] = (),
        *,
        entrypoint: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        mounts: Iterable[Mount] = (),
        platform: str = "",
        pull: bool = True,
        auth: RegistryAuth | None = None,
        user: str = "",
        read_only: bool = False,
        tmpfs: Mapping[str, str] | None = None,
        working_dir: str = "",
    ) -> Completed:
        """Run a container to its exit and remove it, as `docker run --rm` does."""
        if pull and self.image(image) is None:
            self.pull(image, platform, auth)
        container = self.create(
            image,
            command,
            entrypoint=entrypoint,
            env=env,
            mounts=mounts,
            platform=platform,
            user=user,
            read_only=read_only,
            tmpfs=tmpfs,
            working_dir=working_dir,
        )
        try:
            self.start(container)
            code = self.wait(container)
            stdout, stderr = self.logs(container)
        finally:
            self.remove_container(container)
        return Completed(code, stdout, stderr)

    def exec(self, container: str, command: Sequence[str]) -> Completed:
        """Run a command in a running container and wait for it, as `docker exec` does."""
        created = self._request(
            "POST",
            f"/containers/{container}/exec",
            json={"Cmd": list(command), "AttachStdout": True, "AttachStderr": True},
        ).json()["Id"]
        response = self._request(
            "POST", f"/exec/{created}/start", json={"Detach": False, "Tty": False}
        )
        stdout, stderr = demultiplex(response.content)
        code = self._request("GET", f"/exec/{created}/json").json().get("ExitCode")
        return Completed(int(code if code is not None else -1), stdout, stderr)


_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4, "p": 1024**5}


def _bytes(size: str) -> int:
    """Read a size such as 20GB or 512m as the docker CLI does, in powers of 1024."""
    text = size.strip().lower().removesuffix("ib").removesuffix("b")
    unit = text[-1] if text and text[-1].isalpha() else ""
    return int(float(text[: len(text) - len(unit)]) * _UNITS[unit])


def ecr_auth(ecr: Any, registry: str) -> RegistryAuth:
    """Return the credentials of an ECR registry, from the ECR client's authorization token."""
    token = ecr.get_authorization_token()["authorizationData"][0]["authorizationToken"]
    username, _, password = base64.b64decode(token).decode().partition(":")
    return RegistryAuth(username=username, password=password, server=registry)
