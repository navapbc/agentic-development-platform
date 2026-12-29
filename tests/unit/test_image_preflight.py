"""The sandbox image preflight lists every unmet requirement of the sandbox contract."""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

import httpx
import pytest
from openhands.runtime import provisioner
from openhands.runtime.provisioner import SandboxSpec, build_pod_manifest
from openhands.runtime.sandbox_contract import (
    HEALTH_PATH,
    REQUIRED_TOOLS,
    SANDBOX_HOME,
    SANDBOX_UID,
    SERVER_PORT,
    TEMP_ENV,
    WRITABLE_PATHS,
)
from scripts import image_preflight
from scripts.docker_api import Completed, Docker, DockerError
from scripts.image_preflight import CONTRACT_FAILED, UNAVAILABLE, PreflightUnavailableError
from tests.support import TLS_SIDECAR_IMAGE

IMAGE = "host.docker.internal:5001/tenants/adp/java:1"


class FakeDocker:
    """A Docker client whose image has the user, tools, writable paths, and server the test sets."""

    def __init__(
        self,
        *,
        user: str = str(SANDBOX_UID),
        missing: Sequence[str] = (),
        unwritable: Sequence[str] = (),
        healthy: bool = True,
        entrypoint: Sequence[str] = ("/usr/local/bin/openhands-agent-server",),
        daemon: bool = True,
        pullable: bool = True,
        local: bool = True,
        hangs: bool = False,
    ) -> None:
        self.user = user
        self.missing = set(missing)
        self.unwritable = set(unwritable)
        self.healthy = healthy
        self.entrypoint = list(entrypoint)
        self.daemon = daemon
        self.pullable = pullable
        self.local = local
        self.hangs = hangs
        self.calls: list[tuple] = []

    def __enter__(self) -> FakeDocker:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def info(self) -> dict:
        self.calls.append(("info",))
        if not self.daemon:
            raise DockerError("the docker daemon did not answer GET /info")
        return {}

    def image(self, image: str) -> dict | None:
        self.calls.append(("image", image))
        if self.hangs:
            raise DockerError("the docker daemon did not answer") from httpx.ReadTimeout("slow")
        if not self.local:
            return None
        config: dict[str, object] = {"User": "root" if self.user == "0" else self.user}
        config["Entrypoint"] = self.entrypoint
        return {"Config": config}

    def pull(self, image: str) -> None:
        self.calls.append(("pull", image))
        if not self.pullable:
            raise DockerError("manifest unknown")
        self.local = True

    def run(self, image: str, command: Sequence[str], **settings) -> Completed:
        self.calls.append(("run", image, list(command)))
        assert settings["entrypoint"] == ["sh"]
        if command[-1] == "id -u":
            return Completed(0, f"{self.user}\n", "")
        if "sh" in self.missing:
            raise DockerError('exec: "sh": executable file not found in $PATH', 400)
        self._assert_sandboxed(settings)
        lines = [f"missing:{tool}" for tool in REQUIRED_TOOLS if tool in self.missing]
        lines += [f"unwritable:{path}" for path in WRITABLE_PATHS if path in self.unwritable]
        return Completed(0, "\n".join(lines), "")

    def create(self, image: str, command=(), **settings) -> str:
        self.calls.append(("create", image))
        assert list(command) == ["--host", "127.0.0.1", "--port", "8000"]
        self._assert_sandboxed(settings)
        return "container-1"

    def start(self, container: str) -> None:
        self.calls.append(("start", container))

    def exec(self, container: str, command: Sequence[str]) -> Completed:
        self.calls.append(("exec", container))
        assert command[-1] == f"http://127.0.0.1:{SERVER_PORT}{HEALTH_PATH}"
        return Completed(0 if self.healthy and "curl" not in self.missing else 7, "", "")

    def remove_container(self, container: str) -> None:
        self.calls.append(("remove", container))

    @staticmethod
    def _assert_sandboxed(settings: dict) -> None:
        assert settings["user"] == f"{SANDBOX_UID}:{SANDBOX_UID}"
        assert settings["read_only"] is True
        assert sorted(settings["tmpfs"]) == sorted(WRITABLE_PATHS)
        assert settings["env"] == {"HOME": SANDBOX_HOME, **TEMP_ENV}


