"""The change a gate engine reviews, as one unified diff the platform computes.

The diff compares the checkout's working tree with the merge base of the base ref and `HEAD`, so
later commits on the base branch are not counted, and adds each untracked file as a new file. The
platform writes it to a file outside the checkout and names that file in `GATE_CHANGES_FILE`, so
an engine reads the change without running git itself.
"""

from __future__ import annotations

import os
from pathlib import Path

from services import process

CHANGES_ENV = "GATE_CHANGES_FILE"
CHANGES_FILE = "changes.diff"
MAX_UNTRACKED_BYTES = 1_000_000
_GIT_TIMEOUT_SECONDS = 120.0


async def _git(repo_root: str, *args: str, check: bool = True) -> str:
    result = await process.run_async(
        ["git", "-c", "core.quotePath=false", *args],
        timeout=_GIT_TIMEOUT_SECONDS,
        cwd=repo_root,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if check and result.returncode != 0:
        raise process.CalledProcessError(
            result.returncode, ["git", *args], result.stdout, result.stderr
        )
    return result.stdout.decode("utf-8", "replace")


def _new_file(path: str, text: str) -> str:
    lines = text.splitlines()
    header = f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
    if not lines:
        return header
    body = "".join(f"+{line}\n" for line in lines)
    tail = "" if text.endswith("\n") else "\\ No newline at end of file\n"
    return f"{header}@@ -0,0 +1,{len(lines)} @@\n{body}{tail}"


def _text_of(path: Path) -> str | None:
    """Return a file's text, or None for a file too large or not text."""
    try:
        if path.stat().st_size > MAX_UNTRACKED_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    return data.decode("utf-8", "replace")


async def change_diff(repo_root: str, base_ref: str) -> str:
    """Return the unified diff of the change in `repo_root` against the merge base of `base_ref`."""
    base = (await _git(repo_root, "merge-base", base_ref, "HEAD", check=False)).strip() or base_ref
    tracked = await _git(
        repo_root, "diff", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", base
    )
    untracked = await _git(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
    added = []
    for name in sorted(filter(None, untracked.split("\0"))):
        text = _text_of(Path(repo_root) / name)
        if text is not None:
            added.append(_new_file(name, text))
    return tracked + "".join(added)


async def write_change(repo_root: str, base_ref: str, directory: Path) -> Path:
    """Write the change of `repo_root` into `directory` and return the file."""
    path = directory / CHANGES_FILE
    path.write_text(await change_diff(repo_root, base_ref), encoding="utf-8")
    return path
