"""Check and update the Semgrep Registry rule packs `docker/semgrep/rules.lock` pins.

The semgrep image downloads each pack from `https://semgrep.dev/c/<pack>` at build time and refuses
one whose SHA-256 differs from its pin, so a scan in a pod with no internet egress reads a fixed
rule set. `check` downloads each pack, compares its digest with the pin, and writes a markdown
section the daily `publish-images` report includes. A pack the check cannot download is recorded
with its error and never fails the run. `update` rewrites the pins to the current content, and a
rebuild of the semgrep image then carries it.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCK = REPO_ROOT / "docker" / "semgrep" / "rules.lock"
REGISTRY = "https://semgrep.dev/c"
REPORT = "semgrep-rules.md"
# The registry serves a pack as YAML to an uncompressed request and as JSON to one that accepts
# gzip, so the image build and the check both ask for the uncompressed YAML the pins name.
REQUEST_HEADERS = {"Accept-Encoding": "identity"}
_FETCH_TIMEOUT_SECONDS = 60.0

Fetch = Callable[[str], bytes]


@dataclass(frozen=True)
class Pin:
    pack: str
    digest: str


@dataclass(frozen=True)
class PackStatus:
    pack: str
    pinned: str
    current: str = ""
    error: str = ""

    @property
    def changed(self) -> bool:
        return bool(self.current) and self.current != self.pinned


def read_lock(path: Path = LOCK) -> tuple[list[str], list[Pin]]:
    """Return the lock's comment header and its pins, in file order."""
    header: list[str] = []
    pins: list[Pin] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") and not pins:
            header.append(line)
        elif line.strip() and not line.startswith("#"):
            pack, digest = line.split()
            pins.append(Pin(pack, digest))
    return header, pins


def fetch_pack(pack: str) -> bytes:
    import httpx

    response = httpx.get(
        f"{REGISTRY}/{pack}",
        headers=REQUEST_HEADERS,
        timeout=_FETCH_TIMEOUT_SECONDS,
        follow_redirects=True,
    )
    response.raise_for_status()
    return response.content


def check(pins: Sequence[Pin], fetch: Fetch = fetch_pack) -> list[PackStatus]:
    statuses = []
    for pin in pins:
        try:
            current = hashlib.sha256(fetch(pin.pack)).hexdigest()
        except Exception as exc:  # noqa: BLE001
            statuses.append(PackStatus(pin.pack, pin.digest, error=f"{type(exc).__name__}: {exc}"))
            continue
        statuses.append(PackStatus(pin.pack, pin.digest, current=current))
    return statuses


def markdown(statuses: Sequence[PackStatus]) -> str:
    lines = [
        "## Semgrep rule packs",
        "",
        "| Pack | Pinned | Current | Status |",
        "| --- | --- | --- | --- |",
    ]
    for status in statuses:
        if status.error:
            state = f"not checked, {status.error}"
        else:
            state = "changed" if status.changed else "current"
        current = status.current[:12] or "-"
        lines.append(f"| `{status.pack}` | `{status.pinned[:12]}` | `{current}` | {state} |")
    if any(status.changed for status in statuses):
        lines += [
            "",
            "Run `inv semgrep-rules-update`, review the rule changes, and publish the semgrep "
            "image so the scanners use the current packs.",
        ]
    return "\n".join(lines) + "\n"


def update(path: Path = LOCK, fetch: Fetch = fetch_pack) -> list[str]:
    """Rewrite each pin to the pack's current digest, and return the packs that changed."""
    header, pins = read_lock(path)
    statuses = check(pins, fetch)
    failed = [status for status in statuses if status.error]
    if failed:
        raise RuntimeError(
            "; ".join(f"{status.pack} could not be downloaded, {status.error}" for status in failed)
        )
    lines = [*header, *(f"{status.pack} {status.current}" for status in statuses)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [status.pack for status in statuses if status.changed]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("check", help="Report each pack whose content changed.")
    checking.add_argument("--report-dir", type=Path, default=Path("image-report"))
    commands.add_parser("update", help="Rewrite the pins to the current content.")
    args = parser.parse_args(argv)
    if args.command == "check":
        statuses = check(read_lock()[1])
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / REPORT).write_text(markdown(statuses), encoding="utf-8")
        for status in statuses:
            state = status.error or ("changed" if status.changed else "current")
            print(f"[semgrep-rules] {status.pack}: {state}")
        return 0
    try:
        changed = update()
    except RuntimeError as exc:
        print(f"[semgrep-rules] {exc}", file=sys.stderr)
        return 1
    print(f"[semgrep-rules] updated {', '.join(changed)}" if changed else "[semgrep-rules] current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
