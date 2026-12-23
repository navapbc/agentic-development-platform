"""The rule pack pins change only through an update, and the daily check reports drift."""

from __future__ import annotations

import hashlib
from pathlib import Path

from scripts import semgrep_rules


def _lock(path: Path, pins: dict[str, bytes]) -> Path:
    lines = ["# header"] + [
        f"{pack} {hashlib.sha256(body).hexdigest()}" for pack, body in pins.items()
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_the_check_reports_a_changed_pack_and_one_it_could_not_download(tmp_path):
    lock = _lock(
        tmp_path / "rules.lock", {"p/default": b"old", "p/python": b"same", "p/java": b"x"}
    )
    served = {"p/default": b"new", "p/python": b"same"}

    def fetch(pack: str) -> bytes:
        if pack not in served:
            raise OSError("unreachable")
        return served[pack]

    statuses = semgrep_rules.check(semgrep_rules.read_lock(lock)[1], fetch)
    report = semgrep_rules.markdown(statuses)

    assert [(s.pack, s.changed, bool(s.error)) for s in statuses] == [
        ("p/default", True, False),
        ("p/python", False, False),
        ("p/java", False, True),
    ]
    assert "| `p/default` |" in report and "| changed |" in report
    assert "not checked, OSError: unreachable" in report
    assert "inv semgrep-rules-update" in report


def test_an_update_rewrites_the_pins_and_keeps_the_header(tmp_path):
    lock = _lock(tmp_path / "rules.lock", {"p/default": b"old", "p/python": b"same"})
    served = {"p/default": b"new", "p/python": b"same"}

    changed = semgrep_rules.update(lock, served.__getitem__)

    header, pins = semgrep_rules.read_lock(lock)
    assert changed == ["p/default"]
    assert header == ["# header"]
    assert {pin.pack: pin.digest for pin in pins} == {
        pack: hashlib.sha256(body).hexdigest() for pack, body in served.items()
    }


def test_the_image_build_downloads_and_checks_each_pinned_pack():
    dockerfile = (semgrep_rules.REPO_ROOT / "docker" / "semgrep.Dockerfile").read_text()
    _, pins = semgrep_rules.read_lock()

    assert "COPY docker/semgrep/rules.lock" in dockerfile
    assert "sha256sum -c" in dockerfile and f"{semgrep_rules.REGISTRY}/$pack" in dockerfile
    assert "Accept-Encoding: identity" in dockerfile
    assert {pin.pack for pin in pins} >= {
        "p/default",
        "p/python",
        "p/typescript",
        "p/java",
        "p/golang",
    }
    assert all(len(pin.digest) == 64 for pin in pins)
