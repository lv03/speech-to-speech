import logging
import sys
from contextlib import nullcontext
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest
from openai.types.realtime import RealtimeSessionCreateRequest

import speech_to_speech.TTS.qwen3_tts_handler as qwen3_tts_module
from speech_to_speech.api.openai_realtime.runtime_config import RuntimeConfig
from speech_to_speech.pipeline.console import console as pipeline_console
from speech_to_speech.pipeline.messages import AUDIO_RESPONSE_DONE, AudioOutput, EndOfResponse, TTSInput
from speech_to_speech.pipeline.speculative_turns import SpeculativeTurnTracker
from speech_to_speech.TTS.qwen3_tts_handler import Qwen3TTSHandler
from tests.turns import reopen


def _audible_stream_chunk():
    return np.full(512, 0.1, dtype=np.float32)


def _capture_loader(monkeypatch, platform):
    recorded = {}

    def mlx(self, model_name):
        assert platform == "darwin"
        recorded["model_name"] = model_name

    def faster(self, model_name, dtype, attn_implementation, backend):
        assert platform == "linux"
        recorded.update(model_name=model_name, dtype=dtype, attn_implementation=attn_implementation, backend=backend)

    monkeypatch.setattr(qwen3_tts_module, "platform", platform)
    monkeypatch.setattr(Qwen3TTSHandler, "_setup_mlx", mlx)
    monkeypatch.setattr(Qwen3TTSHandler, "_setup_faster", faster)
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)
    return recorded


def test_setup_uses_mlx_backend_on_darwin_and_maps_qwen_repo_ids(monkeypatch):
    recorded = _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
        device="cuda",
    )

    assert handler.backend == "mlx"
    assert handler.device == "mps"
    assert handler.dtype is None
    assert handler.streaming_chunk_size == 4
    assert recorded["model_name"] == "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit"


@pytest.mark.parametrize("quantization", ["4bit", "6bit", "8bit"])
def test_setup_supports_quantized_mlx_mapping_on_darwin(monkeypatch, quantization):
    recorded = _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        mlx_quantization=quantization,
    )

    assert handler.backend == "mlx"
    assert handler.mlx_quantization == quantization
    assert recorded["model_name"] == f"mlx-community/Qwen3-TTS-12Hz-0.6B-Base-{quantization}"


def test_setup_preserves_explicit_mlx_model_suffix_when_quantization_unset(monkeypatch):
    recorded = _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16",
    )

    assert handler.backend == "mlx"
    assert handler.mlx_quantization is None
    assert recorded["model_name"] == "mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16"


def test_setup_preserves_faster_backend_off_darwin(monkeypatch):
    recorded = _capture_loader(monkeypatch, "linux")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        device="cuda",
        dtype="float16",
        attn_implementation="sdpa",
    )

    assert handler.backend == "faster_qwen3_tts"
    assert handler.faster_backend == "ggml"
    assert handler.streaming_chunk_size == 8
    assert recorded == {
        "model_name": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        "dtype": "float16",
        "attn_implementation": "sdpa",
        "backend": "ggml",
    }


def test_setup_passes_torch_backend_override_off_darwin(monkeypatch):
    recorded = _capture_loader(monkeypatch, "linux")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(Event(), backend="torch")

    assert handler.backend == "faster_qwen3_tts"
    assert handler.faster_backend == "torch"
    assert recorded["backend"] == "torch"


def test_setup_passes_ggml_model_and_cache_options_to_faster_backend(monkeypatch, tmp_path):
    recorded = {}
    talker_path = tmp_path / "talker-Q4_K_M.gguf"
    codec_path = tmp_path / "codec-BF16.gguf"
    talker_path.touch()
    codec_path.touch()

    class _FakeFasterQwen3TTS:
        @classmethod
        def from_pretrained(cls, model_name, **kwargs):
            recorded["model_name"] = model_name
            recorded.update(kwargs)
            return SimpleNamespace()

    monkeypatch.setattr(qwen3_tts_module, "platform", "linux")
    monkeypatch.setitem(sys.modules, "faster_qwen3_tts", SimpleNamespace(FasterQwen3TTS=_FakeFasterQwen3TTS))
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-1.7B-Base",
        backend="ggml",
        ggml_quantization="q4_k_m",
        gguf_talker_path=talker_path,
        gguf_codec_path=codec_path,
        ref_cache_dir=tmp_path / "voice-cache",
    )

    assert handler.ggml_quantization == "Q4_K_M"
    assert recorded["model_name"] == "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
    assert recorded["backend"] == "ggml"
    assert recorded["quant"] == "Q4_K_M"
    assert recorded["gguf_talker_path"] == talker_path.resolve()
    assert recorded["gguf_codec_path"] == codec_path.resolve()
    assert recorded["qwentts_ref_cache_dir"] == (tmp_path / "voice-cache").resolve()


def test_setup_passes_ggml_quantization_for_hub_model(monkeypatch):
    recorded = {}

    class _FakeFasterQwen3TTS:
        @classmethod
        def from_pretrained(cls, model_name, **kwargs):
            recorded["model_name"] = model_name
            recorded.update(kwargs)
            return SimpleNamespace()

    monkeypatch.setattr(qwen3_tts_module, "platform", "linux")
    monkeypatch.setitem(sys.modules, "faster_qwen3_tts", SimpleNamespace(FasterQwen3TTS=_FakeFasterQwen3TTS))
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(Event(), ggml_quantization="q8_0")

    assert recorded["quant"] == "Q8_0"
    assert recorded["gguf_talker_path"] is None
    assert recorded["gguf_codec_path"] is None


def test_setup_rejects_incomplete_local_gguf_pair(monkeypatch, tmp_path):
    monkeypatch.setattr(qwen3_tts_module, "platform", "linux")
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    with pytest.raises(ValueError, match="gguf_talker_path.*gguf_codec_path"):
        handler.setup(Event(), gguf_talker_path=tmp_path / "talker.gguf")


def test_setup_rejects_cached_ggml_references_with_torch_backend(monkeypatch):
    monkeypatch.setattr(qwen3_tts_module, "platform", "linux")
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    with pytest.raises(ValueError, match="cached .* references require backend='ggml'"):
        handler.setup(Event(), backend="torch", ref_spk="voice.spk")


