"""Background memory LLM calls must not think.

Extraction, annotation, slot classification, summaries and inner-OS all need JSON
or a short string; letting them reason made them slower and more expensive for no
benefit. The voice path already disabled thinking for the same endpoint, the
memory path never did.

Sending a payload is not the same as disabling thinking, though. Measured against
``api.deepseek.com`` with one classification request at ``max_tokens=512``:

    thinking={"type": "disabled"}                  0.5-1.2s, no reasoning tokens
    reasoning_effort="none"                        0.7s,    no reasoning tokens
    chat_template_kwargs={"enable_thinking": False} 4.0s, 512/512 tokens spent thinking,
                                                    finish_reason=length, empty content

The last one (the local vLLM/Qwen spelling) is accepted and *silently ignored* by
DeepSeek, so the caller only sees "slow and empty". These tests pin the ladder that
finds a mechanism the endpoint actually honours, verifies it against the response,
and remembers the winner per endpoint.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from speech_to_speech.memory.voicemem_vendor import llm_config

DEEPSEEK = "https://api.deepseek.com"
LOCAL_VLLM = "http://127.0.0.1:8000/v1"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (llm_config.DISABLE_THINKING_ENV, llm_config.MEMORY_BASE_URL_ENV,
                llm_config.THINKING_MECHANISM_ENV, "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    # 学到的手法/报过的警都是进程级的，测试之间必须清掉。
    llm_config._MECHANISM_CACHE.clear()
    llm_config._WARNED_ENDPOINTS.clear()


def test_thinking_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)

    assert llm_config.thinking_disabled() is True
    # DeepSeek 认的是 thinking.type=disabled，不是 chat_template_kwargs。
    assert llm_config.thinking_kwargs() == {"extra_body": {"thinking": {"type": "disabled"}}}


def test_a_local_endpoint_still_gets_the_vllm_spelling() -> None:
    assert llm_config.thinking_kwargs(LOCAL_VLLM) == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
    }


def test_the_switch_can_turn_thinking_back_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    monkeypatch.setenv(llm_config.DISABLE_THINKING_ENV, "0")

    assert llm_config.thinking_disabled() is False
    assert llm_config.thinking_kwargs() == {}


def test_the_mechanism_can_be_pinned_by_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)

    monkeypatch.setenv(llm_config.THINKING_MECHANISM_ENV, "reasoning_effort")
    assert llm_config.thinking_kwargs() == {"extra_body": {"reasoning_effort": "none"}}

    monkeypatch.setenv(llm_config.THINKING_MECHANISM_ENV, "off")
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
    """端点桩：可以指定前几次调用是否"偷偷思考"。"""

    def __init__(self, *, fail_with: Exception | None = None, content: str = "{}",
                 fail_times: int = 1, reasoning_for: int = 0) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_with = fail_with
        self.fail_times = fail_times
        self.content = content
        #: 前 N 次调用返回"还在思考"的响应——模拟静默忽略关思考载荷的端点。
        self.reasoning_for = reasoning_for

    def create(self, **kwargs: Any) -> Any:
        index = len(self.calls)
        self.calls.append(kwargs)
        if self.fail_with is not None and index < self.fail_times:
            raise self.fail_with
        thinking = index < self.reasoning_for
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content),
                                     finish_reason="length" if thinking else "stop")],
            usage=SimpleNamespace(completion_tokens_details=SimpleNamespace(
                reasoning_tokens=512 if thinking else 0)),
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

    assert completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert completions.calls[0]["temperature"] == 0
    assert len(completions.calls) == 1, "a payload that worked must not be retried"


def test_create_chat_completion_merges_an_existing_extra_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions()

    llm_config.create_chat_completion(
        _client(completions), base_url=DEEPSEEK, model="m", extra_body={"provider": {"order": ["OpenAI"]}}
    )

    assert completions.calls[0]["extra_body"] == {
        "provider": {"order": ["OpenAI"]},
        "thinking": {"type": "disabled"},
    }


def test_a_silently_ignored_mechanism_is_replaced_by_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bug this ladder exists for: the endpoint takes the field and ignores it."""
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions(reasoning_for=1)  # 第一次只思考，不给内容

    result = llm_config.create_chat_completion(_client(completions), base_url=DEEPSEEK, model="m")

    assert result.choices[0].message.content == "{}"
    assert [call["extra_body"] for call in completions.calls] == [
        {"thinking": {"type": "disabled"}},
        {"reasoning_effort": "none"},
    ]


def test_the_mechanism_that_worked_is_reused_for_the_same_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    first = _RecordingCompletions(reasoning_for=1)
    llm_config.create_chat_completion(_client(first), base_url=DEEPSEEK, model="m")

    second = _RecordingCompletions()
    llm_config.create_chat_completion(_client(second), base_url=DEEPSEEK, model="m")

    assert len(second.calls) == 1
    assert second.calls[0]["extra_body"] == {"reasoning_effort": "none"}


def test_a_model_that_cannot_stop_thinking_still_returns_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All mechanisms ignored: degrade loudly, do not fail the extraction."""
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions(reasoning_for=99, content='{"memory": []}')

    result = llm_config.create_chat_completion(_client(completions), base_url=DEEPSEEK, model="m")

    assert result.choices[0].message.content == '{"memory": []}'
    assert [call["extra_body"] for call in completions.calls] == [
        {"thinking": {"type": "disabled"}},
        {"reasoning_effort": "none"},
        {"chat_template_kwargs": {"enable_thinking": False}},
    ]


def test_endpoint_that_rejects_the_field_is_retried_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(llm_config.MEMORY_BASE_URL_ENV, DEEPSEEK)
    completions = _RecordingCompletions(
        fail_with=RuntimeError("400 unknown field thinking"), fail_times=3)

    result = llm_config.create_chat_completion(_client(completions), base_url=DEEPSEEK, model="m")

    assert result.choices[0].message.content == "{}"
    # 三种手法都被点名拒绝之后，退回不带任何 provider 私有字段地调用一次。
    assert [("extra_body" in call) for call in completions.calls] == [True, True, True, False]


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
    assert completions.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert completions.calls[0]["response_format"] == {"type": "json_object"}
