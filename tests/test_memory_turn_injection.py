"""记忆注入发生在**发请求的那一方**（本地链路的 LLM handler）。

背景（2026-09-12 实测）：客户端是在收到服务端的最终转写事件后才知道这句话的，而服务端
同一时刻已经知道同一句话，并在 **3ms** 内把 LLM 请求发了出去；客户端 **117ms** 后才带着
记忆发 ``response.create``，只能撞 ``conversation_already_has_active_response``（一次会话
45 次），记忆永远进不了 prompt。所以读取改到 LLM handler：谁发请求谁取记忆，同一个线程里
先读记忆再发请求，没有竞态。

这些用例锁住注入的**位置与边界**：只注入用户轮的最后一个 input，工具回填轮、带外请求、
禁用的 provider、读失败，都原样放行（记忆是加分项，不是回答的前提）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from speech_to_speech.LLM.responses_api_language_model import ResponsesApiModelHandler
from speech_to_speech.memory.injection import HEADER_ZH, build_injection

TEXT = "factual memory CONTEXT you know about the user:\n- [2026-09-12] 用户对花生过敏"


class _Provider:
    """最小的 MemoryProvider 替身（只实现读路径）。"""

    enabled = True

    def __init__(self, *, context: str = TEXT, unlocked: bool = True, fails: bool = False) -> None:
        self.context = context
        self.unlocked = unlocked
        self.fails = fails
        self.calls: list[dict[str, Any]] = []

    def prefetch_final(
        self, *, session_id: str, turn_id: str, revision: int, text: str, budget_ms: int | None = None
    ) -> str:
        self.calls.append(
            {"session_id": session_id, "turn_id": turn_id, "revision": revision, "text": text, "budget_ms": budget_ms}
        )
        if self.fails:
            raise RuntimeError("backend exploded")
        return self.context

    def build_injection(self, context: str, *, is_user_turn: bool = True):
        return build_injection(context, enabled=self.enabled, unlocked=self.unlocked, is_user_turn=is_user_turn)


def _handler(provider: Any | None) -> ResponsesApiModelHandler:
    handler = object.__new__(ResponsesApiModelHandler)
    handler.memory_provider = provider
    return handler


def _turn(**overrides: Any) -> Any:
    values = {"turn_id": "turn_1", "turn_revision": 2, "response_key": "key_1", "response": None}
    values.update(overrides)
    return SimpleNamespace(**values)


def _user(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def _assistant(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _tool_output() -> dict[str, Any]:
    return {"type": "function_call_output", "call_id": "call_1", "output": "{}"}


def test_the_block_rides_immediately_before_the_latest_user_message() -> None:
    provider = _Provider()
    items = [_user("我最近怎么样"), _assistant("挺好的"), _user("我对什么过敏")]

    out = _handler(provider)._with_memory(items, _turn())

    assert [item["role"] for item in out] == ["user", "assistant", "system", "user"]
    assert out[2]["content"] == f"{HEADER_ZH}\n{TEXT}"
    assert out[3] is items[2]
    # 原列表不动（注入只影响这一次请求的载荷）。
    assert len(items) == 3


def test_the_lookup_uses_the_turn_identity_and_the_handler_budget() -> None:
    provider = _Provider()
    handler = _handler(provider)

    handler._with_memory([_user("我对什么过敏")], _turn())

    assert provider.calls == [
        {
            "session_id": handler.memory_session_id,
            "turn_id": "turn_1",
            "revision": 2,
            "text": "我对什么过敏",
            "budget_ms": handler.memory_budget_ms,
        }
    ]


def test_the_budget_is_bounded_and_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    from speech_to_speech.LLM.base_openai_compatible_language_model import (
        MEMORY_TURN_BUDGET_MS_DEFAULT,
        memory_turn_budget_ms,
    )

    # 这个预算直接加在用户听到回复之前的延迟上，必须是显式可调、且坏值不能生效的。
    monkeypatch.delenv("S2S_MEMORY_TURN_BUDGET_MS", raising=False)
    assert memory_turn_budget_ms() == MEMORY_TURN_BUDGET_MS_DEFAULT

    monkeypatch.setenv("S2S_MEMORY_TURN_BUDGET_MS", "120")
    assert memory_turn_budget_ms() == 120

    for bad in ("", "abc", "0", "-5"):
        monkeypatch.setenv("S2S_MEMORY_TURN_BUDGET_MS", bad)
        assert memory_turn_budget_ms() == MEMORY_TURN_BUDGET_MS_DEFAULT, bad


def test_a_tool_followup_turn_is_left_alone() -> None:
    """最后一项是 function_call_output 时不注入：插进去会落到上一轮的用户消息前。"""
    provider = _Provider()
    items = [_user("帮我查一下"), _tool_output()]

    out = _handler(provider)._with_memory(items, _turn())

    assert out == items
    assert provider.calls == []


def test_no_provider_and_disabled_provider_are_noops() -> None:
    items = [_user("我对什么过敏")]

    assert _handler(None)._with_memory(items, _turn()) == items

    provider = _Provider()
    provider.enabled = False
    assert _handler(provider)._with_memory(items, _turn()) == items
    assert provider.calls == []


def test_an_empty_or_locked_lookup_answers_without_memory() -> None:
    for provider in (_Provider(context=""), _Provider(unlocked=False)):
        items = [_user("我对什么过敏")]

        assert _handler(provider)._with_memory(items, _turn()) == items  # 调用过，但没注入
        assert provider.calls, "读取仍然应该发生（命中缓存/统计用量）"


def test_a_failing_lookup_never_breaks_the_request() -> None:
    items = [_user("我对什么过敏")]

    assert _handler(_Provider(fails=True))._with_memory(items, _turn()) == items


def test_out_of_band_requests_are_left_alone() -> None:
    """压缩历史那类带外请求自带提示词，不掺记忆。"""
    provider = _Provider()
    items = [_user("(compact)")]

    out = _handler(provider)._with_memory(items, _turn(response=SimpleNamespace(conversation="none")))

    assert out == items
    assert provider.calls == []


# ── 真正驱动一次生成：注入必须出现在发给 provider 的载荷里 ─────────────────────


def _drivable_handler(provider: Any) -> ResponsesApiModelHandler:
    """一个能跑 ``process()`` 的 handler（字段照 tests/test_responses_api_language_model 的工厂）。"""
    from threading import BoundedSemaphore, Lock

    from speech_to_speech.LLM import base_openai_compatible_language_model as mod
    from speech_to_speech.LLM.responses_api_language_model import ResponsesApiModelHandler as H

    handler = object.__new__(H)
    handler.model_name = "test-model"
    handler.stream = True
    handler.stream_batch_sentences = 1
    handler.gen_kwargs = {}
    handler.request_timeout_s = 20.0
    handler.request_timeout = 20.0
    handler.disable_thinking = False
    handler.reasoning_effort = "none"
    handler._extra_body = H._build_extra_body("http://fake/v1", False, "none")
    handler.user_role = "user"
    handler.cancel_scope = None
    handler.speculative_turns = None
    handler.tools = None
    handler.tools_choice = None
    handler.enable_lang_prompt = False
    handler.compactor = None
    handler.audio_max_tokens = 80
    handler.audio_temperature = 0.0
    handler.audio_content_type = "input_audio"
    handler.audio_history_turns = 1
    handler._prefetch_worker_slots = BoundedSemaphore(mod.PREFETCH_PROVIDER_WORKER_LIMIT)
    handler._prefetch_workers_lock = Lock()
    handler._prefetch_workers = set()
    handler.memory_provider = provider
    return handler


def test_only_the_request_sending_handler_gets_the_provider() -> None:
    """接线只在"有 memory_provider 属性"的 handler 上生效（即 LLM handler）。"""
    from speech_to_speech.s2s_pipeline import _attach_memory_to_pipeline

    llm_handler = object.__new__(ResponsesApiModelHandler)
    non_llm = SimpleNamespace(name="vad")  # 没有 memory_provider 属性
    provider = _Provider()

    assert _attach_memory_to_pipeline([non_llm, llm_handler], provider) is True
    assert llm_handler.memory_provider is provider
    assert not hasattr(non_llm, "memory_provider")

    # 没有 provider（记忆关闭）时什么都不做，客户端仍然自己读。
    assert _attach_memory_to_pipeline([object.__new__(ResponsesApiModelHandler)], None) is False


def test_the_block_reaches_the_serialized_provider_payload() -> None:
    from speech_to_speech.api.openai_realtime.runtime_config import RuntimeConfig
    from speech_to_speech.LLM.chat import make_user_message
    from speech_to_speech.pipeline.cancel_scope import CancelScope
    from speech_to_speech.pipeline.messages import GenerateResponseRequest

    provider = _Provider()
    handler = _drivable_handler(provider)
    handler.cancel_scope = CancelScope()
    captured: dict[str, Any] = {}

    def fake_request(api_input: Any, optional_kwargs: Any) -> Any:
        captured["input"] = api_input
        raise RuntimeError("stop before the network")

    handler._request = fake_request

    config = RuntimeConfig()
    config.chat.init_chat(make_user_message("（系统提示）"))
    config.chat.add_item(make_user_message("我对什么过敏"))
    request = GenerateResponseRequest(runtime_config=config, turn_id="turn_9", turn_revision=1)

    list(handler.process(request))

    roles = [item.get("role") for item in captured["input"]]
    assert roles[-2:] == ["system", "user"], roles
    assert captured["input"][-1]["content"][0]["text"] == "我对什么过敏"
    assert HEADER_ZH in captured["input"][-2]["content"]
    assert "用户对花生过敏" in captured["input"][-2]["content"]
    assert provider.calls[0]["turn_id"] == "turn_9"