def test_setup_defaults_to_custom_voice_profile_off_darwin(monkeypatch):
    recorded = _capture_loader(monkeypatch, "linux")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(Event())

    assert handler.backend == "faster_qwen3_tts"
    assert handler.faster_backend == "ggml"
    assert recorded["model_name"] == "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice"
    assert recorded["backend"] == "ggml"
    assert handler.ref_audio is None
    assert handler.speaker == "Aiden"
    assert handler.language == "auto"
    assert handler.non_streaming_mode is None
    assert handler._faster_non_streaming_mode() is True


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("zh", "chinese"),
        ("zh-CN", "chinese"),
        ("zh_Hans", "chinese"),
        ("Chinese", "chinese"),
        ("en-US", "english"),
        ("English", "english"),
        ("Auto", "auto"),
        ("", "auto"),
    ],
)
def test_setup_normalizes_qwen3_language_aliases(monkeypatch, language, expected):
    _capture_loader(monkeypatch, "linux")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(Event(), language=language)

    assert handler.language == expected


def test_setup_preserves_explicit_chunk_size_on_darwin(monkeypatch):
    _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)
    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        streaming_chunk_size=4,
    )

    assert handler.backend == "mlx"
    assert handler.streaming_chunk_size == 4


def test_setup_logs_when_non_streaming_mode_set_on_darwin(monkeypatch, caplog):
    _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)

    with caplog.at_level("DEBUG"):
        handler.setup(
            Event(),
            model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
            non_streaming_mode=True,
        )

    assert "non-streaming decode enabled" in caplog.text


def test_setup_rejects_invalid_mlx_quantization(monkeypatch):
    _capture_loader(monkeypatch, "darwin")
    handler = object.__new__(Qwen3TTSHandler)

    with pytest.raises(ValueError, match="Unsupported qwen3_tts_mlx_quantization"):
        handler.setup(
            Event(),
            model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
            mlx_quantization="5bit",
        )


def test_setup_rejects_invalid_faster_backend(monkeypatch):
    monkeypatch.setattr(qwen3_tts_module, "platform", "linux")
    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    with pytest.raises(ValueError, match="Unsupported qwen3_tts_backend"):
        handler.setup(Event(), backend="cuda")


@pytest.mark.parametrize("faster_backend", ["ggml", "torch"])
def test_warmup_uses_public_faster_backend_api(faster_backend):
    calls = []
    generated = []
    handler = object.__new__(Qwen3TTSHandler)
    handler.backend = "faster_qwen3_tts"
    handler.faster_backend = faster_backend
    handler.parity_mode = False
    handler.model = SimpleNamespace(
        warmup=lambda **kwargs: calls.append(kwargs),
    )
    handler._warmup_process = lambda text: generated.append(text) or iter(())

    handler.warmup()

    assert calls == [{"prefill_len": 100}]
    assert generated == ["Hello, this is a warmup."]


def test_warmup_logs_backend_neutral_failure(caplog):
    def fail_warmup(**_kwargs):
        raise RuntimeError("boom")

    handler = object.__new__(Qwen3TTSHandler)
    handler.backend = "faster_qwen3_tts"
    handler.faster_backend = "ggml"
    handler.parity_mode = False
    handler.model = SimpleNamespace(warmup=fail_warmup)
    handler._warmup_process = lambda _text: iter(())

    with caplog.at_level(logging.WARNING):
        handler.warmup()

    assert "Qwen3-TTS backend warmup failed: boom" in caplog.text
    assert "CUDA graph capture failed" not in caplog.text


def test_mlx_helper_methods_use_model_config_and_streaming_conversion():
    handler = object.__new__(Qwen3TTSHandler)
    handler.backend = "mlx"
    handler.model_name = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-bf16"
    handler.speaker = None
    handler.streaming_chunk_size = 8
    handler.model = SimpleNamespace(
        config=SimpleNamespace(tts_model_type="custom_voice"),
        get_supported_speakers=lambda: ["Vivian", "Ryan"],
    )

    assert handler._model_type() == "custom_voice"
    assert handler._resolve_speaker() == "Vivian"
    assert handler._mlx_streaming_interval() == pytest.approx(0.64)


def test_local_gguf_filename_takes_precedence_when_inferring_model_type():
    handler = object.__new__(Qwen3TTSHandler)
    handler.model_name = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
    handler.gguf_talker_path = Path("qwen-talker-1.7b-base-Q4_K_M.gguf")

    assert handler._infer_model_type_from_name() == "base"


def test_local_gguf_parent_directory_does_not_affect_model_type_inference():
    handler = object.__new__(Qwen3TTSHandler)
    handler.model_name = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
    handler.gguf_talker_path = Path("/srv/database/qwen-talker-1.7b-Q4_K_M.gguf")

    assert handler._infer_model_type_from_name() == "custom_voice"


def test_prepare_mlx_ref_audio_normalizes_file_and_caches_result(monkeypatch, tmp_path):
    source = tmp_path / "source.wav"
    source.write_bytes(b"fake")

    save_calls = []

    fake_sf = SimpleNamespace(
        read=lambda path, always_2d=False, dtype=None: (
            [[0.1, 0.2], [0.3, 0.4]],
            44100,
        ),
        write=lambda path, waveform, sample_rate, format=None, subtype=None: (
            save_calls.append((path, sample_rate, format, subtype)),
            Path(path).write_bytes(b"RIFF"),
        ),
    )
    monkeypatch.setitem(sys.modules, "soundfile", fake_sf)

    handler = object.__new__(Qwen3TTSHandler)
    handler.backend = "mlx"
    handler.model = SimpleNamespace(sample_rate=24000)
    handler._mlx_ref_audio_cache = {}
    handler._mlx_temp_ref_audio_files = set()

    normalized = handler._prepare_mlx_ref_audio(str(source))
    normalized_again = handler._prepare_mlx_ref_audio(str(source))

    assert normalized == normalized_again
    assert Path(normalized).exists()
    assert save_calls == [(normalized, 24000, "WAV", "PCM_16")]


def test_apply_session_voice_override_warns_for_non_file_for_base_model(caplog):
    handler = object.__new__(Qwen3TTSHandler)
    fake_cfg = SimpleNamespace(session=SimpleNamespace(audio=SimpleNamespace(output=SimpleNamespace(voice="alloy"))))
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None

    with caplog.at_level("WARNING"):
        handler._apply_session_voice_override("base", runtime_config=fake_cfg)

    assert handler.ref_audio == "TTS/ref_audio.wav"
    assert handler.speaker is None
    assert "Ignoring Qwen3-TTS session voice override" in caplog.text


def test_apply_session_voice_override_ignores_unsupported_custom_voice_speaker(caplog):
    handler = object.__new__(Qwen3TTSHandler)
    fake_cfg = SimpleNamespace(session=SimpleNamespace(audio=SimpleNamespace(output=SimpleNamespace(voice="cedar"))))
    handler.ref_audio = None
    handler.speaker = "Aiden"
    handler.model = SimpleNamespace(model=SimpleNamespace(get_supported_speakers=lambda: ["aiden", "vivian"]))

    with caplog.at_level("WARNING"):
        handler._apply_session_voice_override("custom_voice", runtime_config=fake_cfg)

    assert handler.ref_audio is None
    assert handler.speaker == "Aiden"
    assert "not a supported CustomVoice speaker" in caplog.text
    assert "cedar" in caplog.text


