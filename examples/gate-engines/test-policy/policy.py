"""Report source a change modifies without a matching test change, as review-json.

The platform runs `bin/review --against <ref> --json-out <file>` in the checkout and names the
unified diff of the change in `GATE_CHANGES_FILE`, so the engine reads the change without running
git. A deterministic step decides the findings from the path mappings in the TOML rules file. When
there are findings and the platform has injected its model gateway, one call asks the model for
suggested test cases, which go only into each finding's detail. A failed or slow call leaves a fixed
detail, so the findings and the gate result do not depend on the model. The exit status is 0 with or
without findings and 2 for a rules file the engine cannot load or a missing change file.
"""

from __future__ import annotations

import argparse
import fnmatch
import glob
import http.client
import json
import os
import re
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

TOOL = "test-policy"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
MODEL_TIMEOUT_SECONDS = 60
GIT_TIMEOUT_SECONDS = 120
MAX_DIFF_CHARS_PER_FILE = 6_000
MAX_SUGGESTIONS = 5
FIXED_DETAIL = (
    "The change modifies this file and changes no test that the rules map to it. Add or update "
    "a test that exercises the changed behavior."
)
SYSTEM_PROMPT = (
    "You suggest unit test cases for source changes that arrived without tests. Reply with one "
    "JSON object only. Its keys are the file paths you were given, and each value is a list of at "
    f"most {MAX_SUGGESTIONS} short test case descriptions for the changed behavior in that file."
)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CHANGES_ENV = "GATE_CHANGES_FILE"


class RulesError(ValueError):
    """The rules file is missing, malformed, or names an unknown severity."""


@dataclass(frozen=True)
class PathMapping:
    name: str
    sources: tuple[str, ...]
    exclude: tuple[str, ...]
    tests: tuple[str, ...]
    severity: str

    def covers(self, path: str) -> bool:
        return any(fnmatch.fnmatch(path, p) for p in self.sources) and not any(
            fnmatch.fnmatch(path, p) for p in self.exclude
        )

    def test_globs(self, path: str) -> list[str]:
        stem = glob.escape(PurePosixPath(path).stem)
        return [pattern.replace("{stem}", stem) for pattern in self.tests]


@dataclass(frozen=True)
class Uncovered:
    path: str
    line: int
    mapping: PathMapping


def load_rules(path: Path) -> list[PathMapping]:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RulesError(f"cannot read the rules file {path}: {exc}") from exc
    mappings = []
    for entry in raw.get("mapping", []):
        severity = str(entry.get("severity", "MEDIUM")).upper()
        if severity not in SEVERITIES:
            raise RulesError(f"mapping {entry.get('name')!r} has unknown severity {severity!r}")
        try:
            mappings.append(
                PathMapping(
                    name=entry["name"],
                    sources=tuple(entry["sources"]),
                    exclude=tuple(entry.get("exclude", [])),
                    tests=tuple(entry["tests"]),
                    severity=severity,
                )
            )
        except KeyError as exc:
            raise RulesError(f"mapping {entry.get('name')!r} lacks {exc}") from exc
    return mappings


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


def uncovered(mappings: list[PathMapping], changed: Mapping[str, int]) -> list[Uncovered]:
    found = []
    for path, line in sorted(changed.items()):
        mapping = next((m for m in mappings if m.covers(path)), None)
        if mapping is None:
            continue
        patterns = mapping.test_globs(path)
        tested = any(
            other != path and fnmatch.fnmatch(other, pattern)
            for other in changed
            for pattern in patterns
        )
        if not tested:
            found.append(Uncovered(path, line, mapping))
    return found


