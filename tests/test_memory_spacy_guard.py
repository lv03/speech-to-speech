"""The memory read path must never download a spaCy model.

mem0's ``_search_vector_store`` lemmatizes the query on every search, and its
``get_nlp_lemma``/``get_nlp_full`` helpers download ``en_core_web_sm`` from GitHub
when the model is missing. That download happens *inside* ``Memory.search()`` and,
on a machine that cannot reach GitHub, it hangs on the socket instead of raising —
so mem0's own ``_load_failed_*`` flags are never set and **every** read pays it
again (measured: every read hit its 4s/30s deadline). The store therefore marks the
loaders as failed up front whenever the model is absent.
"""

from __future__ import annotations

import pytest

pytest.importorskip("mem0")

from speech_to_speech.memory.voicemem_vendor.leftbrain import mem0_backend_store  # noqa: E402

MODULE = "speech_to_speech.memory.voicemem_vendor.leftbrain.mem0_backend_store"


@pytest.fixture()
def spacy_models(monkeypatch: pytest.MonkeyPatch):
    """The real mem0 module with its two flags reset.

    不换成假模块：``from mem0.utils import spacy_models`` 走的是包属性，塞
    ``sys.modules`` 骗不过它；而且这里要验的正是"我们改的就是 mem0 那个模块"。
    """
    from mem0.utils import spacy_models as real

    monkeypatch.setattr(real, "_load_failed_lemma", False, raising=True)
    monkeypatch.setattr(real, "_load_failed_full", False, raising=True)
    return real


def _pretend_installed(monkeypatch: pytest.MonkeyPatch, *packages: str) -> None:
    import spacy.util

    monkeypatch.setattr(spacy.util, "is_package", lambda name: name in packages, raising=True)


def test_a_missing_model_never_reaches_the_downloader(monkeypatch: pytest.MonkeyPatch, spacy_models) -> None:
    _pretend_installed(monkeypatch)  # 什么都没装

    mem0_backend_store._never_download_spacy_models()

    assert spacy_models._load_failed_lemma is True
    assert spacy_models._load_failed_full is True


def test_an_installed_model_is_left_alone(monkeypatch: pytest.MonkeyPatch, spacy_models) -> None:
    _pretend_installed(monkeypatch, "en_core_web_sm")

    mem0_backend_store._never_download_spacy_models()

    assert spacy_models._load_failed_lemma is False
    assert spacy_models._load_failed_full is False


def test_the_warning_names_the_fix_and_the_chinese_model_trap(
    monkeypatch: pytest.MonkeyPatch, spacy_models, caplog: pytest.LogCaptureFixture
) -> None:
    _pretend_installed(monkeypatch, "zh_core_web_sm")

    with caplog.at_level("WARNING", logger=MODULE):
        mem0_backend_store._never_download_spacy_models()

    assert "en_core_web_sm" in caplog.text
    assert "已阻止" in caplog.text
    # "顺手装个中文模型"必须被明确劝退：mem0 写死了英文模型，中文模型顶不上去。
    assert "zh_core_web_sm" in caplog.text
    assert "noun_chunks" in caplog.text


def test_the_chinese_note_is_empty_without_that_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pretend_installed(monkeypatch)

    assert mem0_backend_store._chinese_model_note() == ""


def test_repeated_calls_stay_quiet(
    monkeypatch: pytest.MonkeyPatch, spacy_models, caplog: pytest.LogCaptureFixture
) -> None:
    """一次构建一次告警：每次新建 store 都刷一行会淹没日志。"""
    _pretend_installed(monkeypatch)
    mem0_backend_store._never_download_spacy_models()

    caplog.clear()  # 第一次那行是应该有的；这里只看第二次会不会再刷
    with caplog.at_level("WARNING", logger=MODULE):
        mem0_backend_store._never_download_spacy_models()

    assert caplog.text == ""
