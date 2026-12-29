"""Check a sandbox image against the contract the sandbox pod runs it under, on the workstation.

The check runs the image through the Engine API of the current Docker context, so it serves Docker
Desktop and Colima alike. It reads the image's entrypoint and user, runs the image read-only as the
sandbox user with only /tmp and HOME writable, checks each tool the platform runs in the pod, and
starts the entrypoint to probe the agent server's health endpoint. A catalog image meets the
contract by construction, and so does an image that extends one without changing its user,
entrypoint, or tools.

Exit codes:

- 0 when the image meets the contract
- 1 when it does not, with every unmet requirement listed
- 2 when the check cannot run, such as with no Docker daemon or an image that cannot be pulled
"""

from __future__ import annotations

import argparse
import shlex
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any

import httpx
from openhands.runtime.sandbox_contract import (
    HEALTH_PATH,
    REQUIRED_TOOLS,
    SANDBOX_HOME,
    SANDBOX_UID,
    SANDBOX_WORKSPACE,
    SERVER_PORT,
    TEMP_ENV,
    WRITABLE_PATHS,
    server_args,
)

from scripts.docker_api import Completed, Docker, DockerError

LOG = "[image-preflight]"
CONTRACT_FAILED = 1
UNAVAILABLE = 2
HEALTH_TIMEOUT_SECONDS = 60.0
DOCKER_TIMEOUT_SECONDS = 300.0
_POLL_SECONDS = 2.0
_MISSING = "missing:"
_UNWRITABLE = "unwritable:"


class PreflightUnavailableError(RuntimeError):
    """The check could not run, which says nothing about the image itself."""


def _unavailable(exc: DockerError) -> PreflightUnavailableError:
    if isinstance(exc.__cause__, httpx.TimeoutException):
        return PreflightUnavailableError(
            f"the docker daemon did not answer within {DOCKER_TIMEOUT_SECONDS:.0f} seconds"
        )
    return PreflightUnavailableError(str(exc))


def _sandbox() -> dict:
    """Return the container settings of the sandbox pod, for `Docker.create` and `Docker.run`."""
    return {
        "user": f"{SANDBOX_UID}:{SANDBOX_UID}",
        "read_only": True,
        "tmpfs": {path: f"uid={SANDBOX_UID},gid={SANDBOX_UID}" for path in WRITABLE_PATHS},
        "env": {"HOME": SANDBOX_HOME, **TEMP_ENV},
        "working_dir": SANDBOX_WORKSPACE,
    }


def _probe_script() -> str:
    tools = " ".join(REQUIRED_TOOLS)
    paths = " ".join(shlex.quote(path) for path in WRITABLE_PATHS)
    return (
        f'for tool in {tools}; do command -v "$tool" >/dev/null 2>&1 '
        f"|| echo {_MISSING}$tool; done\n"
        f'for path in {paths}; do touch "$path/.preflight" 2>/dev/null '
        f"|| echo {_UNWRITABLE}$path; done\n"
    )


def _run(docker: Docker, image: str, command: Sequence[str], **settings: Any) -> Completed:
    """Run a container as `docker run --rm` does, with a daemon refusal as a failed exit."""
    try:
        return docker.run(image, command, entrypoint=["sh"], pull=False, **settings)
    except DockerError as exc:
        if not exc.status:
            raise
        return Completed(-1, "", str(exc))


def _image_config(image: str, docker: Docker) -> dict:
    try:
        docker.info()
    except DockerError as exc:
        raise PreflightUnavailableError(
            "no Docker daemon answers in the current Docker context. Start Docker Desktop or "
            "Colima and run the check again."
        ) from exc
    inspected = docker.image(image)
    if inspected is None:
        try:
            docker.pull(image)
        except DockerError as exc:
            raise PreflightUnavailableError(
                f"docker could not pull {image}: {str(exc).strip()[-400:]}"
            ) from exc
        inspected = docker.image(image) or {}
    return inspected.get("Config") or {}