def test_apply_session_voice_override_accepts_supported_custom_voice_speaker():
    handler = object.__new__(Qwen3TTSHandler)
    fake_cfg = SimpleNamespace(session=SimpleNamespace(audio=SimpleNamespace(output=SimpleNamespace(voice="Vivian"))))
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = "Aiden"
    handler.model = SimpleNamespace(model=SimpleNamespace(get_supported_speakers=lambda: ["aiden", "vivian"]))

    handler._apply_session_voice_override("custom_voice", runtime_config=fake_cfg)

    assert handler.ref_audio is None
    assert handler.speaker == "vivian"


def test_process_only_reenables_listening_after_end_of_response(monkeypatch):
    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None
    handler.instruct = None
    handler.language = "English"
    handler.backend = "mlx"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))
    handler._apply_session_voice_override = lambda model_type, runtime_config=None, response=None: None
    handler._process_voice_clone = lambda text, language=None, timer=None: iter([np.zeros(512, dtype=np.int16)])

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.", runtime_config=RuntimeConfig())))

    assert len(outputs) == 1
    assert handler.should_listen.is_set() is False

    end_outputs = list(handler.process(EndOfResponse()))

    assert end_outputs == [AUDIO_RESPONSE_DONE]


def test_process_passes_selected_language_without_changing_setup_default(monkeypatch):
    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None
    handler.instruct = None
    handler.language = "english"
    handler.backend = "mlx"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))
    handler._apply_session_voice_override = lambda model_type, runtime_config=None, response=None: None
    requested = []
    handler._process_voice_clone = lambda text, language, timer=None: (
        requested.append(language),
        iter([np.zeros(512, dtype=np.int16)]),
    )[1]
    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)
    config = RuntimeConfig(
        session=RealtimeSessionCreateRequest(
            type="realtime",
            audio={"input": {"transcription": {"language": "es"}}},
        )
    )

    assert list(handler.process(TTSInput(text="Hola.", runtime_config=config)))

    assert requested == ["spanish"]
    assert handler.language == "english"


def test_stale_keyed_terminal_becomes_cleanup_after_lm_tts_handoff():
    tracker = SpeculativeTurnTracker()
    tracker.start_turn()
    handler = object.__new__(Qwen3TTSHandler)
    handler.speculative_turns = tracker
    terminal = EndOfResponse(
        response_key="response_1",
        turn_id="turn_1",
        turn_revision=0,
        cancel_generation=7,
    )
    reopen(tracker)

    outputs = list(handler.process(terminal))
    queued = handler.output_for_queue(outputs[0], terminal)

    assert outputs == [AUDIO_RESPONSE_DONE]
    assert terminal.cleanup_only is True
    assert isinstance(queued, AudioOutput)
    assert queued.response_key == "response_1"
    assert queued.cancel_generation == 7
    assert queued.cleanup_only is True


@pytest.mark.parametrize(
    "pending,item",
    [
        pytest.param(True, TTSInput(text="stale", turn_id="turn_1", turn_revision=0), id="pending-text"),
        pytest.param(True, EndOfResponse(turn_id="turn_1", turn_revision=0), id="pending-terminal"),
        pytest.param(False, EndOfResponse(turn_id="turn_1", turn_revision=0), id="grace-terminal"),
    ],
)
def test_reopen_blocks_then_discards_the_superseded_item(pending, item):
    tracker = SpeculativeTurnTracker()
    tracker.start_turn()
    if pending:
        candidate_revision = tracker.begin_reopen_candidate("turn_1", 0)
    else:
        tracker.start_reopen_grace("turn_1", 0, grace_s=0.5)
    handler = object.__new__(Qwen3TTSHandler)
    handler.speculative_turns = tracker
    done = Event()
    outputs = []

    def run_process():
        outputs.extend(handler.process(item))
        done.set()

    thread = Thread(target=run_process)
    thread.start()

    assert not done.wait(0.05)
    if not pending:
        candidate_revision = tracker.begin_reopen_candidate("turn_1", 0)
    assert tracker.confirm_reopen_candidate("turn_1", 0, candidate_revision)
    assert done.wait(1.0)
    thread.join(timeout=1.0)

    assert outputs == []


def test_process_waits_for_reopen_grace_and_drops_stale_tts_input(monkeypatch):
    tracker = SpeculativeTurnTracker()
    tracker.start_turn()
    tracker.start_reopen_grace("turn_1", 0, grace_s=0.5)
    handler = object.__new__(Qwen3TTSHandler)
    handler.speculative_turns = tracker
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None
    handler.instruct = None
    handler.language = "English"
    handler.backend = "mlx"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))
    handler._apply_session_voice_override = lambda model_type, runtime_config=None, response=None: None
    synth_started = Event()

    def _process_voice_clone(text, language=None, timer=None):
        synth_started.set()
        yield np.zeros(512, dtype=np.int16)

    handler._process_voice_clone = _process_voice_clone
    printed: list[str] = []
    monkeypatch.setattr(pipeline_console, "print", lambda msg, *args, **kwargs: printed.append(msg))

    done = Event()
    outputs = []

    def run_process():
        outputs.extend(
            handler.process(
                TTSInput(
                    text="stale",
                    turn_id="turn_1",
                    turn_revision=0,
                )
            )
        )
        done.set()

    thread = Thread(target=run_process)
    thread.start()

    # Synthesis begins speculatively during grace, then holds before committing
    # or yielding the first audio block.
    assert synth_started.wait(0.5)
    assert not done.wait(0.05)
    assert outputs == [] and printed == []
    assert not tracker.is_committed("turn_1", 0)
    candidate_revision = tracker.begin_reopen_candidate("turn_1", 0)
    assert tracker.confirm_reopen_candidate("turn_1", 0, candidate_revision)
    assert done.wait(1.0)
    thread.join(timeout=1.0)

    assert outputs == [] and printed == []
    assert not tracker.is_committed("turn_1", 0)


