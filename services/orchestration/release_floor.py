"""The release floor: worker builds a release declares unsafe, and the results they invalidate.

`config/platform/release-floor.yaml` holds an append-only list of floor entries. An entry's
`minimum_build` is a build ID whose timestamp is the moment the entry was written, so every build
minted before that moment is below the floor. The list only rises, so the highest entry is the
floor, and entries from an earlier package version stay valid after a version bump.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.integration.credentials import (
    ConfigError,
    current_config_version,
    load_platform_config,
)
from services.orchestration.suspension import is_newer_build

RELEASE_FLOOR_FILE = "release-floor"
PLAN = "plan"
IMPLEMENTATION = "implementation"
REVIEW = "review"
GATES = "gates"
STAGES = (PLAN, IMPLEMENTATION, REVIEW, GATES)
NO_IMAGE_RECORD = ""

_BUILD_ID = re.compile(r"^\d+\.\d+\.\d+\.\d{14}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_REQUIRED = ("minimum_build", "reason", "advisory")


@dataclass(frozen=True)
class Invalidation:
    stage: str
    digests: tuple[str, ...] = ()

    def covers(self, entry_floor: str, build_id: str, images: Iterable[str]) -> bool:
        if not self.digests:
            return is_newer_build(entry_floor, build_id)
        return any(_matches(image, self.digests) for image in images)


@dataclass(frozen=True)
class FloorEntry:
    minimum_build: str
    reason: str
    advisory: str
    invalidates: tuple[Invalidation, ...] = ()


@dataclass(frozen=True)
class ReleaseFloor:
    entries: tuple[FloorEntry, ...] = ()

    @property
    def minimum_build(self) -> str:
        return self.entries[-1].minimum_build if self.entries else ""

    def below(self, build_id: str) -> bool:
        return bool(self.entries) and is_newer_build(self.minimum_build, build_id)

    def entry_below(self, build_id: str) -> FloorEntry | None:
        for entry in reversed(self.entries):
            if is_newer_build(entry.minimum_build, build_id):
                return entry
        return None

    def invalidated_stages(self, build_id: str, images: Iterable[str]) -> set[str]:
        """Return the stages whose output a build or the scanner images it used invalidate.

        `images` are the scanner image references a run's evidence recorded. `NO_IMAGE_RECORD`
        stands for evidence that predates the record and counts as matching every digest.
        """
        used = tuple(images)
        return {
            invalidation.stage
            for entry in self.entries
            for invalidation in entry.invalidates
            if invalidation.covers(entry.minimum_build, build_id, used)
        }


def recorded_image(evidence_metadata: Mapping[str, Any]) -> str:
    return str(evidence_metadata.get("image", NO_IMAGE_RECORD))


def _matches(image: str, digests: tuple[str, ...]) -> bool:
    if image == NO_IMAGE_RECORD:
        return True
    return any(image.endswith(f"@{digest}") for digest in digests)


def parse_release_floor(raw: Mapping[str, Any], source: str) -> ReleaseFloor:
    expected = current_config_version(RELEASE_FLOOR_FILE)
    if raw.get("config_version") != expected:
        raise ConfigError(f"{source} needs config_version: {expected}")
    floors = raw.get("floors") or []
    if not isinstance(floors, list):
        raise ConfigError(f"{source} floors must be a list of floor entries")
    entries: list[FloorEntry] = []
    for index, item in enumerate(floors):
        label = f"{source} floors[{index}]"
        entry = _entry(item, label)
        if entries and not is_newer_build(entry.minimum_build, entries[-1].minimum_build):
            raise ConfigError(f"{label} lowers the floor below {entries[-1].minimum_build}")
        entries.append(entry)
    return ReleaseFloor(tuple(entries))


def _entry(item: Any, label: str) -> FloorEntry:
    if not isinstance(item, Mapping):
        raise ConfigError(f"{label} must be a mapping")
    for field in _REQUIRED:
        if not str(item.get(field) or "").strip():
            raise ConfigError(f"{label} needs {field}")
    minimum_build = str(item["minimum_build"]).strip()
    if not _BUILD_ID.match(minimum_build):
        raise ConfigError(
            f"{label}.minimum_build {minimum_build!r} is not a build ID, "
            "<version>.<UTC YYYYmmddHHMMSS>"
        )
    invalidates = item.get("invalidates") or []
    if not isinstance(invalidates, list):
        raise ConfigError(f"{label}.invalidates must be a list")
    return FloorEntry(
        minimum_build=minimum_build,
        reason=str(item["reason"]).strip(),
        advisory=str(item["advisory"]).strip(),
        invalidates=tuple(
            _invalidation(entry, f"{label}.invalidates[{index}]")
            for index, entry in enumerate(invalidates)
        ),
    )


def _invalidation(item: Any, label: str) -> Invalidation:
    if isinstance(item, str):
        item = {"stage": item}
    if not isinstance(item, Mapping):
        raise ConfigError(f"{label} must be a stage name or a mapping")
    stage = str(item.get("stage") or "")
    if stage not in STAGES:
        raise ConfigError(f"{label} names stage {stage!r}, and the stages are {', '.join(STAGES)}")
    digests = item.get("digests") or []
    if not isinstance(digests, list) or not all(_DIGEST.match(str(d)) for d in digests):
        raise ConfigError(f"{label}.digests must be a list of sha256:<64 hex> digests")
    return Invalidation(stage=stage, digests=tuple(str(d) for d in digests))


def load_release_floor(*, root: Path | None = None) -> ReleaseFloor:
    raw = load_platform_config(RELEASE_FLOOR_FILE, root=root)
    return parse_release_floor(raw, f"config/platform/{RELEASE_FLOOR_FILE}.yaml")
