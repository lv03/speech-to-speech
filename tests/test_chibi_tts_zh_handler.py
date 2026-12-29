from __future__ import annotations

import sys
from queue import Queue
from threading import Event
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from speech_to_speech.backend_registry import TTS_BACKENDS
from speech_to_speech.pipeline.messages import TTSInput
from speech_to_speech.s2s_pipeline import parse_arguments
from speech_to_speech.speech_languages import SpeechLanguageCapabilities, backend_language_capabilities
from speech_to_speech.TTS import chibi_tts_zh_handler as handler_module
from speech_to_speech.TTS import chibi_tts_zh_runtime as runtime_module
from speech_to_speech.TTS.chibi_tts_zh_handler import ChibiTTSZhHandler
from speech_to_speech.TTS.chibi_tts_zh_runtime import ChibiAudio, ChibiTTSZhRuntime
from speech_to_speech.TTS.pypinyin_tone_convert import to_finals, to_initials
from speech_to_speech.utils.model_registry import reset_shared_models


@pytest.fixture(autouse=True)
def _isolate_shared_models():
    reset_shared_models()
    try:
        yield
    finally:
        reset_shared_models()


class _FakeRuntime:
    def __init__(self, audio: np.ndarray, sample_rate: int = 24_000):
        self.audio = audio
        self.sample_rate = sample_rate
        self.voice = "GGG"
        self.calls: list[tuple[str, dict]] = []

    def speak(self, text: str, **kwargs):
        self.calls.append((text, kwargs))
        return ChibiAudio(audio=self.audio.copy(), sample_rate=self.sample_rate)


def _make_handler(monkeypatch, tmp_path, runtime: _FakeRuntime, **overrides):
    (tmp_path / "checkpoints" / "ggg-v9" / "model").mkdir(parents=True)
    (tmp_path / "datasets" / "ggg-v9" / "yomi").mkdir(parents=True)
    monkeypatch.setattr(handler_module, "ChibiTTSZhRuntime", lambda *args, **kwargs: runtime)
    setup_kwargs = {"root": str(tmp_path), "device": "cpu", **overrides}
    return ChibiTTSZhHandler(
        Event(),
        queue_in=Queue(),
        queue_out=Queue(),
        setup_args=(Event(),),
        setup_kwargs=setup_kwargs,
    )


def test_chibi_handler_resamples_and_emits_fixed_pcm16_blocks(monkeypatch, tmp_path):
    waveform = np.zeros(2_400, dtype=np.float32)
    waveform[0] = 0.5
    runtime = _FakeRuntime(waveform, sample_rate=24_000)
    handler = _make_handler(
        monkeypatch,
        tmp_path,
        runtime,
        speed=1.25,
        pitch_shift=-2.0,
        pitch_range=1.2,
        seed=7,
        prosody_mode="duration_pitch",
        style="疑问",
        prosody_strength=0.4,
        blocksize=512,
    )

    assert runtime.calls == []
    assert handler.sample_rate == 24_000
    assert handler.language_capabilities == SpeechLanguageCapabilities(
        languages=frozenset({"zh"}), supports_language_selection=False, supports_auto=False
    )
    assert backend_language_capabilities("tts", "chibi-tts-zh", {}, handler) == handler.language_capabilities

    blocks = list(handler.process(TTSInput(text="你好，今天天气怎么样？")))

    assert runtime.calls == [
        (
            "你好，今天天气怎么样？",
            {
                "speed": 1.25,
                "pitch_shift": -2.0,
                "pitch_range": 1.2,
                "seed": 7,
                "prosody_mode": "duration_pitch",
                "style": "疑问",
                "prosody_strength": 0.4,
            },
        )
    ]
    assert len(blocks) == 4
    assert all(block.dtype == np.int16 and block.shape == (512,) for block in blocks)
    converted = np.concatenate(blocks)
    assert converted.size == 2_048  # 2400 samples at 24 kHz -> 1600 at 16 kHz, then block padding
    assert np.max(np.abs(converted.astype(np.int32))) <= 32_767


def test_chibi_handler_saturates_float_audio_before_int16(monkeypatch, tmp_path):
    runtime = _FakeRuntime(np.array([2.0, -2.0, 1.0, -1.0], dtype=np.float32), sample_rate=16_000)
    handler = _make_handler(monkeypatch, tmp_path, runtime)

    output = list(handler.process(TTSInput(text="测试")))

    assert len(output) == 1
    assert output[0].shape == (512,)
    np.testing.assert_array_equal(output[0][:4], np.array([32767, -32768, 32767, -32768], dtype=np.int16))