def test_process_commits_turn_before_yielding_first_audio(monkeypatch, caplog):
    tracker = SpeculativeTurnTracker()
    tracker.start_turn()
    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.speculative_turns = tracker
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None
    handler.instruct = None
    handler.language = "English"
    handler.backend = "mlx"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))
    handler._apply_session_voice_override = lambda model_type, runtime_config=None, response=None: None

    def _process_voice_clone(text, language=None, timer=None):
        assert not tracker.is_committed("turn_1", 0)
        yield np.zeros(512, dtype=np.int16)

    handler._process_voice_clone = _process_voice_clone

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    with caplog.at_level(logging.INFO, logger="speech_to_speech.TTS.qwen3_tts_handler"):
        outputs = list(
            handler.process(
                TTSInput(
                    text="Hello there.",
                    turn_id="turn_1",
                    turn_revision=0,
                    speech_stopped_at_s=qwen3_tts_module.perf_counter() - 1.0,
                )
            )
        )

    assert len(outputs) == 1
    assert tracker.is_committed("turn_1", 0)
    assert "Last speech detected to first speech out:" in caplog.text


def test_process_does_not_set_should_listen_when_generation_fails(monkeypatch):
    """TTS no longer manages should_listen; the I/O streamer does via AUDIO_RESPONSE_DONE."""
    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.speaker = None
    handler.instruct = None
    handler.language = "English"
    handler.backend = "mlx"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))
    handler._apply_session_voice_override = lambda model_type, runtime_config=None, response=None: None

    def _boom(text, language=None, timer=None):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    handler._process_voice_clone = _boom

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.")))

    assert outputs == []
    assert handler.should_listen.is_set() is False


def _capturing_faster_backend(monkeypatch, *, model_type, generate_method):
    captured = {}

    def generate(**kwargs):
        captured.update(kwargs)
        yield _audible_stream_chunk(), 16000, {}

    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav" if model_type == "base" else None
    handler.ref_text = "Reference text."
    handler.speaker = "Vivian" if model_type == "custom_voice" else None
    handler.instruct = {"base": None, "custom_voice": "calm", "voice_design": "bright radio voice"}[model_type]
    handler.language = "English"
    handler.xvec_only = False
    handler.parity_mode = False
    handler.non_streaming_mode = None
    handler.streaming_chunk_size = 8
    handler.max_new_tokens = 360
    handler.blocksize = 512
    handler.backend = "faster_qwen3_tts"
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(model=SimpleNamespace(model=SimpleNamespace(tts_model_type=model_type)))
    setattr(handler.model, generate_method, generate)
    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)
    return handler, captured


@pytest.mark.parametrize(
    "model_type,generate_method",
    [
        ("base", "generate_voice_clone_streaming"),
        ("custom_voice", "generate_custom_voice_streaming"),
        ("voice_design", "generate_voice_design_streaming"),
    ],
)
@pytest.mark.parametrize("override", [None, False, True])
def test_faster_backend_receives_non_streaming_mode(monkeypatch, model_type, generate_method, override):
    handler, captured = _capturing_faster_backend(monkeypatch, model_type=model_type, generate_method=generate_method)
    handler.non_streaming_mode = override
    assert len(list(handler.process(TTSInput(text="Hello there.")))) == 1
    assert captured["non_streaming_mode"] is (True if override is None else override)


def test_process_voice_clone_uses_precomputed_ggml_references_without_audio(monkeypatch):
    handler, captured = _capturing_faster_backend(
        monkeypatch, model_type="base", generate_method="generate_voice_clone_streaming"
    )
    handler.ref_audio = None
    handler.ref_spk = Path("voice.spk")
    handler.ref_rvq = Path("voice.rvq")
    handler.non_streaming_mode = True
    handler.faster_backend = "ggml"
    assert len(list(handler.process(TTSInput(text="Hello there.")))) == 1
    assert captured["ref_audio"] is None
    assert captured["ref_spk"] == Path("voice.spk")
    assert captured["ref_rvq"] == Path("voice.rvq")


def test_estimate_max_new_tokens_scales_with_utterance_length():
    handler = object.__new__(Qwen3TTSHandler)
    handler.streaming_chunk_size = 8
    handler.max_new_tokens = 1536

    short_budget = handler._estimate_max_new_tokens("Hello there.")
    long_text = " ".join(["This is a deliberately long sentence for the Qwen3 TTS budget estimator."] * 12)
    long_budget = handler._estimate_max_new_tokens(long_text)

    assert short_budget == 90
    assert long_budget > short_budget
    assert long_budget % handler.streaming_chunk_size == 0
    assert long_budget <= handler.max_new_tokens


def test_estimate_max_new_tokens_uses_cjk_speaking_rate():
    handler = object.__new__(Qwen3TTSHandler)
    handler.streaming_chunk_size = 8
    handler.max_new_tokens = 1536

    short_text = "我懂，心情不好时会让人特别疲惫。"
    long_text = (
        "上海是一座充满活力的现代化大都市，既有繁华的金融中心和摩天大楼，也有老城厢的弄堂风情"
        "和江南水乡的韵味。这里交通便利，餐饮选择丰富，从精致西餐到地道小馆应有尽有。同时，上海"
        "还是文化与创新的交汇点，艺术展览、科技展会和国际活动频繁。如果你喜欢快节奏的生活和多元"
        "的氛围，上海会是个很吸引人的地方。你想了解哪方面的具体信息呢？"
    )

    assert handler._estimate_max_new_tokens(short_text) == 90
    assert handler._estimate_max_new_tokens(long_text) == 576


def test_estimate_max_new_tokens_respects_configured_cap():
    handler = object.__new__(Qwen3TTSHandler)
    handler.streaming_chunk_size = 8
    handler.max_new_tokens = 400

    long_text = " ".join(["This is a deliberately long sentence for the Qwen3 TTS budget estimator."] * 12)

    assert handler._estimate_max_new_tokens(long_text) == 400


def test_estimate_max_new_tokens_can_exceed_default_ceiling_when_raised():
    handler = object.__new__(Qwen3TTSHandler)
    handler.streaming_chunk_size = 8
    handler.max_new_tokens = 2400

    long_text = " ".join(["This is a deliberately long sentence for the Qwen3 TTS budget estimator."] * 30)

    assert handler._estimate_max_new_tokens(long_text) > 1536


def test_process_voice_clone_scales_max_new_tokens_for_faster_backend(monkeypatch):
    handler, captured = _capturing_faster_backend(
        monkeypatch, model_type="base", generate_method="generate_voice_clone_streaming"
    )
    handler.max_new_tokens = 1536

    long_text = " ".join(["This is a deliberately long sentence for the faster Qwen3 TTS backend."] * 12)
    outputs = list(handler.process(TTSInput(text=long_text)))

    assert len(outputs) == 1
    assert captured["max_new_tokens"] == handler._estimate_max_new_tokens(long_text)
    assert captured["max_new_tokens"] > 360


