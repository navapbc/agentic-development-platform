"""A stand-in for scripts.docker_api.Docker that records each call as a docker command line."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from scripts.docker_api import Completed, DockerError, Mount

LOCAL_ID = "sha256:" + "a" * 64


class FakeDocker:
    """Answer the Engine API calls of a script and record each one in `commands`.

    `present` decides whether the image store holds a reference, `inspect` returns the document
    of a held reference, `pull_fails` names references a pull refuses, and `on_run` answers a
    container run. Each call is recorded as the docker command line it replaces, so a test can
    assert on it the way it asserted on the command line.
    """

    def __init__(
        self,
        commands: list[list[str]] | None = None,
        *,
        present: Callable[[str], bool] | bool = True,
        inspect: Callable[[str], dict[str, Any]] | None = None,
        pull_fails: Sequence[str] = (),
        on_push: Callable[[str], str] | None = None,
        on_run: Callable[..., Completed] | None = None,
    ) -> None:
        self.commands = [] if commands is None else commands
        self.present = present
        self.inspect = inspect or (lambda image: {"Id": LOCAL_ID, "Config": {"Env": []}})
        self.pull_fails = set(pull_fails)
        self.on_push = on_push or (lambda image: "")
        self.on_run = on_run or (lambda **_: Completed(0, "", ""))
        self.auths: list[Any] = []
        self.runs: list[dict[str, Any]] = []

    def __call__(self, **_: Any) -> FakeDocker:
        return self

    def __enter__(self) -> FakeDocker:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def install(self, monkeypatch, *modules: Any) -> FakeDocker:
        for module in modules:
            monkeypatch.setattr(module, "Docker", self)
        return self

    def built(self, image: str) -> bool:
        """Whether a recorded `buildx build --load` tagged the image, for a `present` check."""
        return any(
            command[:3] == ["docker", "buildx", "build"]
            and "--load" in command
            and command[command.index("--tag") + 1] == image
            for command in self.commands
            if "--tag" in command
        )

    def _held(self, image: str) -> bool:
        return self.present(image) if callable(self.present) else self.present

    def image(self, image: str) -> dict[str, Any] | None:
        self.commands.append(["docker", "image", "inspect", image])
        return self.inspect(image) if self._held(image) else None

    def tag(self, source: str, target: str) -> None:
        self.commands.append(["docker", "tag", source, target])

    def pull(self, image: str, platform: str = "", auth: Any = None) -> None:
        self.commands.append(["docker", "pull", "--platform", platform, image])
        self.auths.append(auth)
        if image in self.pull_fails:
            raise DockerError(f"pull access denied for {image}", 404)

    def push(self, image: str, auth: Any = None) -> str:
        self.commands.append(["docker", "push", image])
        self.auths.append(auth)
        return self.on_push(image)

    def save(self, image: str, path: Any, platform: str = "") -> None:
        self.commands.append(
            ["docker", "save", "--platform", platform, "--output", str(path), image]
        )

    def remove_image(self, image: str, *, force: bool = False) -> None:
        self.commands.append(["docker", "image", "rm", image])

    def run(
        self,
        image: str,
        command: Sequence[str] = (),
        *,
        entrypoint: Sequence[str] | None = None,
        env: dict[str, str] | None = None,
        mounts: Sequence[Mount] = (),
        platform: str = "",
        pull: bool = True,
        auth: Any = None,
        user: str = "",
        **_: Any,
    ) -> Completed:
        line = [
            "docker",
            "run",
            "--rm",
            "--platform",
            platform,
            *(["--user", user] if user else []),
        ]
        line += [part for mount in mounts for part in ("--volume", mount.bind())]
        line += ["--entrypoint", *entrypoint] if entrypoint else []
        self.commands.append([*line, image, *command])
        call = {"image": image, "command": list(command), "entrypoint": entrypoint, "env": env}
        call |= {"mounts": list(mounts), "platform": platform}
        self.runs.append(call)
        return self.on_run(**call)
