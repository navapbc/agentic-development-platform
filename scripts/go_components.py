"""The release binaries of the Go commands `docker/go-components.Dockerfile` installs.

Each command's stage names it with `NAME=`, and its `RELEASE_URL`, `RELEASE_MEMBER`, and
`ARCH_NAMES` locate its upstream release the way `docker/al2023/go-component.sh` expands them. The
daily upstream release check scans each command's newest release binary from here, so the report
says when a command built from source can return to its release, and when a newer release would
need a source build.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "docker" / "go-components.Dockerfile"
_RUN = re.compile(r"^RUN NAME=(?P<name>[\w-]+) \\\n(?P<body>(?:.*\\\n)*.*)$", re.M)
_SETTING = re.compile(r"^\s*(?P<key>RELEASE_URL|RELEASE_MEMBER|ARCH_NAMES)=(?P<value>\S+)", re.M)


@dataclass(frozen=True)
class GoComponent:
    """Where one Go command's upstream release binary lives."""

    name: str
    release_url: str
    member: str = ""
    arch_names: str = ""

    @property
    def prefix(self) -> str:
        """The prefix of the command's pins in versions.env, such as NOTATION."""
        return self.name.upper().replace("-", "_")

    def _expand(self, template: str, version: str, arch: str) -> str:
        release_arch = arch
        for pair in self.arch_names.split(","):
            key, _, value = pair.partition("=")
            if key == arch:
                release_arch = value
        return (
            template.replace("{version}", version)
            .replace("{v}", version.removeprefix("v"))
            .replace("{release_arch}", release_arch)
            .replace("{arch}", arch)
        )

    def url(self, version: str, arch: str) -> str:
        """Return the release download for the version and architecture."""
        return self._expand(self.release_url, version, arch)

    def member_path(self, version: str, arch: str) -> str:
        """Return the binary's path inside the release archive, or empty for a bare binary."""
        return self._expand(self.member, version, arch) if self.member else ""


def load(path: Path = DOCKERFILE) -> dict[str, GoComponent]:
    """Return each command the Dockerfile installs through go-component.sh, by its prefix."""
    components = {}
    for match in _RUN.finditer(path.read_text(encoding="utf-8")):
        settings = {
            setting["key"]: setting["value"].strip("'\"")
            for setting in _SETTING.finditer(match["body"])
        }
        if "RELEASE_URL" not in settings:
            continue
        component = GoComponent(
            match["name"],
            settings["RELEASE_URL"],
            settings.get("RELEASE_MEMBER", ""),
            settings.get("ARCH_NAMES", ""),
        )
        components[component.prefix] = component
    return components