def test_process_voice_clone_scales_max_tokens_for_mlx_backend(monkeypatch):
    captured = {}

    handler = object.__new__(Qwen3TTSHandler)
    handler.should_listen = Event()
    handler.cancel_scope = None
    handler.ref_audio = "TTS/ref_audio.wav"
    handler.ref_text = "Reference text."
    handler.speaker = None
    handler.instruct = None
    handler.language = "English"
    handler.xvec_only = False
    handler.parity_mode = False
    handler.non_streaming_mode = None
    handler.streaming_chunk_size = 4
    handler.max_new_tokens = 1536
    handler.blocksize = 512
    handler.backend = "mlx"
    handler.gen_kwargs = {}
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(
        config=SimpleNamespace(tts_model_type="base"),
        generate=lambda **kwargs: (
            captured.update(kwargs),
            iter([(_audible_stream_chunk(), 16000, {})]),
        )[1],
    )
    handler._prepare_mlx_ref_audio = lambda ref_audio: ref_audio

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)
    monkeypatch.setattr(qwen3_tts_module, "MLXLockContext", lambda **kwargs: nullcontext(True))

    long_text = " ".join(["This is a deliberately long sentence for the MLX Qwen3 TTS backend."] * 12)
    outputs = list(handler.process(TTSInput(text=long_text)))

    assert len(outputs) == 1
    assert captured["max_tokens"] == handler._estimate_max_new_tokens(long_text)
    assert captured["max_tokens"] > 360


@pytest.mark.parametrize(
    ("configured_language", "incoming_language", "detect_assistant_language", "selected_language", "expected"),
    [
        ("auto", "en", False, None, "auto"),
        ("auto", "de", False, None, "auto"),
        ("auto", "en", True, None, "english"),
        ("auto", "de", True, None, "german"),
        ("auto", None, True, None, "auto"),
        ("auto", "es", True, None, "spanish"),
        ("auto", "xx", True, None, "auto"),
        ("french", "en", True, None, "french"),
        ("auto", "en", False, "es", "english"),
        ("auto", "nl", False, "es", "spanish"),
        ("auto", "de", False, "auto", "german"),
        ("auto", "ca", False, "auto", "auto"),
    ],
)
def test_process_custom_voice_uses_assistant_language_only_when_enabled(
    monkeypatch, configured_language, incoming_language, detect_assistant_language, selected_language, expected
):
    captured = {}

    handler = object.__new__(Qwen3TTSHandler)
    handler.cancel_scope = None
    handler.speculative_turns = None
    handler.ref_audio = None
    handler.ref_spk = None
    handler.ref_rvq = None
    handler.speaker = "Ryan"
    handler.instruct = None
    handler.language = configured_language
    handler.detect_llm_output_language = detect_assistant_language
    handler.streaming_chunk_size = 4
    handler.max_new_tokens = 1536
    handler.blocksize = 512
    handler.backend = "mlx"
    handler.gen_kwargs = {}
    handler.queue_in = Queue()
    handler.model = SimpleNamespace(
        config=SimpleNamespace(tts_model_type="custom_voice"),
        generate_custom_voice=lambda **kwargs: (captured.update(kwargs), iter([(_audible_stream_chunk(), 16000, {})]))[
            1
        ],
    )
    handler._apply_session_voice_override = lambda *args: None

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)
    monkeypatch.setattr(qwen3_tts_module, "MLXLockContext", lambda **kwargs: nullcontext(True))

    config = (
        RuntimeConfig(
            session=RealtimeSessionCreateRequest(
                type="realtime",
                audio={"input": {"transcription": {"language": selected_language}}},
            )
        )
        if selected_language is not None
        else None
    )
    tts_input = TTSInput(
        text="Hello there.",
        language_code=incoming_language,
        tts_language_code=incoming_language,
        runtime_config=config,
    )
    if selected_language == "es":
        config.session.audio.input.transcription.language = "de"
    assert len(list(handler.process(tts_input))) == 1
    assert captured["language"] == expected
    assert handler.language == configured_language
    assert not hasattr(handler, "_active_language")


@pytest.mark.parametrize("cuts", [[], [15360, 30720], [7680, 15360, 23040], [1, 17, 1920, 9999, 20000]])
def test_stream_resampling_matches_whole_signal_across_chunk_boundaries(cuts):
    from scipy.signal import resample_poly

    handler = object.__new__(Qwen3TTSHandler)
    handler.cancel_scope = None
    handler.blocksize = 512
    samples = (0.5 * np.sin(2 * np.pi * 220 * np.arange(36001) / 24000)).astype(np.float32)
    native_pcm = handler._to_int16(samples).astype(float)
    expected = np.clip(np.round(resample_poly(native_pcm, 2, 3)), -32768, 32767).astype(np.int16)

    chunks = ((part, 24000, None) for part in np.split(samples, cuts))
    actual = np.concatenate(list(handler._stream(chunks, "test")))

    np.testing.assert_array_equal(actual, expected)


@pytest.mark.parametrize("sample_count", [700, 769, 1300])
@pytest.mark.parametrize("sample_rate", [16000, 24000])
@pytest.mark.parametrize("cancel_after_first", [False, True])
def test_stream_preserves_short_tail_and_discards_pending_audio_on_cancel(
    cancel_after_first, sample_rate, sample_count
):
    from scipy.signal import resample_poly

    from speech_to_speech.pipeline.cancel_scope import CancelScope

    handler = object.__new__(Qwen3TTSHandler)
    handler.blocksize = 512
    handler.cancel_scope = CancelScope()
    samples = np.full(sample_count, 0.25, dtype=np.float32)
    expected = handler._to_int16(samples)
    if sample_rate != 16000:
        expected = np.clip(np.round(resample_poly(expected.astype(float), 2, 3)), -32768, 32767).astype(np.int16)
    stream = handler._stream(iter([(samples[:100], sample_rate, None), (samples[100:], sample_rate, None)]), "test")
    first = next(stream)
    assert first.size == min(512, len(expected))
    if cancel_after_first:
        handler.cancel_scope.cancel()
        assert list(stream) == []
    else:
        np.testing.assert_array_equal(np.concatenate([first, *stream]), expected)


def _stream_item(samples: int = 512):
    """_stream 认的形状：``(audio, sample_rate, timing)`` 三元组。"""

    return (np.full(samples, 0.1, dtype=np.float32), 16000, {})


def test_setup_mlx_non_streaming_mode_maps_to_batch_decode(monkeypatch, caplog):

    def _setup_mlx(self, model_name):

        return None

    monkeypatch.setattr(qwen3_tts_module, "platform", "darwin")

    monkeypatch.setattr(Qwen3TTSHandler, "_setup_mlx", _setup_mlx)

    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    with caplog.at_level("INFO"):
        handler.setup(
            Event(),
            model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
            non_streaming_mode=True,
        )

    assert handler._mlx_stream_enabled() is False

    assert "non-streaming decode" in caplog.text


