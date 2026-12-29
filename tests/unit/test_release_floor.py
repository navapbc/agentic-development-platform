from __future__ import annotations

import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from adapters.interfaces.security_scanner import SUBPROCESS_IMAGE
from services.integration.credentials import ConfigError
from services.orchestration.release_floor import (
    NO_IMAGE_RECORD,
    load_release_floor,
    parse_release_floor,
    recorded_image,
)
from services.orchestration.suspension import is_newer_build

REPO_ROOT = Path(__file__).resolve().parents[2]


def _entry(minimum_build: str = "0.3.0.20261130160000", **fields) -> dict:
    return {
        "minimum_build": minimum_build,
        "reason": "the push path dropped the claim check",
        "advisory": "Redo parked runs on the current version",
        **fields,
    }


def _floor(*entries: dict):
    return parse_release_floor({"config_version": 1, "floors": list(entries)}, "release-floor.yaml")


def test_an_empty_list_has_no_floor_and_no_build_is_below_it() -> None:
    floor = _floor()

    assert floor.minimum_build == ""
    assert not floor.below("0.1.0.20200101000000")


def test_a_build_minted_before_the_stamp_is_below_the_floor_and_one_at_it_is_not() -> None:
    floor = _floor(_entry("0.3.0.20261130160000"))

    assert floor.below("0.3.0.20261130155959")
    assert not floor.below("0.3.0.20261130160000")
    assert not floor.below("0.3.0.20261201000000")


def test_the_highest_entry_is_the_floor_and_names_its_reason() -> None:
    floor = _floor(_entry("0.3.0.20261130160000"), _entry("0.3.0.20261201090000", reason="later"))

    assert floor.minimum_build == "0.3.0.20261201090000"
    entry = floor.entry_below("0.3.0.20261201000000")
    assert entry is not None
    assert entry.reason == "later"


@pytest.mark.parametrize("missing", ["minimum_build", "reason", "advisory"])
def test_an_entry_without_a_required_field_is_refused(missing: str) -> None:
    entry = _entry()
    del entry[missing]

    with pytest.raises(ConfigError, match=f"floors\\[0\\] needs {missing}"):
        _floor(entry)


def test_an_entry_whose_build_is_not_a_release_build_id_is_refused() -> None:
    with pytest.raises(ConfigError, match="floors\\[0\\].minimum_build '0.3.0' is not a build ID"):
        _floor(_entry("0.3.0"))


def test_a_lowered_floor_is_refused() -> None:
    with pytest.raises(ConfigError, match="floors\\[1\\] lowers the floor"):
        _floor(_entry("0.3.0.20261201090000"), _entry("0.3.0.20261130160000"))


def test_an_unknown_invalidated_stage_is_refused() -> None:
    with pytest.raises(ConfigError, match="floors\\[0\\].invalidates\\[0\\] names stage 'deploy'"):
        _floor(_entry(invalidates=[{"stage": "deploy"}]))


def test_a_build_wide_invalidation_applies_only_below_its_floor() -> None:
    floor = _floor(_entry("0.3.0.20261130160000", invalidates=[{"stage": "plan"}]))

    assert floor.invalidated_stages("0.3.0.20261130150000", ()) == {"plan"}
    assert floor.invalidated_stages("0.3.0.20261130170000", ()) == set()


def test_a_digest_invalidation_matches_the_exact_image_reference_only() -> None:
    digest = "sha256:" + "a" * 64
    floor = _floor(_entry(invalidates=[{"stage": "gates", "digests": [digest]}]))
    used = f"registry.example/semgrep:1.177.0@{digest}"
    other = "registry.example/semgrep:1.177.0@sha256:" + "b" * 64

    assert floor.invalidated_stages("0.3.0.20261201000000", [used]) == {"gates"}
    assert floor.invalidated_stages("0.3.0.20261201000000", [other]) == set()
    assert floor.invalidated_stages("0.3.0.20261201000000", [SUBPROCESS_IMAGE]) == set()
    assert floor.invalidated_stages("0.3.0.20261201000000", [NO_IMAGE_RECORD]) == {"gates"}


def test_scanner_evidence_without_an_image_field_counts_as_affected_by_a_digest_entry() -> None:
    digest = "sha256:" + "a" * 64
    floor = _floor(_entry(invalidates=[{"stage": "gates", "digests": [digest]}]))
    images = [recorded_image({"gate": "semgrep", "verdict": "pass"})]

    assert floor.invalidated_stages("0.3.0.20261201000000", images) == {"gates"}


def test_the_committed_release_file_loads_and_passes_its_release_checks() -> None:
    floor = load_release_floor()
    version = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
    now = f"{version}.{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}"

    for entry in floor.entries:
        prefix = entry.minimum_build.rsplit(".", 1)[0]
        assert not is_newer_build(f"{prefix}.0", f"{version}.0"), entry.minimum_build
        assert not is_newer_build(entry.minimum_build, now), entry.minimum_build


def test_an_entry_from_an_earlier_package_version_stays_valid_after_a_version_bump() -> None:
    floor = _floor(_entry("0.3.0.20261130160000"))

    assert floor.below("0.3.0.20261130150000")
    assert not floor.below("0.4.0.20261201000000")


def _floor_check(monkeypatch, argv: list[str], *entries: dict) -> int:
    from scripts import release_floor_check

    monkeypatch.setattr(release_floor_check, "load_release_floor", lambda: _floor(*entries))
    return release_floor_check.main(argv)


def test_the_floor_check_refuses_a_build_below_its_own_floor(monkeypatch, capsys) -> None:
    from scripts.release_floor_check import BELOW_OWN_FLOOR_EXIT

    assert _floor_check(monkeypatch, ["--build", "0.3.0.20261130150000"], _entry()) == (
        BELOW_OWN_FLOOR_EXIT
    )
    assert _floor_check(monkeypatch, ["--build", "0.3.0.20261130170000"], _entry()) == 0
    assert "[release-floor] floor 0.3.0.20261130160000" in capsys.readouterr().out


def test_the_floor_check_refuses_a_floor_above_the_one_given(monkeypatch) -> None:
    from scripts.release_floor_check import LOWER_FLOOR_EXIT

    assert _floor_check(monkeypatch, ["--not-above", "none"], _entry()) == LOWER_FLOOR_EXIT
    assert (
        _floor_check(monkeypatch, ["--not-above", "0.3.0.20261130150000"], _entry())
        == LOWER_FLOOR_EXIT
    )
    assert _floor_check(monkeypatch, ["--not-above", "0.3.0.20261130160000"], _entry()) == 0
    assert _floor_check(monkeypatch, ["--not-above", "none"]) == 0