def _check(docker: FakeDocker) -> list[str]:
    ticks = iter(range(1000))
    return image_preflight.preflight(
        IMAGE,
        docker=cast(Docker, docker),
        health_timeout=4,
        sleep=lambda _: None,
        clock=lambda: next(ticks),
    )


def test_a_root_image_without_git_is_refused_with_both_listed() -> None:
    problems = _check(FakeDocker(user="0", missing=["git"]))

    assert len(problems) == 2
    assert "runs as user root" in problems[0]
    assert "no git" in problems[1]


def test_an_unwritable_path_and_a_missing_entrypoint_are_each_listed() -> None:
    path = WRITABLE_PATHS[0]

    problems = _check(FakeDocker(unwritable=[path], entrypoint=()))

    assert problems[0] == (
        "the image sets no entrypoint, and the sandbox runs the agent server from it"
    )
    assert problems[1] == f"{path} is not writable by user ID {SANDBOX_UID}"


def test_an_image_without_sh_is_refused_without_a_health_check() -> None:
    docker = FakeDocker(missing=["sh"])

    problems = _check(docker)

    assert problems == [
        "the image has no sh, which the platform runs in the pod, so its tools and writable "
        "paths could not be checked"
    ]
    assert not [call for call in docker.calls if call[0] == "exec"]


def test_an_image_extending_a_catalog_image_meets_the_contract() -> None:
    docker = FakeDocker()

    assert _check(docker) == []
    assert ("remove", "container-1") in docker.calls


def test_a_missing_docker_daemon_is_an_infrastructure_failure_not_a_contract_failure(
    monkeypatch, capsys
) -> None:
    with pytest.raises(PreflightUnavailableError, match="no Docker daemon"):
        _check(FakeDocker(daemon=False))

    def unavailable(image: str) -> list[str]:
        raise PreflightUnavailableError("no Docker daemon answers")

    monkeypatch.setattr(image_preflight, "preflight", unavailable)
    assert image_preflight.main([IMAGE]) == UNAVAILABLE
    assert "no Docker daemon" in capsys.readouterr().err


def test_a_host_without_a_docker_daemon_socket_is_an_infrastructure_failure(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path / 'docker.sock'}")

    with pytest.raises(PreflightUnavailableError, match="no Docker daemon answers"):
        image_preflight.preflight(IMAGE)


def test_a_docker_request_that_hangs_is_an_infrastructure_failure() -> None:
    with pytest.raises(PreflightUnavailableError, match="did not answer within 300 seconds"):
        _check(FakeDocker(hangs=True))


def test_an_image_that_cannot_be_pulled_is_an_infrastructure_failure() -> None:
    with pytest.raises(PreflightUnavailableError, match=f"could not pull {IMAGE}"):
        _check(FakeDocker(local=False, pullable=False))


def test_an_entrypoint_that_never_reports_healthy_is_a_contract_failure() -> None:
    problems = _check(FakeDocker(healthy=False))

    assert problems == [
        f"the entrypoint did not answer {HEALTH_PATH} on port {SERVER_PORT} within 4 seconds, "
        "so it does not start the agent server"
    ]


def test_main_lists_the_problems_and_exits_with_the_contract_failure(monkeypatch, capsys) -> None:
    monkeypatch.setattr(image_preflight, "preflight", lambda image: ["the image has no git"])

    assert image_preflight.main([IMAGE]) == CONTRACT_FAILED
    assert "the image has no git" in capsys.readouterr().out


def test_the_sandbox_pod_and_the_preflight_share_the_contract() -> None:
    manifest = build_pod_manifest(
        SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="e1", image=IMAGE)
    )
    container, _sidecar = manifest["spec"]["containers"]

    assert container["securityContext"]["runAsUser"] == SANDBOX_UID
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert {"name": "HOME", "value": SANDBOX_HOME} in container["env"]
    assert container["workingDir"] == image_preflight._sandbox()["working_dir"]
    writable = [m["mountPath"] for m in container["volumeMounts"] if not m.get("readOnly")]
    assert sorted(writable) == sorted(WRITABLE_PATHS)
    probe = container["readinessProbe"]["exec"]["command"]
    assert probe[-1] == f"http://127.0.0.1:{SERVER_PORT}{HEALTH_PATH}"
    assert (
        provisioner.SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="e2", image=IMAGE
        ).server_port
        == SERVER_PORT
    )