def test_setup_mlx_streams_by_default(monkeypatch, caplog):

    def _setup_mlx(self, model_name):

        return None

    monkeypatch.setattr(qwen3_tts_module, "platform", "darwin")

    monkeypatch.setattr(Qwen3TTSHandler, "_setup_mlx", _setup_mlx)

    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    with caplog.at_level("INFO"):
        handler.setup(
            Event(),
            model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        )

    assert handler._mlx_stream_enabled() is True

    assert "streaming decode" in caplog.text


def test_setup_mlx_streaming_is_opt_in(monkeypatch, caplog):

    def _setup_mlx(self, model_name):

        return None

    monkeypatch.setattr(qwen3_tts_module, "platform", "darwin")

    monkeypatch.setattr(Qwen3TTSHandler, "_setup_mlx", _setup_mlx)

    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        non_streaming_mode=False,
    )

    assert handler._mlx_stream_enabled() is True


@pytest.fixture
def _mlx_loader_stub(monkeypatch, stub_huggingface_hub):
    """Capture what mlx-audio is asked to load without touching real weights."""

    fake_module = ModuleType("mlx_audio.tts.utils")

    requested: list[object] = []

    def _load_model(model: object):

        requested.append(model)

        return SimpleNamespace(name=model)

    fake_module.load_model = _load_model  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "mlx_audio.tts.utils", fake_module)

    return requested


@pytest.fixture
def _fake_hf_cache(tmp_path, monkeypatch):
    """Point the Hugging Face cache constants at a throwaway directory."""

    from huggingface_hub import constants as hf_constants

    cache_root = tmp_path / "hub"

    cache_root.mkdir()

    monkeypatch.setattr(hf_constants, "HF_HUB_CACHE", str(cache_root))

    return cache_root


def _write_snapshot(cache_root, repo_id, revision="rev1"):

    repo_dir = cache_root / f"models--{repo_id.replace('/', '--')}"

    snapshot = repo_dir / "snapshots" / revision

    snapshot.mkdir(parents=True)

    (snapshot / "config.json").write_text("{}", encoding="utf-8")

    (snapshot / "model.safetensors").write_bytes(b"")

    refs = repo_dir / "refs"

    refs.mkdir(exist_ok=True)

    (refs / "main").write_text(revision, encoding="utf-8")

    return snapshot


@pytest.fixture(autouse=True)
def _clear_shared_model_registry():
    """Keep the process-wide shared-model registry from leaking between tests."""

    from speech_to_speech.utils.model_registry import reset_shared_models

    reset_shared_models()

    yield

    reset_shared_models()


def _mlx_handler(**overrides):

    handler = object.__new__(Qwen3TTSHandler)

    handler.mlx_quantization = "6bit"

    handler.mlx_prefer_local = True

    handler.mlx_local_files_only = False

    handler.model = None

    for name, value in overrides.items():
        setattr(handler, name, value)

    return handler


def test_setup_mlx_loads_cached_snapshot_without_hub_lookup(monkeypatch, caplog, _mlx_loader_stub, _fake_hf_cache):

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    snapshot = _write_snapshot(_fake_hf_cache, repo_id)

    handler = _mlx_handler()

    with caplog.at_level("INFO"):
        handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == [snapshot]

    assert handler.model.name == snapshot

    assert "source=local-cache" in caplog.text

    assert "cache=hit(" in caplog.text


def test_setup_mlx_falls_back_to_hub_when_cache_is_cold(monkeypatch, caplog, _mlx_loader_stub, _fake_hf_cache):

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    handler = _mlx_handler()

    with caplog.at_level("INFO"):
        handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == [repo_id]

    assert "source=local-cache-miss" in caplog.text

    assert "cache=miss" in caplog.text


def test_setup_mlx_prefer_local_disabled_keeps_hub_resolution(monkeypatch, _mlx_loader_stub, _fake_hf_cache):

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    _write_snapshot(_fake_hf_cache, repo_id)

    handler = _mlx_handler(mlx_prefer_local=False)

    handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == [repo_id]


def test_setup_mlx_local_files_only_uses_cache(monkeypatch, _mlx_loader_stub, _fake_hf_cache):

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    snapshot = _write_snapshot(_fake_hf_cache, repo_id)

    handler = _mlx_handler(mlx_prefer_local=False, mlx_local_files_only=True)

    handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == [snapshot]


def test_setup_mlx_local_files_only_fails_fast_on_cold_cache(monkeypatch, _mlx_loader_stub, _fake_hf_cache):

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    handler = _mlx_handler(mlx_local_files_only=True)

    with pytest.raises(RuntimeError, match="not present in the local Hugging Face cache"):
        handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == []


def test_setup_mlx_ignores_local_range_snapshot(monkeypatch, _mlx_loader_stub, _fake_hf_cache):
    """mlx-audio resolves a folder containing config.json; a snapshot without weights is incomplete."""

    repo_id = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-6bit"

    snapshot = _fake_hf_cache / f"models--{repo_id.replace('/', '--')}" / "snapshots" / "rev1"

    snapshot.mkdir(parents=True)

    (snapshot / "config.json").write_text("{}", encoding="utf-8")

    handler = _mlx_handler()

    handler._setup_mlx(repo_id)

    assert _mlx_loader_stub == [repo_id]


def test_setup_accepts_mlx_local_loading_flags(monkeypatch):

    recorded = {}

    def _setup_mlx(self, model_name):

        recorded["prefer_local"] = self.mlx_prefer_local

        recorded["local_files_only"] = self.mlx_local_files_only

    monkeypatch.setattr(qwen3_tts_module, "platform", "darwin")

    monkeypatch.setattr(Qwen3TTSHandler, "_setup_mlx", _setup_mlx)

    monkeypatch.setattr(Qwen3TTSHandler, "warmup", lambda self: None)

    handler = object.__new__(Qwen3TTSHandler)

    handler.setup(
        Event(),
        model_name="Qwen/Qwen3-TTS-12Hz-0.6B-Base",
        mlx_prefer_local=False,
        mlx_local_files_only=True,
    )

    assert recorded == {"prefer_local": False, "local_files_only": True}


def test_mlx_stream_kwargs_stream_by_default():

    handler = object.__new__(Qwen3TTSHandler)

    handler.non_streaming_mode = None

    handler.streaming_chunk_size = 4

    handler.gen_kwargs = {}

    kwargs = handler._mlx_stream_kwargs(max_tokens=360)

    assert kwargs["stream"] is True

    assert kwargs["streaming_interval"] == 4 / 12.5


