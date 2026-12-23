import pytest
from services.integration.jira.markdown_adf import markdown_to_adf


def _adf_to_text():
    from rebar.reconciler.adapters.jira.adf import adf_to_text

    return adf_to_text


_CASES = [
    "single line",
    "Plain, **bold**, *italic*, and `inline code` on one line.",
    "# Heading one",
    "## Heading two",
    "- first item\n- second item\n- third item",
    "1. step one\n2. step two\n3. step three",
    "```\ndef smoke():\n    return True\n```",
    "> quoted line one\n> quoted line two",
    "before\n\nafter",
    "\n".join(
        [
            "# title",
            "",
            "Plain, **bold**, *italic*, and `inline code` on one line.",
            "",
            "## Bullet list",
            "",
            "- first item",
            "- second item",
            "",
            "## Ordered list",
            "",
            "1. step one",
            "2. step two",
            "",
            "## Code block",
            "",
            "```",
            "def smoke():",
            "    return True",
            "```",
            "",
            "## Blockquote",
            "",
            "> quoted line one",
            "> quoted line two",
            "",
            "---",
            "",
            "Trailing paragraph after the rule.",
        ]
    ),
]


@pytest.mark.parametrize("text", _CASES)
def test_markdown_to_adf_inverts_adf_to_text(text):
    adf_to_text = _adf_to_text()
    assert adf_to_text(markdown_to_adf(text)) == text


def test_bold_span_becomes_strong_mark():
    doc = markdown_to_adf("a **b** c")
    marks = doc["content"][0]["content"][1]["marks"]
    assert marks == [{"type": "strong"}]


def test_heading_level_is_captured():
    doc = markdown_to_adf("### deep")
    assert doc["content"][0] == {
        "type": "heading",
        "attrs": {"level": 3},
        "content": [{"type": "text", "text": "deep"}],
    }


def test_large_markdown_is_capped_to_adf_limit():
    import json

    from services.integration.jira.markdown_adf import (
        _ADF_DESCRIPTION_LIMIT,
        markdown_to_adf_json,
    )

    body = "paragraph one is long. " * 4000
    rendered = markdown_to_adf_json(body)
    assert len(rendered) <= _ADF_DESCRIPTION_LIMIT
    tail_text = json.loads(rendered)["content"][-1]["content"][0]["text"]
    assert "truncated to fit the Jira field" in tail_text


def test_small_markdown_is_unchanged_by_the_cap():
    from services.integration.jira.markdown_adf import _fit_markdown_to_adf_limit

    text = "# Title\n\nA short paragraph."
    assert _fit_markdown_to_adf_limit(text) == text


def test_a_description_keeps_a_markdown_link_as_text():
    [paragraph] = markdown_to_adf("[PR](https://gh/pr/3)")["content"]
    assert paragraph["content"] == [{"type": "text", "text": "[PR](https://gh/pr/3)"}]


def test_a_comment_link_keeps_bracketed_ticket_keys_in_its_text():
    from services.integration.jira.markdown_adf import comment_to_adf

    [paragraph] = comment_to_adf("[[ADSER-69] [check] Add it](https://gh/pr/48) on repo")["content"]
    link, rest = paragraph["content"]
    assert link["text"] == "[ADSER-69] [check] Add it"
    assert link["marks"] == [{"type": "link", "attrs": {"href": "https://gh/pr/48"}}]
    assert rest == {"type": "text", "text": " on repo"}
