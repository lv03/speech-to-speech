"""Background memory LLM calls must not think.

Extraction, annotation, slot classification, summaries and inner-OS all need JSON
or a short string; letting them reason made them slower and more expensive for no
benefit. The voice path already disabled thinking for the same endpoint, the
memory path never did.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from speech_to_speech.memory.voicemem_vendor import llm_config

DEEPSEEK = "https://api.deepseek.com"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (llm_config.DISABLE_THINKING_ENV, llm_config.MEMORY_BASE_URL_ENV, "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)


def test_thinking_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)

    assert llm_config.thinking_disabled() is True
    assert llm_config.thinking_kwargs() == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
    }


def test_the_switch_can_turn_thinking_back_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    monkeypatch.setenv(llm_config.DISABLE_THINKING_ENV, "0")

    assert llm_config.thinking_disabled() is False
    assert llm_config.thinking_kwargs() == {}


def test_official_openai_and_unknown_endpoints_get_no_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing is sent when the endpoint is unknown or is the official server,
    # which rejects the provider-specific field.
    assert llm_config.thinking_kwargs() == {}

    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, "https://api.openai.com/v1/")
    assert llm_config.thinking_kwargs() == {}


def test_explicit_base_url_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, "https://api.openai.com/v1")

    assert llm_config.thinking_kwargs(DEEPSEEK) != {}


class _RecordingCompletions:
    def __init__(self, *, fail_with: Exception | None = None, content: str = "{}") -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_with = fail_with
        self.content = content

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.fail_with is not None and len(self.calls) == 1:
            raise self.fail_with
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=None,
            model="stub",
        )


def _client(completions: _RecordingCompletions) -> Any:
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


def test_create_chat_completion_sends_the_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions()

    llm_config.create_chat_completion(
        _client(completions), base_url=DEEPSEEK, model="m", messages=[], temperature=0
    )

    assert completions.calls[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert completions.calls[0]["temperature"] == 0


def test_create_chat_completion_merges_an_existing_extra_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions()

    llm_config.create_chat_completion(
        _client(completions), base_url=DEEPSEEK, model="m", extra_body={"provider": {"order": ["OpenAI"]}}
    )

    assert completions.calls[0]["extra_body"] == {
        "provider": {"order": ["OpenAI"]},
        "chat_template_kwargs": {"enable_thinking": False},
    }


def test_endpoint_that_rejects_the_field_is_retried_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions(fail_with=RuntimeError("400 unknown field chat_template_kwargs"))

    result = llm_config.create_chat_completion(_client(completions), base_url=DEEPSEEK, model="m")

    assert result.choices[0].message.content == "{}"
    assert len(completions.calls) == 2
    assert "extra_body" in completions.calls[0]
    assert "extra_body" not in completions.calls[1]


def test_unrelated_failures_are_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions(fail_with=RuntimeError("500 upstream exploded"))

    with pytest.raises(RuntimeError, match="upstream exploded"):
        llm_config.create_chat_completion(_client(completions), base_url=DEEPSEEK, model="m")

    assert len(completions.calls) == 1


def test_extractor_asks_for_json_with_thinking_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-turn extraction call is the one that matters most."""
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    # A well-formed (empty) additive response: the parser requires the key.
    completions = _RecordingCompletions(content='{"memory": []}')
    monkeypatch.setitem(
        sys.modules,
        "openai",
        SimpleNamespace(OpenAI=lambda **kwargs: _client(completions)),
    )
    from speech_to_speech.memory.voicemem_vendor.leftbrain.extract_facts_openai import (
        OpenAIAdditiveExtractorConfig,
        OpenAIMem0V3AdditiveExtractor,
    )

    extractor = OpenAIMem0V3AdditiveExtractor(OpenAIAdditiveExtractorConfig(base_url=DEEPSEEK))
    extractor.extract(new_messages=[{"role": "user", "content": "我对花生过敏"}])

    assert completions.calls, "the extractor did not call the model"
    assert completions.calls[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert completions.calls[0]["response_format"] == {"type": "json_object"}