def _user_problem(image: str, config: dict, docker: Docker) -> str:
    probed = _run(docker, image, ["-c", "id -u"])
    user = probed.stdout.strip() if probed.exit_code == 0 else ""
    if user == str(SANDBOX_UID):
        return ""
    named = "root" if user == "0" else user or str(config.get("User") or "root")
    return (
        f"the image runs as user {named}, and the sandbox runs it as user ID {SANDBOX_UID}. "
        f"Set USER {SANDBOX_UID} or keep the catalog image's user."
    )


def _tool_problems(image: str, docker: Docker) -> tuple[list[str], set[str]]:
    """Return the unmet tool and writable path requirements, and the tools the image lacks."""
    probed = _run(docker, image, ["-c", _probe_script()], **_sandbox())
    if probed.exit_code != 0:
        problem = (
            "the image has no sh, which the platform runs in the pod, so its tools and writable "
            "paths could not be checked"
        )
        return [problem], {"sh"}
    problems, missing = [], set()
    for line in probed.stdout.splitlines():
        if line.startswith(_MISSING):
            tool = line.removeprefix(_MISSING)
            missing.add(tool)
            problems.append(f"the image has no {tool}, which the platform runs in the pod")
        elif line.startswith(_UNWRITABLE):
            path = line.removeprefix(_UNWRITABLE)
            problems.append(f"{path} is not writable by user ID {SANDBOX_UID}")
    return problems, missing


def _healthy(docker: Docker, container: str, url: str) -> bool:
    try:
        return docker.exec(container, ["curl", "-fsS", "-o", "/dev/null", url]).exit_code == 0
    except DockerError as exc:
        if not exc.status:
            raise
        return False


def _health_problem(
    image: str,
    docker: Docker,
    timeout: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> str:
    container = ""
    url = f"http://127.0.0.1:{SERVER_PORT}{HEALTH_PATH}"
    try:
        try:
            container = docker.create(image, server_args(), **_sandbox())
            docker.start(container)
        except DockerError as exc:
            if not exc.status:
                raise
            return f"the entrypoint could not start: {str(exc).strip()[-400:]}"
        deadline = clock() + timeout
        while True:
            if _healthy(docker, container, url):
                return ""
            if clock() >= deadline:
                return (
                    f"the entrypoint did not answer {HEALTH_PATH} on port {SERVER_PORT} within "
                    f"{timeout:g} seconds, so it does not start the agent server"
                )
            sleep(_POLL_SECONDS)
    finally:
        if container:
            with suppress(DockerError):
                docker.remove_container(container)


def _check(
    image: str,
    docker: Docker,
    health_timeout: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> list[str]:
    config = _image_config(image, docker)
    problems = []
    if not (config.get("Entrypoint") or config.get("Cmd")):
        problems.append(
            "the image sets no entrypoint, and the sandbox runs the agent server from it"
        )
    user = _user_problem(image, config, docker)
    if user:
        problems.append(user)
    tools, missing = _tool_problems(image, docker)
    problems += tools
    if not missing & {"sh", "curl"}:
        health = _health_problem(image, docker, health_timeout, sleep, clock)
        if health:
            problems.append(health)
    return problems


def preflight(
    image: str,
    *,
    docker: Docker | None = None,
    health_timeout: float = HEALTH_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[str]:
    """Return every requirement of the sandbox contract the image does not meet.

    Raises PreflightUnavailableError when the check itself cannot run.
    """
    try:
        if docker is not None:
            return _check(image, docker, health_timeout, sleep, clock)
        with Docker(timeout=DOCKER_TIMEOUT_SECONDS) as client:
            return _check(image, client, health_timeout, sleep, clock)
    except DockerError as exc:
        raise _unavailable(exc) from exc


def describe(image: str, problems: Sequence[str]) -> str:
    listed = "\n".join(f"  - {problem}" for problem in problems)
    return f"the sandbox image {image} does not meet the sandbox contract:\n{listed}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("images", nargs="+", help="Image references to check.")
    args = parser.parse_args(argv)
    failed = 0
    for image in args.images:
        try:
            problems = preflight(image)
        except PreflightUnavailableError as exc:
            print(f"{LOG} {exc}", file=sys.stderr)
            return UNAVAILABLE
        if problems:
            print(f"{LOG} {describe(image, problems)}")
            failed = CONTRACT_FAILED
        else:
            print(f"{LOG} {image} meets the sandbox contract")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
