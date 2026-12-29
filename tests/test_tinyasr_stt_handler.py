from __future__ import annotations

import gzip
import json
import os
from unittest.mock import MagicMock

import numpy as np
import pytest

from speech_to_speech.backend_registry import STT_BACKENDS
from speech_to_speech.pipeline.messages import PartialTranscription, Transcription, VADAudio
from speech_to_speech.s2s_pipeline import parse_arguments
from speech_to_speech.STT import tinyasr_runtime
from speech_to_speech.STT.tinyasr_handler import TinyASRSTTHandler
from speech_to_speech.STT.tinyasr_runtime import (
    TinyASRRuntime,
    _join_pieces,
    _join_words,
    normalize_tinyasr_audio,
)


def _fake_native_library(*, languages=("zh",), pieces=()) -> MagicMock:
    library = MagicMock()
    library.tinyasr_version.return_value = tinyasr_runtime.TINYASR_API_VERSION
    library.tinyasr_load_file.return_value = 1234
    library.tinyasr_lang_count.return_value = len(languages)
    library.tinyasr_lang.side_effect = [code.encode() for code in languages]
    library.tinyasr_chunk_ms.return_value = 320
    library.tinyasr_file_new.return_value = 5678
    responses: list[bytes | None] = []
    for piece in pieces:
        responses.append((json.dumps(piece, ensure_ascii=False) + "\n").encode())
        responses.append(None)
    if not responses:
        responses = [None]
    library.tinyasr_file_next.side_effect = responses
    return library


def _touch_models(tmp_path):
    asr = tmp_path / "zh.tzf"
    vad = tmp_path / "silero_vad.onnx"
    library = tmp_path / "libtinyasr.dylib"
    for path in (asr, vad, library):
        path.write_bytes(b"x")
    return asr, vad, library


def test_tinyasr_runtime_uses_file_api_and_joins_words(monkeypatch, tmp_path):
    asr, vad, library_path = _touch_models(tmp_path)
    library = _fake_native_library(
        pieces=[
            [{"text": "你", "start": 0.0, "end": 0.04}, {"text": "好，", "join": True}],
            [{"text": "今天", "join": False}, {"text": "天气", "join": True}, {"text": "怎么样？", "join": True}],
        ]
    )
    monkeypatch.setattr(tinyasr_runtime.ctypes, "CDLL", MagicMock(return_value=library))

    runtime = TinyASRRuntime(
        asr_model=asr,
        vad_model=vad,
        library_path=library_path,
        language="zh",
        beam=3,
        threads=2,
    )
    try:
        text = runtime.transcribe(np.array([0, 16384, -16384, 0], dtype=np.int16))
    finally:
        runtime.close()

    assert text == "你好，今天天气怎么样？"
    library.tinyasr_version.assert_called_once_with()
    library.tinyasr_load_file.assert_called_once()
    assert library.tinyasr_load_file.call_args.args[0] == os.fsencode(asr.resolve())
    assert library.tinyasr_load_file.call_args.args[1] == os.fsencode(vad.resolve())
    library.tinyasr_set_threads.assert_called_once_with(1234, 2)
    assert library.tinyasr_file_new.call_args.args[:3] == (1234, b"zh", 3)
    library.tinyasr_file_push.assert_called_once()
    assert library.tinyasr_file_push.call_args.args[0] == 5678
    assert library.tinyasr_file_push.call_args.args[2] == 4
    library.tinyasr_file_finish.assert_called_once_with(5678)
    library.tinyasr_file_free.assert_called_once_with(5678)
    library.tinyasr_free.assert_called_once_with(1234)


def test_tinyasr_runtime_expands_gzip_models_and_validates_language(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    asr_gz = tmp_path / "zh.tzf.gz"
    vad_gz = tmp_path / "silero_vad.onnx.gz"
    library_path = tmp_path / "libtinyasr.so"
    with gzip.open(asr_gz, "wb") as stream:
        stream.write(b"recognizer")
    with gzip.open(vad_gz, "wb") as stream:
        stream.write(b"vad")
    library_path.write_bytes(b"x")
    library = _fake_native_library(languages=("en",))
    monkeypatch.setattr(tinyasr_runtime.ctypes, "CDLL", MagicMock(return_value=library))

    with pytest.raises(ValueError, match="Available languages: en"):
        TinyASRRuntime(
            asr_model=asr_gz,
            vad_model=vad_gz,
            library_path=library_path,
            language="zh",
        )

    loaded_asr = os.fsdecode(library.tinyasr_load_file.call_args.args[0])
    loaded_vad = os.fsdecode(library.tinyasr_load_file.call_args.args[1])
    assert loaded_asr.endswith("-zh.tzf")
    assert loaded_vad.endswith("-silero_vad.onnx")
    assert loaded_asr.startswith(str(cache / "speech-to-speech" / "tinyasr" / "uncompressed"))
    assert library.tinyasr_free.call_count == 1


def test_tinyasr_word_and_piece_joining():
    assert _join_words([{"text": "Hello"}, {"text": ",", "join": True}, {"text": "world"}]) == "Hello, world"
    assert _join_pieces(["第一句。", "第二句。"], "zh-CN") == "第一句。第二句。"
    assert _join_pieces(["First.", "Second."], "en") == "First. Second."


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (np.array([-32768, 0, 16384, 32767], dtype=np.int16), [-1.0, 0.0, 0.5, 32767 / 32768]),
        (np.array([0.0, 0.5, -0.5, 2.0], dtype=np.float32), [0.0, 0.5, -0.5, 1.0]),
    ],
)
def test_normalize_tinyasr_audio(source, expected):
    normalized = normalize_tinyasr_audio(source)
    assert normalized.dtype == np.float32
    assert normalized.flags.c_contiguous
    np.testing.assert_allclose(normalized, expected, rtol=0, atol=1e-6)


class _FakeRuntime:
    def __init__(self, text: str):
        self.text = text
        self.calls = []

    def transcribe(self, audio):
        self.calls.append(audio)
        return self.text


def test_tinyasr_handler_emits_final_and_progressive_transcriptions():
    handler = TinyASRSTTHandler.__new__(TinyASRSTTHandler)
    handler._runtime = _FakeRuntime("你好世界")
    handler.language = "zh"
    audio = np.zeros(160, dtype=np.float32)

    final = list(handler.process(VADAudio(audio=audio, mode="final", speech_end_at_s=1.25)))
    assert len(final) == 1
    assert isinstance(final[0], Transcription)
    assert final[0].text == "你好世界"
    assert final[0].language_code == "zh"
    assert final[0].speech_stopped_at_s == 1.25

    progressive = list(handler.process(VADAudio(audio=audio, mode="progressive")))
    assert len(progressive) == 1
    assert isinstance(progressive[0], PartialTranscription)
    assert progressive[0].text == "你好世界"


def test_tinyasr_cli_config_is_normalized():
    args = parse_arguments(
        [
            "--stt",
            "tinyasr",
            "--tinyasr_model_dir",
            "/models/tinyasr",
            "--tinyasr_language",
            "en",
            "--tinyasr_beam",
            "2",
            "--tinyasr_threads",
            "6",
        ]
    )
    assert args.stt_backend.spec is STT_BACKENDS["tinyasr"]
    assert args.stt_backend.config == {
        "model_dir": "/models/tinyasr",
        "asr_model": None,
        "vad_model": None,
        "para_model": None,
        "language": "en",
        "beam": 2,
        "threads": 6,
        "library_path": None,
        "gen_kwargs": {},
    }