@pytest.mark.parametrize(
    ("pinyin", "initial", "final"),
    [
        ("zhong1", "zh", "ong"),
        ("gui4", "g", "uei"),
        ("lun2", "l", "uen"),
        ("ju1", "j", "v"),
        ("xue2", "x", "ve"),
        ("quan2", "q", "van"),
        ("jun1", "j", "vn"),
        ("yi1", "", "i"),
        ("yao3", "", "iao"),
        ("you3", "", "iou"),
        ("wei4", "", "uei"),
        ("weng1", "", "ueng"),
        ("yue4", "", "ve"),
        ("yuan2", "", "van"),
    ],
)
def test_chibi_tone_conversion_matches_strict_mandarin_spelling(pinyin, initial, final):
    assert to_initials(pinyin, strict=True) == initial
    assert to_finals(pinyin, strict=True) == final


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"blocksize": 0}, "blocksize must be positive"),
        ({"speed": 5.0}, "speed must be finite"),
        ({"pitch_range": 4.0}, "pitch_range must be finite"),
        ({"prosody_mode": "unknown"}, "prosody_mode must be one of"),
        ({"style": "unknown"}, "style must be one of"),
        ({"prosody_strength": 1.5}, "prosody_strength must be between 0 and 1"),
    ],
)
def test_chibi_handler_validates_controls(overrides, message):
    handler = ChibiTTSZhHandler.__new__(ChibiTTSZhHandler)
    with pytest.raises(ValueError, match=message):
        handler.setup(Event(), **overrides)


def test_chibi_cli_config_is_normalized(tmp_path):
    args = parse_arguments(
        [
            "--tts",
            "chibi-tts-zh",
            "--chibi_tts_zh_root",
            str(tmp_path),
            "--chibi_tts_zh_speed",
            "1.2",
            "--chibi_tts_zh_seed",
            "9",
            "--chibi_tts_zh_blocksize",
            "256",
        ]
    )
    assert args.tts_backend.spec is TTS_BACKENDS["chibi-tts-zh"]
    assert args.tts_backend.spec.required_extra == "chibi-tts-zh"
    assert args.tts_backend.config == {
        "root": str(tmp_path),
        "device": "cpu",
        "speed": 1.2,
        "pitch_shift": 0.0,
        "pitch_range": 1.0,
        "seed": 9,
        "blocksize": 256,
        "prosody_mode": "native",
        "style": "默认",
        "prosody_strength": 0.3,
        "gen_kwargs": {},
    }


class _FakeTensor:
    def __init__(self, values: np.ndarray):
        self.values = values

    def detach(self):
        return self

    def float(self):
        return self

    def cpu(self):
        return self

    def numpy(self):
        return self.values


def test_chibi_runtime_loads_in_process_without_worker(monkeypatch, tmp_path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    loaded = SimpleNamespace(
        model=SimpleNamespace(config=SimpleNamespace(sample_rate=24_000)),
        calls=[],
    )
    expected = np.array([0.25, -0.5, 0.75], dtype=np.float32)

    def speak(text: str, **kwargs):
        loaded.calls.append((text, kwargs))
        return _FakeTensor(expected.copy()), []

    loaded.speak = speak

    def load(root, device):
        return loaded

    fake_package = ModuleType("chibi_tts_zh")
    fake_package.__path__ = []
    fake_runtime = ModuleType("chibi_tts_zh.runtime")
    fake_runtime.load_ggg_v9 = load
    fake_package.runtime = fake_runtime
    monkeypatch.setitem(sys.modules, "chibi_tts_zh", fake_package)
    monkeypatch.setitem(sys.modules, "chibi_tts_zh.runtime", fake_runtime)
    monkeypatch.setattr(runtime_module.sys, "path", list(sys.path))

    runtime = ChibiTTSZhRuntime(tmp_path, device="cpu")
    result = runtime.speak("你好", speed=1.2, pitch_shift=1.0, seed=7, prosody_mode="yomi")

    assert str(source_dir) in sys.path
    assert runtime.sample_rate == 24_000
    assert result.sample_rate == 24_000
    np.testing.assert_array_equal(result.audio, expected)
    assert loaded.calls == [
        (
            "你好",
            {
                "speed": 1.2,
                "pitch_shift": 1.0,
                "pitch_range": 1.0,
                "seed": 7,
                "prosody_mode": "yomi",
                "style": "默认",
                "prosody_strength": 0.3,
            },
        )
    ]