def test_mlx_stream_kwargs_non_streaming_when_true():

    handler = object.__new__(Qwen3TTSHandler)

    handler.non_streaming_mode = True

    handler.streaming_chunk_size = 4

    handler.gen_kwargs = {}

    assert handler._mlx_stream_kwargs(max_tokens=360) == {
        "max_tokens": 360,
        "verbose": False,
        "stream": False,
    }


def test_mlx_stream_kwargs_include_interval_when_streaming():

    handler = object.__new__(Qwen3TTSHandler)

    handler.non_streaming_mode = False

    handler.streaming_chunk_size = 4

    handler.gen_kwargs = {}

    kwargs = handler._mlx_stream_kwargs(max_tokens=360)

    assert kwargs["max_tokens"] == 360

    assert kwargs["stream"] is True

    assert kwargs["streaming_interval"] == 4 / 12.5


def test_process_voice_clone_passes_non_streaming_mode_to_faster_backend(monkeypatch):

    captured = {}

    handler = object.__new__(Qwen3TTSHandler)

    handler.should_listen = Event()

    handler.cancel_scope = None

    handler.ref_audio = "TTS/ref_audio.wav"

    handler.ref_text = "Reference text."

    handler.speaker = None

    handler.instruct = None

    handler.language = "English"

    handler.xvec_only = False

    handler.parity_mode = False

    handler.non_streaming_mode = False

    handler.streaming_chunk_size = 8

    handler.max_new_tokens = 360

    handler.blocksize = 512

    handler.backend = "faster_qwen3_tts"

    handler.queue_in = Queue()

    handler.model = SimpleNamespace(
        model=SimpleNamespace(model=SimpleNamespace(tts_model_type="base")),
        generate_voice_clone_streaming=lambda **kwargs: (
            captured.update(kwargs),
            iter([(_audible_stream_chunk(), 16000, {})]),
        )[1],
    )

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.")))

    assert len(outputs) == 1

    assert captured["non_streaming_mode"] is False


def test_process_voice_clone_passes_none_non_streaming_mode_when_unset(monkeypatch):

    captured = {}

    handler = object.__new__(Qwen3TTSHandler)

    handler.should_listen = Event()

    handler.cancel_scope = None

    handler.ref_audio = "TTS/ref_audio.wav"

    handler.ref_text = "Reference text."

    handler.speaker = None

    handler.instruct = None

    handler.language = "English"

    handler.xvec_only = False

    handler.parity_mode = False

    handler.non_streaming_mode = None

    handler.streaming_chunk_size = 8

    handler.max_new_tokens = 360

    handler.blocksize = 512

    handler.backend = "faster_qwen3_tts"

    handler.queue_in = Queue()

    handler.model = SimpleNamespace(
        model=SimpleNamespace(model=SimpleNamespace(tts_model_type="base")),
        generate_voice_clone_streaming=lambda **kwargs: (
            captured.update(kwargs),
            iter([(_audible_stream_chunk(), 16000, {})]),
        )[1],
    )

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.")))

    assert len(outputs) == 1

    # None (unset) is normalized to faster-qwen3's historical default True.

    assert captured["non_streaming_mode"] is True


@pytest.mark.parametrize("override", [None, False, True])
def test_process_custom_voice_passes_non_streaming_mode_to_faster_backend(monkeypatch, override):

    captured = {}

    handler = object.__new__(Qwen3TTSHandler)

    handler.should_listen = Event()

    handler.cancel_scope = None

    handler.ref_audio = None

    handler.ref_text = "Reference text."

    handler.speaker = "Vivian"

    handler.instruct = "calm"

    handler.language = "English"

    handler.xvec_only = False

    handler.parity_mode = False

    handler.non_streaming_mode = override

    handler.streaming_chunk_size = 8

    handler.max_new_tokens = 360

    handler.blocksize = 512

    handler.backend = "faster_qwen3_tts"

    handler.queue_in = Queue()

    handler.model = SimpleNamespace(
        model=SimpleNamespace(model=SimpleNamespace(tts_model_type="custom_voice")),
        generate_custom_voice_streaming=lambda **kwargs: (
            captured.update(kwargs),
            iter([(_audible_stream_chunk(), 16000, {})]),
        )[1],
    )

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.")))

    assert len(outputs) == 1

    assert captured["non_streaming_mode"] is (True if override is None else override)


@pytest.mark.parametrize("override", [None, False, True])
def test_process_voice_design_passes_non_streaming_mode_to_faster_backend(monkeypatch, override):

    captured = {}

    handler = object.__new__(Qwen3TTSHandler)

    handler.should_listen = Event()

    handler.cancel_scope = None

    handler.ref_audio = None

    handler.ref_text = "Reference text."

    handler.speaker = None

    handler.instruct = "bright radio voice"

    handler.language = "English"

    handler.xvec_only = False

    handler.parity_mode = False

    handler.non_streaming_mode = override

    handler.streaming_chunk_size = 8

    handler.max_new_tokens = 360

    handler.blocksize = 512

    handler.backend = "faster_qwen3_tts"

    handler.queue_in = Queue()

    handler.model = SimpleNamespace(
        model=SimpleNamespace(model=SimpleNamespace(tts_model_type="voice_design")),
        generate_voice_design_streaming=lambda **kwargs: (
            captured.update(kwargs),
            iter([(_audible_stream_chunk(), 16000, {})]),
        )[1],
    )

    monkeypatch.setattr(pipeline_console, "print", lambda *args, **kwargs: None)

    outputs = list(handler.process(TTSInput(text="Hello there.")))

    assert len(outputs) == 1

    assert captured["non_streaming_mode"] is (True if override is None else override)


def test_synthesize_routes_to_custom_voice_without_touching_queue():

    handler = object.__new__(Qwen3TTSHandler)

    handler.backend = "mlx"

    handler.queue_in = Queue()

    handler.ref_audio = None

    handler.ref_spk = None

    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="custom_voice"))

    produced = []

    def _fake_process_custom_voice(text):

        produced.append(text)

        yield np.zeros(512, dtype=np.int16)

    handler._process_custom_voice = _fake_process_custom_voice

    outputs = list(handler.synthesize("Hello there."))

    assert produced == ["Hello there."]

    assert len(outputs) == 1

    assert outputs[0].dtype == np.int16


def test_synthesize_routes_to_voice_clone_when_reference_present():

    handler = object.__new__(Qwen3TTSHandler)

    handler.backend = "mlx"

    handler.queue_in = Queue()

    handler.ref_audio = "TTS/ref_audio.wav"

    handler.ref_spk = None

    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="base"))

    produced = []

    def _fake_process_voice_clone(text):

        produced.append(text)

        yield np.zeros(512, dtype=np.int16)

    handler._process_voice_clone = _fake_process_voice_clone

    outputs = list(handler.synthesize("Hello there."))

    assert produced == ["Hello there."]

    assert len(outputs) == 1