def suggest_tests(changes: Mapping[str, str], env: Mapping[str, str]) -> dict[str, list[str]]:
    """Ask the platform's model gateway for test cases, returning none when it is unavailable.

    The gateway speaks the Anthropic Messages API, and every call it receives passes through the
    platform's guardrails and tracing. The Langfuse headers the platform sets group this call
    under the run in the trace view.
    """
    base_url, model = env.get("ANTHROPIC_BASE_URL", ""), env.get("AI_REVIEW_MODEL", "")
    if not changes or not base_url.startswith(("http://", "https://")) or not model:
        return {}
    api_key = env.get("ANTHROPIC_API_KEY", "")
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        "authorization": "Bearer " + api_key,
        "x-api-key": api_key,
    }
    for line in env.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines():
        name, _, value = line.partition(":")
        if name.strip():
            headers[name.strip()] = value.strip()
    prompt = "\n\n".join(f"File: {path}\n```diff\n{diff}\n```" for path, diff in changes.items())
    body = {
        "model": model,
        "max_tokens": 2048,
        "temperature": 0,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": prompt}],
    }
    try:
        payload = _messages(f"{base_url.rstrip('/')}/v1/messages", headers, body)
    except (OSError, http.client.HTTPException, GatewayError, ValueError) as exc:
        print(f"{TOOL}: no test suggestions, the gateway call failed: {exc}", file=sys.stderr)
        return {}
    text = "".join(
        block.get("text", "") for block in payload.get("content", []) if block.get("type") == "text"
    )
    return parse_suggestions(text, set(changes))


class GatewayError(Exception):
    """The gateway answered with an error status."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


def _messages(url: str, headers: Mapping[str, str], body: dict) -> dict:
    try:
        return _post(url, headers, body)
    except GatewayError as exc:
        # Some models, such as Claude Opus 5.5 on Bedrock, refuse the temperature parameter.
        if exc.status == 400 and "temperature" in exc.body:
            return _post(url, headers, {k: v for k, v in body.items() if k != "temperature"})
        raise


def _post(url: str, headers: Mapping[str, str], body: dict) -> dict:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{url} is not an http or https URL")
    connection_type = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_type(parts.hostname, parts.port, timeout=MODEL_TIMEOUT_SECONDS)
    try:
        path = f"{parts.path or '/'}?{parts.query}" if parts.query else parts.path or "/"
        connection.request("POST", path, body=json.dumps(body).encode(), headers=dict(headers))
        response = connection.getresponse()
        content = response.read()
    finally:
        connection.close()
    if response.status >= 400:
        raise GatewayError(response.status, content.decode("utf-8", "replace"))
    return json.loads(content)


def parse_suggestions(text: str, paths: set[str]) -> dict[str, list[str]]:
    start, end = text.find("{"), text.rfind("}")
    try:
        raw = json.loads(text[start : end + 1]) if start >= 0 else {}
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        path: [str(item)[:300] for item in cases if isinstance(item, str)][:MAX_SUGGESTIONS]
        for path, cases in raw.items()
        if path in paths and isinstance(cases, list)
    }


def review(findings: list[Uncovered], suggestions: Mapping[str, list[str]]) -> dict:
    comments = []
    for finding in findings:
        detail = FIXED_DETAIL
        if suggestions.get(finding.path):
            cases = "\n".join(f"- {case}" for case in suggestions[finding.path])
            detail = f"{FIXED_DETAIL}\n\nSuggested test cases:\n{cases}"
        comments.append(
            {
                "path": finding.path,
                "line": finding.line,
                "severity": finding.mapping.severity,
                "title": f"{finding.path} changes without a {finding.mapping.name} test change",
                "detail": detail,
                "category": "test-coverage",
            }
        )
    action = "REQUEST_CHANGES" if comments else "APPROVE"
    summary = f"{len(comments)} changed source file(s) without a test change"
    return {"review_action": action, "summary": summary, "comments": comments}


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--against", required=True, help="Base ref of the change.")
    parser.add_argument("--json-out", required=True, help="File the review JSON is written to.")
    parser.add_argument(
        "--rules",
        default=os.environ.get("TEST_POLICY_RULES", Path(__file__).with_name("rules.toml")),
        help="TOML rules file.",
    )
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        mappings = load_rules(Path(args.rules))
    except RulesError as exc:
        print(f"{TOOL}: {exc}", file=sys.stderr)
        return 2
    try:
        change = parse_change(read_change(env))
    except ChangeError as exc:
        print(f"{TOOL}: {exc}", file=sys.stderr)
        return 2
    findings = uncovered(mappings, {path: entry.first_line for path, entry in change.items()})
    changes = {
        finding.path: "\n".join(change[finding.path].text)[:MAX_DIFF_CHARS_PER_FILE]
        for finding in findings
    }
    document = review(findings, suggest_tests(changes, env))
    Path(args.json_out).write_text(json.dumps(document, indent=2), encoding="utf-8")
    print(f"{TOOL}: {document['summary']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
