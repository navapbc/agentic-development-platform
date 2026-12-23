"""A tenant process loads the release bundle's static prompts and never reads Langfuse."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from services.prompts import load_prompt, set_store
from services.prompts.library import PROMPTS

import langfuse


@pytest.fixture(autouse=True)
def _reset_store():
    set_store(None)
    yield
    set_store(None)


class _RecordingLangfuse:
    constructed = 0

    def __init__(self, *args: object, **kwargs: object) -> None:
        type(self).constructed += 1

    def get_prompt(self, name: str, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(prompt="text published to Langfuse", is_fallback=False)


def test_a_tenant_process_with_langfuse_keys_loads_the_static_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TENANT", "beta")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-platform")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-platform")
    _RecordingLangfuse.constructed = 0
    monkeypatch.setattr(langfuse, "Langfuse", _RecordingLangfuse)
    name = next(iter(PROMPTS))

    loaded = load_prompt(name)

    assert (loaded.source, loaded.text) == ("static", PROMPTS[name].text)
    assert _RecordingLangfuse.constructed == 0
