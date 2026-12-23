"""The pinned Amazon Linux 2023 base and toolchain versions every platform Dockerfile builds on.

`docker/al2023/versions.env` holds each pin once. A Dockerfile repeats the pins it uses as `ARG`
defaults, because a Dockerfile cannot read a file before its first `FROM`, and the image content
hash the publish task tags with covers those defaults, so a changed pin publishes a new image.
`check` reports a Dockerfile whose defaults drifted from the file, and `update` rewrites them.

The minimal image and the release, `AL2023_IMAGE` and `AL2023_RELEASE`, are pinned only in the
Dockerfiles `MINIMAL_IMAGE_DOCKERFILES` names. Every other Dockerfile builds from the hardened base,
which the build passes as `AL2023_IMAGE` and which sets the release for dnf, so `check` also
reports one that gives `AL2023_IMAGE` a default or declares `AL2023_RELEASE`.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSIONS_FILE = REPO_ROOT / "docker" / "al2023" / "versions.env"
DOCKERFILE_GLOBS = (
    "docker/Dockerfile",
    "docker/*.Dockerfile",
    "docker/*/Dockerfile",
    "docker/*/*.Dockerfile",
    "examples/gate-engines/*/Dockerfile",
)
MINIMAL_IMAGE_DOCKERFILES = ("docker/al2023/base.Dockerfile",)
BASE_PINS = frozenset({"AL2023_IMAGE", "AL2023_RELEASE"})
_ARG = re.compile(r"^(?P<lead>[ \t]*ARG[ \t]+)(?P<name>[A-Z0-9_]+)=(?P<value>\S*)[ \t]*$", re.M)
_ARG_DECLARATION = re.compile(r"^[ \t]*ARG[ \t]+(?P<name>[A-Z0-9_]+)(?P<default>=\S*)?", re.M)


def load(path: Path = VERSIONS_FILE) -> dict[str, str]:
    """Return the pins in the versions file, in file order."""
    values: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, separator, value = stripped.partition("=")
        if not separator or not re.fullmatch(r"[A-Z0-9_]+", name):
            raise ValueError(f"{path.name} line {number} is not NAME=value")
        values[name] = value
    return values


def dockerfiles(root: Path = REPO_ROOT) -> list[Path]:
    return sorted({path for pattern in DOCKERFILE_GLOBS for path in root.glob(pattern)})


def builds_from_minimal_image(path: Path, root: Path = REPO_ROOT) -> bool:
    return path.resolve() in {(root / name).resolve() for name in MINIMAL_IMAGE_DOCKERFILES}


def _pins_for(path: Path, pins: Mapping[str, str], root: Path) -> Mapping[str, str]:
    if builds_from_minimal_image(path, root):
        return pins
    return {name: value for name, value in pins.items() if name not in BASE_PINS}


def derived_base_pins(paths: Iterable[Path], root: Path = REPO_ROOT) -> list[str]:
    """Return each default of AL2023_IMAGE and each AL2023_RELEASE in a hardened-base Dockerfile."""
    found = []
    for path in paths:
        if builds_from_minimal_image(path, root):
            continue
        text = path.read_text(encoding="utf-8")
        for match in _ARG_DECLARATION.finditer(text):
            name = match.group("name")
            line = text.count("\n", 0, match.start()) + 1
            if name == "AL2023_IMAGE" and match.group("default") is not None:
                found.append(f"{path.name} line {line} sets a default for AL2023_IMAGE")
            elif name == "AL2023_RELEASE":
                found.append(f"{path.name} line {line} declares AL2023_RELEASE")
    return found


def _arg_default(value: str) -> str:
    """Return the ARG default that sets `value`. Semgrep cannot parse an ARG with no value."""
    return value or '""'


def drift(pins: Mapping[str, str], paths: Iterable[Path], root: Path = REPO_ROOT) -> list[str]:
    """Return each ARG default that names a pin and holds a different value."""
    found = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        path_pins = _pins_for(path, pins, root)
        for match in _ARG.finditer(text):
            name, value = match.group("name"), match.group("value")
            if name in path_pins and value != _arg_default(path_pins[name]):
                line = text.count("\n", 0, match.start()) + 1
                found.append(
                    f"{path.name} line {line} sets {name}={value}, "
                    f"not {_arg_default(path_pins[name])}"
                )
    return found


def update(pins: Mapping[str, str], paths: Iterable[Path], root: Path = REPO_ROOT) -> list[Path]:
    """Rewrite each ARG default that names a pin to the pinned value, returning changed files."""
    changed = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        path_pins = _pins_for(path, pins, root)

        def replace(match: re.Match[str], path_pins: Mapping[str, str] = path_pins) -> str:
            name = match.group("name")
            if name not in path_pins:
                return match.group(0)
            return f"{match.group('lead')}{name}={_arg_default(path_pins[name])}"

        rewritten = _ARG.sub(replace, text)
        if rewritten != text:
            path.write_text(rewritten, encoding="utf-8")
            changed.append(path)
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="Rewrite drifted ARG defaults.")
    args = parser.parse_args(argv)
    pins = load()
    if args.update:
        for path in update(pins, dockerfiles()):
            print(f"[base-versions] updated {path.relative_to(REPO_ROOT)}")
        return 0
    paths = dockerfiles()
    problems = drift(pins, paths) + derived_base_pins(paths)
    for problem in problems:
        print(f"[base-versions] {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
