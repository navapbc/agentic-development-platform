"""Apply an organization's security rules to the lines a change adds, and write SARIF 2.1.0.

The platform runs `bin/scan --against <ref> --json-out <file>` in the checkout and names the
unified diff of the change in `GATE_CHANGES_FILE`, so the engine reads the change without running
git. Each rule in the TOML rules file is a regular expression matched against every line the change
adds to a file its path patterns select. The exit status is 0 with or without findings and 2 for a
rules file the engine cannot load or a missing change file.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

TOOL = "security-policy"
VERSION = "1.0.0"
GIT_TIMEOUT_SECONDS = 120
MAX_UNTRACKED_BYTES = 1_000_000
SEVERITY = {
    "critical": ("error", "9.5"),
    "high": ("error", "8.0"),
    "medium": ("warning", "5.5"),
    "low": ("note", "2.0"),
}
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CHANGES_ENV = "GATE_CHANGES_FILE"


class RulesError(ValueError):
    """The rules file is missing, malformed, or names an unknown severity."""


@dataclass(frozen=True)
class Rule:
    id: str
    description: str
    pattern: re.Pattern[str]
    severity: str
    paths: tuple[str, ...]
    exclude: tuple[str, ...]

    def selects(self, path: str) -> bool:
        return any(fnmatch.fnmatch(path, p) for p in self.paths) and not any(
            fnmatch.fnmatch(path, p) for p in self.exclude
        )


@dataclass(frozen=True)
class Finding:
    rule: Rule
    path: str
    line: int


def load_rules(path: Path) -> list[Rule]:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RulesError(f"cannot read the rules file {path}: {exc}") from exc
    rules = []
    for entry in raw.get("rule", []):
        severity = str(entry.get("severity", "medium")).lower()
        if severity not in SEVERITY:
            raise RulesError(f"rule {entry.get('id')!r} has unknown severity {severity!r}")
        try:
            pattern = re.compile(entry["pattern"])
            rule = Rule(
                id=entry["id"],
                description=entry["description"],
                pattern=pattern,
                severity=severity,
                paths=tuple(entry.get("paths", ["*"])),
                exclude=tuple(entry.get("exclude", [])),
            )
        except (KeyError, re.error) as exc:
            raise RulesError(f"rule {entry.get('id')!r} is invalid: {exc}") from exc
        rules.append(rule)
    return rules


class ChangeError(Exception):
    """The platform supplied no readable change file."""


@dataclass
class FileChange:
    """One file of the change: its first changed line, its added lines, and its diff text."""

    first_line: int = 0
    added: list[tuple[int, str]] = field(default_factory=list)
    text: list[str] = field(default_factory=list)


def read_change(env: Mapping[str, str]) -> str:
    """Return the unified diff of the change from the file GATE_CHANGES_FILE names."""
    path = env.get(CHANGES_ENV, "")
    if not path:
        raise ChangeError(f"{CHANGES_ENV} is not set, so the change under review is unknown")
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ChangeError(f"cannot read the change file {path}: {exc}") from exc


def parse_change(diff: str) -> dict[str, FileChange]:
    """Return each file the change adds or modifies, keyed by its path after the change.

    Hunk line counts decide where a hunk ends, so a content line that starts with `+++ ` is never
    read as a file header.
    """
    files: dict[str, FileChange] = {}
    current: FileChange | None = None
    old_left = new_left = line = 0
    for text in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if current is not None:
                current.text.append(text)
            if text.startswith("+"):
                if current is not None:
                    current.added.append((line, text[1:]))
                line += 1
                new_left -= 1
            elif text.startswith("-"):
                old_left -= 1
            elif not text.startswith("\\"):
                line += 1
                old_left -= 1
                new_left -= 1
            continue
        if text.startswith("diff --git "):
            current = None
        elif text.startswith("+++ "):
            path = text[6:] if text.startswith("+++ b/") else ""
            current = files.setdefault(path, FileChange()) if path else None
        elif hunk := _HUNK.match(text):
            line = int(hunk.group(3))
            old_left = 1 if hunk.group(2) is None else int(hunk.group(2))
            new_left = 1 if hunk.group(4) is None else int(hunk.group(4))
            if current is not None and not current.first_line:
                current.first_line = max(line, 1)
        if current is not None:
            current.text.append(text)
    for change in files.values():
        if change.added:
            change.first_line = change.added[0][0]
    return files


def scan(rules: list[Rule], added: dict[str, list[tuple[int, str]]]) -> list[Finding]:
    findings = []
    for path, lines in sorted(added.items()):
        for rule in rules:
            if not rule.selects(path):
                continue
            findings.extend(
                Finding(rule, path, n) for n, text in lines if rule.pattern.search(text)
            )
    return findings


def sarif(rules: list[Rule], findings: list[Finding]) -> dict:
    """Build the SARIF document. A result names its rule and location, never the matched text,
    so a committed credential is not copied into the gate evidence."""
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": TOOL,
                        "version": VERSION,
                        "rules": [
                            {
                                "id": rule.id,
                                "shortDescription": {"text": rule.description},
                                "defaultConfiguration": {"level": SEVERITY[rule.severity][0]},
                                "properties": {"security-severity": SEVERITY[rule.severity][1]},
                            }
                            for rule in rules
                        ],
                    }
                },
                "results": [
                    {
                        "ruleId": finding.rule.id,
                        "level": SEVERITY[finding.rule.severity][0],
                        "message": {"text": finding.rule.description},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": finding.path},
                                    "region": {"startLine": finding.line},
                                }
                            }
                        ],
                    }
                    for finding in findings
                ],
            }
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--against", required=True, help="Base ref of the change.")
    parser.add_argument("--json-out", required=True, help="File the SARIF document is written to.")
    parser.add_argument(
        "--rules",
        default=os.environ.get("SECURITY_POLICY_RULES", Path(__file__).with_name("rules.toml")),
        help="TOML rules file.",
    )
    args = parser.parse_args(argv)
    try:
        rules = load_rules(Path(args.rules))
    except RulesError as exc:
        print(f"{TOOL}: {exc}", file=sys.stderr)
        return 2
    try:
        change = parse_change(read_change(os.environ))
    except ChangeError as exc:
        print(f"{TOOL}: {exc}", file=sys.stderr)
        return 2
    findings = scan(rules, {path: entry.added for path, entry in change.items()})
    Path(args.json_out).write_text(json.dumps(sarif(rules, findings), indent=2), encoding="utf-8")
    print(f"{TOOL}: {len(findings)} finding(s) from {len(rules)} rule(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
