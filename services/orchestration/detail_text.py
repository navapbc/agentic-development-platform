"""Bound and mask the detail text an alert carries to Slack, email, and the ticket."""

from __future__ import annotations

import re
from collections.abc import Callable
from itertools import accumulate

DETAIL_LINE_LIMIT = 40
DETAIL_CHAR_LIMIT = 4000


_OMISSION_NOTE = re.compile(r"\[(\d+) lines and (\d+) characters omitted\]")


def _omission_note(lines: int, characters: int) -> str:
    return f"[{lines} lines and {characters} characters omitted]"


def _split_at_note(lines: list[str], line_limit: int) -> tuple[list[str], list[str], int, int]:
    """Split ``lines`` into a head and a tail with the counts an earlier omission note carries.

    Detail bounded once and bounded again, as a Slack section does, keeps its one note and adds
    the second cut to its counts.
    """
    for index, line in enumerate(lines):
        if note := _OMISSION_NOTE.fullmatch(line.rstrip("\r\n")):
            return lines[:index], lines[index + 1 :], int(note[1]), int(note[2])
    head = min(line_limit // 4, len(lines) // 2)
    return lines[:head], lines[head:], 0, 0


def _longest_fit(text: str, budget: int, measure: Callable[[str], int], *, from_end: bool) -> int:
    """Return the most characters of ``text``, from its start or end, that measure within budget."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if measure(text[len(text) - mid :] if from_end else text[:mid]) <= budget:
            low = mid
        else:
            high = mid - 1
    return low


MASKED = "[masked]"

_CREDENTIALS = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
    ),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}|\bxapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
)
_LABELLED = (
    re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s\"']+"),
    re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+(?=@)"),
    # The keyword ends its label or a segment of it, and a colon separates a value only before
    # whitespace or a quote, so "Tokens: 1200", "secretsmanager:GetSecretValue", and an ARN's
    # ":secret:<name>" stay readable.
    re.compile(
        r"(?i)(\b[a-z0-9_-]*?(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)"
        r"(?:[_-][a-z0-9_-]*)?[\"']?\s*(?:=|:(?=[\s\"']))\s*[\"']?)[^\s\"',}]+"
    ),
    # An environment-style name masks its whole value after "=" or ":", as `NAME:value` and
    # `NAME=a,b` print it.
    re.compile(
        r"(\b[A-Z][A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY)[A-Z0-9_]*"
        r"\s*[=:]\s*)[^\s\"']+"
    ),
)


def mask_credentials(text: str) -> str:
    """Replace each credential-shaped value in alert text, keeping any label that precedes it.

    Alert detail carries tool output, plans, and diffs to Slack and the ticket, and none of those
    destinations may hold a secret that a command or a model happened to print.
    """
    for pattern in _CREDENTIALS:
        text = pattern.sub(MASKED, text)
    for pattern in _LABELLED:
        text = pattern.sub(lambda match: f"{match[1]}{MASKED}", text)
    return text


def bounded_detail(
    detail: str,
    *,
    line_limit: int = DETAIL_LINE_LIMIT,
    char_limit: int = DETAIL_CHAR_LIMIT,
    measure: Callable[[str], int] = len,
) -> str:
    """Keep the head and the tail of a long detail block, with one note counting what is left out.

    A check stage can carry a whole CI log here. Rendered in full it pushes the remedy hundreds
    of lines down a Jira comment, which defeats the point of attaching one. Both bounds are
    needed because a log can be long in lines and a single line can hold a whole minified payload.
    The head holds the cause a command such as ``npm ci`` prints first, and the tail holds the
    end of a test run. ``measure`` gives the rendered length the character limit applies to.
    Credentials are masked first, as `mask_credentials` describes.
    """
    detail = mask_credentials(detail)
    lines = detail.splitlines(keepends=True)
    head, tail, prior_lines, prior_chars = _split_at_note(lines, line_limit)
    tail_keep = min(len(tail), line_limit - min(len(head), line_limit // 4))
    head_keep = min(len(head), line_limit - tail_keep)
    dropped = head[head_keep:] + tail[: len(tail) - tail_keep]
    if not dropped and measure(detail) <= char_limit:
        return detail
    head, tail = head[:head_keep], tail[len(tail) - tail_keep :]
    head_text, tail_text = "".join(head), "".join(tail)

    note_bound = _omission_note(prior_lines + len(lines), prior_chars + len(detail))
    budget = char_limit - measure(note_bound) - 2
    head_budget = min(measure(head_text), max(budget // 4, budget - measure(tail_text)))
    head_size = _longest_fit(head_text, head_budget, measure, from_end=False)
    tail_cut = len(tail_text) - _longest_fit(
        tail_text, budget - head_budget, measure, from_end=True
    )

    head_starts = list(accumulate(map(len, head), initial=0))[:-1]
    cut_lines = sum(start >= head_size for start in head_starts)
    cut_lines += sum(end <= tail_cut for end in accumulate(map(len, tail)))
    note = _omission_note(
        prior_lines + len(dropped) + cut_lines,
        prior_chars + sum(map(len, dropped)) + len(head_text) - head_size + tail_cut,
    )
    kept = (head_text[:head_size].rstrip("\r\n"), note, tail_text[tail_cut:].rstrip("\r\n"))
    return "\n".join(part for part in kept if part)
