"""Convert markdown to Atlassian Document Format, the inverse of rebar's adf_to_text."""

from __future__ import annotations

import json
import re
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6}) (.*)$")
_BULLET_RE = re.compile(r"^- (.*)$")
_ORDERED_RE = re.compile(r"^(\d+)\. (.*)$")
_QUOTE_RE = re.compile(r"^> (.*)$")
_INLINE_RE = re.compile(r"\*\*(?P<strong>.+?)\*\*|\*(?P<em>.+?)\*|`(?P<code>[^`]+)`")
_LINKED_INLINE_RE = re.compile(
    r"\[(?P<anchor>(?:[^\[\]]|\[[^\[\]]*\])+)\]\((?P<href>https?://[^)\s]+)\)|" + _INLINE_RE.pattern
)
_FENCE = "```"

_ADF_DESCRIPTION_LIMIT = 32000
_TRUNCATION_SUFFIX = "\n\n… [truncated to fit the Jira field]"


def _marked(text: str, mark: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "marks": [{"type": mark}]}


def _inline(text: str, links: bool = False) -> list[dict[str, Any]]:
    if not text:
        return []
    nodes: list[dict[str, Any]] = []
    pos = 0
    for match in (_LINKED_INLINE_RE if links else _INLINE_RE).finditer(text):
        if match.start() > pos:
            nodes.append({"type": "text", "text": text[pos : match.start()]})
        if links and match.group("anchor") is not None:
            nodes.append(
                {
                    "type": "text",
                    "text": match.group("anchor"),
                    "marks": [{"type": "link", "attrs": {"href": match.group("href")}}],
                }
            )
        elif match.group("strong") is not None:
            nodes.append(_marked(match.group("strong"), "strong"))
        elif match.group("em") is not None:
            nodes.append(_marked(match.group("em"), "em"))
        else:
            nodes.append(_marked(match.group("code"), "code"))
        pos = match.end()
    if pos < len(text):
        nodes.append({"type": "text", "text": text[pos:]})
    return nodes


def _paragraph(text: str, links: bool = False) -> dict[str, Any]:
    return {"type": "paragraph", "content": _inline(text, links)}


def _list_item(text: str, links: bool = False) -> dict[str, Any]:
    return {"type": "listItem", "content": [_paragraph(text, links)]}


def markdown_to_adf(text: str, *, links: bool = False) -> dict[str, Any]:
    """Convert markdown to ADF. ``links`` renders ``[text](url)`` as a link, which a comment wants.

    A description leaves links as text, because the recheck compares the description rebar reads
    back as text against the stored one.
    """
    lines = text.split("\n")
    content: list[dict[str, Any]] = []
    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        if line == _FENCE:
            code_lines: list[str] = []
            i += 1
            while i < total and lines[i] != _FENCE:
                code_lines.append(lines[i])
                i += 1
            i += 1
            node: dict[str, Any] = {"type": "codeBlock", "content": []}
            if code_lines:
                node["content"] = [{"type": "text", "text": "\n".join(code_lines)}]
            content.append(node)
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            content.append(
                {
                    "type": "heading",
                    "attrs": {"level": len(heading.group(1))},
                    "content": _inline(heading.group(2), links),
                }
            )
            i += 1
            continue
        if line == "---":
            content.append({"type": "rule"})
            i += 1
            continue
        if _BULLET_RE.match(line):
            items: list[dict[str, Any]] = []
            while i < total and (bullet := _BULLET_RE.match(lines[i])):
                items.append(_list_item(bullet.group(1), links))
                i += 1
            content.append({"type": "bulletList", "content": items})
            continue
        if _ORDERED_RE.match(line):
            ordered_items: list[dict[str, Any]] = []
            while i < total and (ordered := _ORDERED_RE.match(lines[i])):
                ordered_items.append(_list_item(ordered.group(2), links))
                i += 1
            content.append({"type": "orderedList", "content": ordered_items})
            continue
        if _QUOTE_RE.match(line):
            quote_paragraphs: list[dict[str, Any]] = []
            while i < total and (quote := _QUOTE_RE.match(lines[i])):
                quote_paragraphs.append(_paragraph(quote.group(1), links))
                i += 1
            content.append({"type": "blockquote", "content": quote_paragraphs})
            continue
        content.append(_paragraph(line, links))
        i += 1
    return {"type": "doc", "version": 1, "content": content}


def _fit_markdown_to_adf_limit(text: str, *, limit: int = _ADF_DESCRIPTION_LIMIT) -> str:
    """Truncate markdown so its ADF serialization fits ``limit``, the size Jira enforces.

    Measures this module's own ADF output, so the cap is exact for the document Jira
    receives. Binary search on the markdown length, idempotent for text already within
    the limit.
    """
    if len(json.dumps(markdown_to_adf(text))) <= limit:
        return text
    lo, hi, best = 0, len(text), _TRUNCATION_SUFFIX
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid] + _TRUNCATION_SUFFIX
        if len(json.dumps(markdown_to_adf(candidate))) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def comment_to_adf(text: str) -> dict[str, Any]:
    return markdown_to_adf(_fit_markdown_to_adf_limit(text), links=True)


def markdown_to_adf_json(text: str) -> str:
    return json.dumps(markdown_to_adf(_fit_markdown_to_adf_limit(text)))
