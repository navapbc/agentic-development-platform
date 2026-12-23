"""Every platform Dockerfile builds on the pins in docker/al2023/versions.env."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts import base_versions
from scripts.publish_temporal_images import HARDENED_BASE_FILES, ImageSpec, content_hash


def test_every_dockerfile_pin_matches_the_versions_file() -> None:
    assert base_versions.drift(base_versions.load(), base_versions.dockerfiles()) == []


def test_the_pin_check_covers_the_platform_and_hardened_base_dockerfiles() -> None:
    covered = {path.relative_to(base_versions.REPO_ROOT) for path in base_versions.dockerfiles()}

    assert {Path("docker/Dockerfile"), Path("docker/al2023/base.Dockerfile")} <= covered


def test_update_rewrites_only_the_drifted_pins(tmp_path: Path) -> None:
    dockerfile = tmp_path / "x.Dockerfile"
    dockerfile.write_text(
        "ARG OPA_VERSION=v1.0.0\nFROM scratch\nARG GO_VERSION=1.0\nARG OTHER=keep\n",
        encoding="utf-8",
    )
    pins = {"OPA_VERSION": "v1.23.2", "GO_VERSION": "1.27.4"}

    assert base_versions.drift(pins, [dockerfile]) == [
        "x.Dockerfile line 1 sets OPA_VERSION=v1.0.0, not v1.23.2",
        "x.Dockerfile line 3 sets GO_VERSION=1.0, not 1.27.4",
    ]
    assert base_versions.update(pins, [dockerfile]) == [dockerfile]
    assert dockerfile.read_text(encoding="utf-8") == (
        "ARG OPA_VERSION=v1.23.2\nFROM scratch\nARG GO_VERSION=1.27.4\nARG OTHER=keep\n"
    )
    assert base_versions.drift(pins, [dockerfile]) == []


def test_the_base_pins_are_kept_only_in_the_minimal_image_dockerfiles(tmp_path: Path) -> None:
    base = tmp_path / base_versions.MINIMAL_IMAGE_DOCKERFILES[0]
    base.parent.mkdir(parents=True)
    base.write_text(
        "ARG AL2023_IMAGE=old\nFROM ${AL2023_IMAGE}\nARG AL2023_RELEASE=1\n", encoding="utf-8"
    )
    derived = tmp_path / "derived.Dockerfile"
    derived.write_text(
        "ARG AL2023_IMAGE=old\nFROM ${AL2023_IMAGE}\nARG AL2023_RELEASE=1\n", encoding="utf-8"
    )
    pins = {"AL2023_IMAGE": "new", "AL2023_RELEASE": "2"}

    assert base_versions.drift(pins, [base, derived], tmp_path) == [
        "base.Dockerfile line 1 sets AL2023_IMAGE=old, not new",
        "base.Dockerfile line 3 sets AL2023_RELEASE=1, not 2",
    ]
    assert base_versions.update(pins, [base, derived], tmp_path) == [base]
    assert base_versions.derived_base_pins([base, derived], tmp_path) == [
        "derived.Dockerfile line 1 sets a default for AL2023_IMAGE",
        "derived.Dockerfile line 3 declares AL2023_RELEASE",
    ]


def test_no_hardened_base_dockerfile_pins_the_minimal_image_or_the_release() -> None:
    paths = base_versions.dockerfiles()
    minimal = {base_versions.REPO_ROOT / name for name in base_versions.MINIMAL_IMAGE_DOCKERFILES}

    assert minimal <= set(paths)
    assert base_versions.derived_base_pins(paths) == []


def test_a_malformed_versions_line_is_refused(tmp_path: Path) -> None:
    versions = tmp_path / "versions.env"
    versions.write_text("GO_VERSION=1.27.4\nnot a pin\n", encoding="utf-8")

    with pytest.raises(ValueError, match="line 2 is not NAME=value"):
        base_versions.load(versions)


def test_update_keeps_the_blank_lines_around_a_pin(tmp_path: Path) -> None:
    dockerfile = tmp_path / "x.Dockerfile"
    dockerfile.write_text("ARG GO_VERSION=1.0\n\nFROM scratch\n", encoding="utf-8")

    base_versions.update({"GO_VERSION": "1.27.4"}, [dockerfile])

    assert dockerfile.read_text(encoding="utf-8") == "ARG GO_VERSION=1.27.4\n\nFROM scratch\n"


def test_an_empty_pin_is_written_as_a_quoted_empty_default(tmp_path: Path) -> None:
    dockerfile = tmp_path / "x.Dockerfile"
    dockerfile.write_text("ARG TRIVY_GO_GET=x@v1\nFROM scratch\n", encoding="utf-8")
    pins = {"TRIVY_GO_GET": ""}

    base_versions.update(pins, [dockerfile])

    assert dockerfile.read_text(encoding="utf-8") == 'ARG TRIVY_GO_GET=""\nFROM scratch\n'
    assert base_versions.drift(pins, [dockerfile]) == []


def test_a_release_bump_retags_an_image_built_on_the_base(tmp_path: Path) -> None:
    spec = ImageSpec("tls-sidecar", "docker/tls-sidecar.Dockerfile", ())
    for name in (*HARDENED_BASE_FILES, spec.dockerfile):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes((base_versions.REPO_ROOT / name).read_bytes())
    before = content_hash(spec, tmp_path)
    paths = [tmp_path / name for name in (HARDENED_BASE_FILES[0], spec.dockerfile)]

    changed = base_versions.update({"AL2023_RELEASE": "2023.99.20991231"}, paths, tmp_path)

    assert changed == [tmp_path / HARDENED_BASE_FILES[0]]
    assert content_hash(spec, tmp_path) != before
