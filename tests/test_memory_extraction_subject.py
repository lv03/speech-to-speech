"""「对助手说的话」不许被记成用户的事实。

真实事故（2026-09-12，桌面语音）：用户说「你叫噜噜你记住了行不」（在给助手起名），
抽取写进库的是 **「用户的名字是噜噜」**——主语被翻到用户头上。这条错误记忆还排在
检索第一，于是之后每次问「你叫什么呀」，助手拿到的都是"用户的名字是噜噜"，只能答
"我是你的语音助手，没有固定名字"。

修法两层：提示词里写清楚"第二人称 = 助手"（`_SUBJECT_ADDENDUM`），再按词面兜一层
（`_fix_flipped_name_subject`）——和 `_JUNK_PATTERNS` 同样的理由：上游提示词开篇是
"漏抽就是丢上下文"，addendum 里的规则压不过它。

守卫是"改主语"而不是"丢掉"：用户明确说了"你记住了行不"，丢掉等于名字永远记不住。
但 `attributed_to` 保持 "user"——`role=assistant` 的记忆默认不召回
（`mem0_backend_store` 里 `flt["role"] = {"ne": "assistant"}`），而
`asks_about_assistant("你叫什么呀")` 实测为 False，标成"助手说过的"反而查不到。
"""

from __future__ import annotations

import json

import pytest

from speech_to_speech.memory.voicemem_vendor.leftbrain import extract_facts_openai as mod

CHINESE_NAMING = "你叫噜噜你记住了行不"


@pytest.fixture(autouse=True)
def _clear_utterance() -> None:
    mod._MERGED_UTTERANCE.pop("text", None)
    yield
    mod._MERGED_UTTERANCE.pop("text", None)


def parse(memory_text: str, *, utterance: str, **extra: object) -> list:
    mod._MERGED_UTTERANCE["text"] = utterance
    item = {"id": "0", "text": memory_text, **extra}
    return mod.parse_additive_memory_response(json.dumps({"memory": [item]}))


# ── 提示词层 ────────────────────────────────────────────────────────────────


def test_the_system_prompt_teaches_the_second_person_rule() -> None:
    system = mod.OpenAIMem0V3AdditiveExtractor()._system

    assert "# WHOSE FACT IS THIS" in system
    assert "助手叫噜噜" in system  # 正例
    assert "用户的名字是噜噜" in system and "NEVER" in system  # 反例必须点名
    # 反例之外还要有"别过度纠正"的例子，否则模型会把"你上次推荐的那家店我去吃了"也
    # 记成助手的。
    assert "用户希望被称呼为老板" in system
    assert "用户去吃了助手推荐的那家店" in system


# ── 词面守卫 ────────────────────────────────────────────────────────────────


def test_a_flipped_name_is_given_back_to_the_assistant() -> None:
    result = parse("用户的名字是噜噜", utterance=CHINESE_NAMING)

    assert [m.text for m in result] == ["助手叫噜噜"]
    assert result[0].attributed_to == "user", "标成 assistant 会被召回过滤掉"


def test_the_attribute字段也一起改() -> None:
    result = parse("用户的名字是噜噜", utterance=CHINESE_NAMING, attribute="User's name")

    assert result[0].attribute == "助手的名字"


def test_english_keeps_english() -> None:
    result = parse("User's name is Lulu", utterance="your name is Lulu, remember that", attribute="User's name")

    assert [m.text for m in result] == ["The assistant is called Lulu"]
    assert result[0].attribute == "Assistant's name"


def test_a_user_stating_their_own_name_is_untouched() -> None:
    """用户自报名字是真事实，守卫必须完全不插手。"""
    result = parse("用户的名字是噜噜", utterance="我叫噜噜，你叫小美")

    assert [m.text for m in result] == ["用户的名字是噜噜"]


def test_a_memory_about_the_user_is_untouched_even_with_second_person() -> None:
    """「你上次推荐的那家店我去吃了」——句子在问助手，事实是用户的经历。"""
    result = parse("用户去吃了那家餐厅并觉得很好吃", utterance="你上次推荐的那家店我去吃了，很好吃")

    assert [m.text for m in result] == ["用户去吃了那家餐厅并觉得很好吃"]


def test_other_memories_are_untouched() -> None:
    result = parse("用户对花生过敏", utterance=CHINESE_NAMING)

    assert [m.text for m in result] == ["用户对花生过敏"]


def test_without_the_utterance_the_guard_stays_inert() -> None:
    """拿不到原话时不做任何猜测（守卫宁可不动，也不要凭空改主语）。"""
    result = mod.parse_additive_memory_response(json.dumps({"memory": [{"id": "0", "text": "用户的名字是噜噜"}]}))

    assert [m.text for m in result] == ["用户的名字是噜噜"]


def test_a_question_about_the_assistant_name_is_not_a_renaming() -> None:
    """用户在**问**名字（"你叫啥"）时，原话里没有可用的名字，守卫不动。"""
    result = parse("用户的名字是噜噜", utterance="你叫啥来着")

    assert [m.text for m in result] == ["用户的名字是噜噜"]


@pytest.mark.parametrize("flipped", ["用户的名字是噜噜", "用户叫噜噜", "用户名为噜噜", "用户的姓名是噜噜"])
def test_the_shapes_the_model_actually_writes_are_all_caught(flipped: str) -> None:
    result = parse(flipped, utterance=CHINESE_NAMING)

    assert [m.text for m in result] == ["助手叫噜噜"]


@pytest.mark.parametrize("flipped", ["User's name is Lulu", "The user is called Lulu", "User goes by Lulu"])
def test_english_shapes(flipped: str) -> None:
    result = parse(flipped, utterance="以后你就叫 Lulu 吧")

    assert [m.text for m in result] == ["The assistant is called Lulu"]


def test_the_name_stops_at_the_next_word() -> None:
    """「你叫噜噜你记住了行不」里，名字只到"噜噜"为止。"""
    assert mod._assistant_name_in(CHINESE_NAMING) == "噜噜"
    assert mod._assistant_name_in("你的名字是噜噜。") == "噜噜"
    assert mod._assistant_name_in("以后你就叫小美吧") == "小美"
    assert mod._assistant_name_in("我对什么过敏") == ""


def test_extract_keeps_the_utterance_even_with_merged_extraction_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合并模式关掉时也要能拿到原话——守卫全靠它判断主语。"""
    import sys
    from types import SimpleNamespace

    monkeypatch.setenv("VOICEMEM_MERGED_EXTRACTION", "0")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    raw = json.dumps({"memory": [{"id": "0", "text": "用户的名字是噜噜", "attribute": "User's name"}]})

    def _client(**kwargs: object) -> object:
        def create(**call: object) -> object:
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=raw))],
                usage=None,
                model="stub",
            )

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=_client))
    extractor = mod.OpenAIMem0V3AdditiveExtractor(mod.OpenAIAdditiveExtractorConfig())

    result = extractor.extract(new_messages=[{"role": "user", "content": CHINESE_NAMING}])

    assert [m.text for m in result] == ["助手叫噜噜"]
    assert result[0].attribute == "助手的名字"