def test_synthesize_defaults_empty_text_to_hello():

    handler = object.__new__(Qwen3TTSHandler)

    handler.backend = "mlx"

    handler.queue_in = Queue()

    handler.ref_audio = None

    handler.ref_spk = None

    handler.model = SimpleNamespace(config=SimpleNamespace(tts_model_type="custom_voice"))

    produced = []

    def _fake_process_custom_voice(text):

        produced.append(text)

        yield np.zeros(512, dtype=np.int16)

    handler._process_custom_voice = _fake_process_custom_voice

    list(handler.synthesize("   "))

    assert produced == ["Hello."]


def _diagnostics_handler() -> Qwen3TTSHandler:

    handler = object.__new__(Qwen3TTSHandler)

    handler.streaming_chunk_size = 4

    handler.max_new_tokens = 1536

    handler.speaker = "Aiden"

    handler.language = "auto"

    handler.instruct = None

    handler.blocksize = 512

    handler.cancel_scope = None

    return handler


def test_short_utterances_get_a_proportional_budget_not_a_28_second_floor():
    """旧下限 360 token = 28.8 秒：33 字的回复一旦漏吐结束标记就会生成 28.75 秒音频。



    那是"回答完了还有 20 秒死寂"的直接原因，所以短句的兜底必须按文本量来，而不是固定

    28.8 秒。

    """

    handler = _diagnostics_handler()

    text = "抱歉哈， 刚才冒了句英文出来，是我的疏忽。 要继续看农业政策的内容吗？"

    budget = handler._estimate_max_new_tokens(text)

    assert budget < 360, "33 字的回复不该被允许生成 28.8 秒音频"

    assert budget / 12.5 > handler._estimate_seconds(text), "预算仍要覆盖估计时长"

    # 极短句只受下限约束，而那个下限本身也要是"几秒"量级。

    assert handler._estimate_max_new_tokens("好的") == qwen3_tts_module.MIN_QWEN3_TTS_UTTERANCE_TOKENS

    assert qwen3_tts_module.MIN_QWEN3_TTS_UTTERANCE_TOKENS / 12.5 < 10.0


def test_the_watchdog_stops_a_runaway_synthesis(caplog):
    """看门狗：生成时长超过"估计 ×1.6 + 1.5s"就停，并留下可诊断的 warning。"""

    handler = _diagnostics_handler()

    text = "好的"

    diagnostics = handler._generation_diagnostics(text, handler._estimate_max_new_tokens(text))

    # 模拟模型停不下来：一直吐听得见的音频块（512 样本 @16k = 32ms/块）

    endless = (_stream_item() for _ in range(10_000))

    with caplog.at_level(logging.WARNING, logger=qwen3_tts_module.__name__):
        produced = list(handler._stream(endless, label="test", **diagnostics))

    seconds = sum(len(chunk) for chunk in produced) / 16000

    assert seconds < 6.0, f"看门狗没有止损：{seconds:.2f}s"

    assert any("watchdog" in record.message for record in caplog.records)

    assert any("never emitted end-of-speech" in record.message for record in caplog.records)


def test_a_normal_synthesis_is_never_flagged(caplog):
    """正常合成（音频短于估计）不能被看门狗或 SUSPECT 标记碰到。"""

    handler = _diagnostics_handler()

    text = "我在听呢，你想聊点什么？"

    diagnostics = handler._generation_diagnostics(text, handler._estimate_max_new_tokens(text))

    # 1.8 秒音频：正好是这类短句的真实时长

    normal = (_stream_item() for _ in range(int(1.8 * 16000 / 512)))

    with caplog.at_level(logging.WARNING, logger=qwen3_tts_module.__name__):
        produced = list(handler._stream(normal, label="test", **diagnostics))

    assert sum(len(chunk) for chunk in produced) / 16000 == pytest.approx(1.8, abs=0.05)

    assert not [record for record in caplog.records if "watchdog" in record.message]

    assert not [record for record in caplog.records if "SUSPECT" in record.message]


def test_the_summary_line_carries_text_length_estimate_and_flag(caplog):
    """旧日志只有耗时和 RTF，28.75s 那次从日志上完全看不出异常。"""

    handler = _diagnostics_handler()

    text = "抱歉哈， 刚才冒了句英文出来，是我的疏忽。 要继续看农业政策的内容吗？"

    diagnostics = handler._generation_diagnostics(text, handler._estimate_max_new_tokens(text))

    runaway = (_stream_item() for _ in range(int(30 * 16000 / 512)))

    with caplog.at_level(logging.INFO, logger=qwen3_tts_module.__name__):
        list(handler._stream(runaway, label="custom_voice_mlx", **diagnostics))

    summary = next(r.message for r in caplog.records if "generated" in r.message)

    assert "text 33 chars" in summary

    assert "estimated" in summary and "budget" in summary

    assert "SUSPECT" in summary

    assert any("never emitted end-of-speech" in r.message for r in caplog.records)


def test_a_synthesis_that_reaches_the_budget_is_flagged(caplog):
    """可靠判据：音频用满预算（实测 99.8–99.9%）＝ 模型没吐结束标记。



    这条判据只在**预算先兜住**时适用（长文本：预算 41.3s 低于看门狗阈值 50.3s；短句相反，

    由看门狗截断）。正常停下来的合成只用到预算的 38–79%，所以几乎不会误报——历史上那 5 次

    28.75s 全都是 28.75/28.80。

    """

    handler = _diagnostics_handler()

    text = "你的知识库里农业政策主要分两大主题。" * 8

    budget = handler._estimate_max_new_tokens(text)

    diagnostics = handler._generation_diagnostics(text, budget)

    assert diagnostics["watchdog_seconds"] > diagnostics["budget_seconds"], "本用例要求预算先兜住"

    # 模型停不下来：把预算整个用满（真实模型就是这样被 max_tokens 截住的）

    frames = int(diagnostics["budget_seconds"] * 16000 / 512)

    runaway = (_stream_item() for _ in range(frames))

    with caplog.at_level(logging.INFO, logger=qwen3_tts_module.__name__):
        list(handler._stream(runaway, label="custom_voice_mlx", **diagnostics))

    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]

    assert any("hit the token budget" in m for m in warnings), warnings

    assert any("never emitted end-of-speech" in m for m in warnings)

    summary = next(r.message for r in caplog.records if "generated" in r.message)

    assert "SUSPECT-budget" in summary
