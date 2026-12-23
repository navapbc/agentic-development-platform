"""Every relative link in the README and the documentation reaches an existing file and heading."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_FENCE = re.compile(r"^\s*(```|~~~)")
_LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CODE = re.compile(r"`[^`]*`")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")


def documents() -> list[Path]:
    """Return the README and every page of the documentation section, without the plans."""
    pages = [ROOT / "README.md"]
    pages += sorted(
        path
        for path in (ROOT / "docs").rglob("*.md")
        if path.relative_to(ROOT / "docs").parts[0] not in ("plans", "solutions")
    )
    return pages


def _lines(path: Path) -> list[str]:
    """Return the lines outside fenced code blocks."""
    kept, fenced = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            kept.append(line)
    return kept


def slug(heading: str) -> str:
    """Return the anchor GitHub gives a heading."""
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).replace("`", "").strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    found = set()
    for line in _lines(path):
        match = _HEADING.match(line)
        if not match:
            continue
        base = slug(match.group(2))
        count = seen.get(base, 0)
        seen[base] = count + 1
        found.add(base if count == 0 else f"{base}-{count}")
    return found


def broken_links(path: Path) -> list[str]:
    problems = []
    for line in _lines(path):
        for target in _LINK.findall(_CODE.sub("", line)):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue
            location, _, anchor = target.partition("#")
            resolved = (path.parent / location).resolve() if location else path
            if not resolved.exists():
                problems.append(f"{path.relative_to(ROOT)}: {target} names no file")
            elif anchor and resolved.suffix == ".md" and anchor not in anchors(resolved):
                problems.append(f"{path.relative_to(ROOT)}: {target} names no heading")
    return problems


def test_every_relative_link_resolves_to_a_file_and_a_heading() -> None:
    problems = [problem for path in documents() for problem in broken_links(path)]

    assert problems == []


def test_a_broken_link_is_reported_naming_the_file_and_the_link(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    (tmp_path / "guide.md").write_text("# Guide\n\n## Setup\n", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text(
        "See [setup](guide.md#setup), [missing](gone.md), and [anchor](guide.md#teardown).\n",
        encoding="utf-8",
    )

    assert broken_links(page) == [
        "page.md: gone.md names no file",
        "page.md: guide.md#teardown names no heading",
    ]
