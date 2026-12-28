"""
Qwen3 TTS Handler

- On Apple Silicon: Uses mlx-audio with MLX-converted Qwen3-TTS models.
- On CUDA/CPU: Uses faster-qwen3-tts for low-latency streaming.
"""

from __future__ import annotations

import logging
import math
import re
import tempfile
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from sys import platform
from threading import Event
from time import perf_counter
from typing import Any, Iterator, Optional, cast

import numpy as np
import torch
from openai.types.realtime.realtime_response_create_params import RealtimeResponseCreateParams
from rich.console import Console

from speech_to_speech.api.openai_realtime.runtime_config import RuntimeConfig
from speech_to_speech.baseHandler import BaseHandler
from speech_to_speech.pipeline.cancel_scope import CancelScope
from speech_to_speech.pipeline.control import SESSION_END, is_control_message
from speech_to_speech.pipeline.events import AssistantOutputEvent
from speech_to_speech.pipeline.handler_types import TTSIn, TTSOut
from speech_to_speech.pipeline.messages import (
    AUDIO_RESPONSE_DONE,
    PIPELINE_END,
    AssistantTextPart,
    EndOfResponse,
    TTSInput,
)
from speech_to_speech.pipeline.speculative_turns import SpeculativeTurnTracker
from speech_to_speech.pipeline.transcript_logging import log_exception
from speech_to_speech.utils.mlx_lock import MLXLockContext
from speech_to_speech.utils.model_registry import canonical_device, get_shared_model

logger = logging.getLogger(__name__)
console = Console()

DEFAULT_MODEL = "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice"
DEFAULT_MLX_MODEL = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-4bit"
DEFAULT_REF_TEXT = "I'm confused why some people have super short timelines, yet at the same time are bullish on scaling up reinforcement learning atop LLMs. If we're actually close to a human-like learner, then this whole approach of training on verifiable outcomes."
DEFAULT_FASTER_STREAMING_CHUNK_SIZE = 8
DEFAULT_MLX_STREAMING_CHUNK_SIZE = 4
DEFAULT_QWEN3_TTS_MAX_NEW_TOKENS = 1536
#: 短句的兜底预算（codec token）。**旧值是 360（= 28.8 秒）**，它是 2026-09-13 那次
#: "回答完了还有 20 秒死寂"的放大器：模型偶尔漏掉结束标记时会一直解码到预算用光，多出来的
#: 全是听不见的填充。实测 33 字的回复生成出 28.75 秒音频，用户只听到回复本身。
#: 90 token ≈ 7.2 秒，仍高于任何短句的真实语速（中文实测 ~4.3 字/秒 → 7.2 秒 ≈ 31 字），
#: 但把一次漏标的代价从 21 秒压到几秒。长句不受影响（估计值本来就高于这个下限）。
MIN_QWEN3_TTS_UTTERANCE_TOKENS = 90
#: 看门狗：生成时长超过"估计 × 1.6 + 1.5 秒"就停掉这一次合成。
#: 正常合成的音频总是低于估计值（实测比值 0.71–1.34），所以 1.6 倍不会误杀；一旦模型跑飞
#: 就立刻止损并留下一条可诊断的 warning，而不是等预算用光。
QWEN3_TTS_WATCHDOG_FACTOR = 1.6
QWEN3_TTS_WATCHDOG_SLACK_S = 1.5
#: "模型没吐结束标记、一直解码到预算上限"的判据：音频达到预算的 95% 以上。
#: 2026-09-13 实测：三次命中上限的合成都落在 99.8–99.9%（6.03s→watchdog 截断、17.56/17.60、
#: 41.23/41.28），而正常停下来的合成只用到预算的 38–79%。历史上那 5 次 28.75s 也都是
#: 28.75/28.80 = 99.8%。这条判据比"音频/估计"更可靠（正常合成也会到 1.35–1.39 倍）。
QWEN3_TTS_BUDGET_EXHAUSTED_FRACTION = 0.95
VALID_MLX_QUANTIZATION_SUFFIXES = ("bf16", "4bit", "6bit", "8bit")
VALID_GGML_QUANTIZATIONS = ("BF16", "Q8_0", "Q4_K_M", "F32")
VALID_FASTER_BACKENDS = ("ggml", "torch")
MLX_STREAMING_TOKENS_PER_SECOND = 12.5
PIPELINE_SR = 16000
ESTIMATED_QWEN3_WORDS_PER_SECOND = 2.6
ESTIMATED_QWEN3_CHARS_PER_SECOND = 14.0
ESTIMATED_QWEN3_CJK_CHARS_PER_SECOND = 5.5
QWEN3_TOKEN_SAFETY_MARGIN = 1.35
QWEN3_BASE_PROMPT_SECONDS = 1.0
QWEN3_PUNCTUATION_PAUSE_SECONDS = 0.5
CJK_CHARACTER_PATTERN = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
    r"\U00020000-\U0002fa1f]"
)
QWEN3_LANGUAGE_ALIASES = {
    "zh": "chinese",
    "zh-cn": "chinese",
    "zh-hans": "chinese",
    "zh-hant": "chinese",
    "cmn": "chinese",
    "en": "english",
    "en-us": "english",
    "en-gb": "english",
    "ja": "japanese",
    "jp": "japanese",
    "ko": "korean",
    "kr": "korean",
    "de": "german",
    "fr": "french",
    "ru": "russian",
    "pt": "portuguese",
    "pt-br": "portuguese",
    "pt-pt": "portuguese",
    "es": "spanish",
    "it": "italian",
}


class Qwen3TTSHandler(BaseHandler[TTSIn, TTSOut]):
    """
    Handles Text-to-Speech using Qwen3-TTS.

    Backend selection:
      - Apple Silicon (Darwin): mlx-audio
      - Other platforms: faster-qwen3-tts

    Supports three generation modes depending on the loaded model:
      - Voice cloning (raw ref_audio or cached GGML ref_spk/ref_rvq)
      - Custom voice (preset speakers)
      - Voice design (instruct prompt)
    """

    def setup(
        self,
        should_listen: Event,
        model_name: str = DEFAULT_MODEL,
        device: str = "cuda",
        dtype: str | torch.dtype = "auto",
        attn_implementation: str = "eager",
        backend: str = "ggml",
        ggml_quantization: str = "BF16",
        gguf_talker_path: str | Path | None = None,
        gguf_codec_path: str | Path | None = None,
        ref_cache_dir: str | Path | None = None,
        ref_audio: str | Path | None = None,
        ref_spk: str | Path | None = None,
        ref_rvq: str | Path | None = None,
        ref_text: str = DEFAULT_REF_TEXT,
        language: str = "auto",
        speaker: Optional[str] = "Aiden",
        instruct: Optional[str] = None,
        xvec_only: bool = False,
        parity_mode: bool = False,
        non_streaming_mode: bool | None = None,
        mlx_quantization: Optional[str] = None,
        mlx_prefer_local: bool = True,
        mlx_local_files_only: bool = False,
        streaming_chunk_size: int | None = None,
        max_new_tokens: int = DEFAULT_QWEN3_TTS_MAX_NEW_TOKENS,
        blocksize: int = 512,
        gen_kwargs: dict[str, Any] | None = None,
        cancel_scope: CancelScope | None = None,
        speculative_turns: SpeculativeTurnTracker | None = None,
    ) -> None:
        self.cancel_scope = cancel_scope
        self.speculative_turns = speculative_turns
        self.should_listen = should_listen
        self.requested_device = device
        self.ref_audio = ref_audio
        self.ref_spk = self._normalize_optional_path(ref_spk)
        self.ref_rvq = self._normalize_optional_path(ref_rvq)
        self.ref_text = ref_text
        self.language = self._normalize_language(language)
        self.speaker = speaker
        self.instruct = instruct
        self.xvec_only = xvec_only
        self.parity_mode = parity_mode
        self.non_streaming_mode = non_streaming_mode
        self.faster_backend = self._normalize_faster_backend(backend)
        self.ggml_quantization = self._normalize_ggml_quantization(ggml_quantization)
        self.gguf_talker_path = self._normalize_optional_path(gguf_talker_path)
        self.gguf_codec_path = self._normalize_optional_path(gguf_codec_path)
        self.ref_cache_dir = self._normalize_optional_path(ref_cache_dir)
        self.mlx_quantization = self._normalize_mlx_quantization(mlx_quantization)
        self.mlx_prefer_local = bool(mlx_prefer_local)
        self.mlx_local_files_only = bool(mlx_local_files_only)
        self.max_new_tokens = max_new_tokens
        self.blocksize = blocksize
        self.dtype: torch.dtype | None | str = None
        self.gen_kwargs = gen_kwargs or {}
        self._mlx_ref_audio_cache: dict[str, Any] = {}
        self._mlx_temp_ref_audio_files: set[str] = set()

        self.backend = "mlx" if platform == "darwin" else "faster_qwen3_tts"
        self.streaming_chunk_size = self._resolve_streaming_chunk_size(streaming_chunk_size)
        self._validate_ggml_options()

        if self.backend == "mlx":
            self.device = "mps"
            self.model_name = self._resolve_mlx_model_name(model_name)
            logger.info(f"Loading Qwen3-TTS model: {self.model_name} via mlx-audio on Apple Silicon")
            if self.non_streaming_mode is True:
                logger.info(
                    "Qwen3-TTS mlx non-streaming decode enabled (non_streaming_mode=True): "
                    "correct but time-to-first-audio equals full synthesis time."
                )
            else:
                logger.info(
                    "Qwen3-TTS mlx streaming decode enabled (non_streaming_mode=%s).",
                    self.non_streaming_mode,
                )
            model_quantization = self._model_name_quantization_suffix(self.model_name)
            if model_quantization and model_quantization != "bf16":
                logger.info(
                    "Using MLX quantized Qwen3-TTS variant: %s",
                    model_quantization,
                )
            self._setup_mlx(self.model_name)
        else:
            self.device = device
            self.model_name = model_name
            logger.info(
                "Loading Qwen3-TTS model: %s via faster-qwen3-tts (%s backend)",
                self.model_name,
                self.faster_backend,
            )
            self._setup_faster(
                model_name=self.model_name,
                dtype=dtype,
                attn_implementation=attn_implementation,
                backend=self.faster_backend,
            )

        logger.info(
            "Using Qwen3-TTS streaming chunk size %d (~%.0fms audio per chunk) on %s",
            self.streaming_chunk_size,
            self.streaming_chunk_size / MLX_STREAMING_TOKENS_PER_SECOND * 1000,
            self.backend,
        )

        self._initial_speaker = self.speaker
        self._initial_ref_audio = self.ref_audio
        self._initial_ref_spk = self.ref_spk
        self._initial_ref_rvq = self.ref_rvq

        self.warmup()

    def _setup_faster(self, model_name: str, dtype: Any, attn_implementation: str, backend: str) -> None:
        try:
            import torch
        except ImportError as e:
            raise ImportError("torch is required. Install with: pip install torch") from e

        if dtype == "auto":
            self.dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
        elif isinstance(dtype, str):
            self.dtype = getattr(torch, dtype)
        else:
            self.dtype = dtype

        try:
            from faster_qwen3_tts import FasterQwen3TTS
        except ImportError as e:
            raise ImportError(
                "faster-qwen3-tts is required for Qwen3 TTS on non-macOS platforms. "
                "Install with: pip install 'faster-qwen3-tts[ggml]'"
            ) from e

        load_kwargs: dict[str, Any] = {
            "device": self.device,
            "dtype": self.dtype,
            "attn_implementation": attn_implementation,
            "backend": backend,
        }
        if backend == "ggml":
            load_kwargs.update(
                quant=self.ggml_quantization,
                gguf_talker_path=self.gguf_talker_path,
                gguf_codec_path=self.gguf_codec_path,
                qwentts_ref_cache_dir=self.ref_cache_dir,
            )

        key = (
            "tts",
            "qwen3",
            model_name,
            canonical_device(self.device),
            self.faster_backend,
            self.ggml_quantization,
            str(self.dtype),
            backend,
        )
        self._shared = get_shared_model(key, lambda: FasterQwen3TTS.from_pretrained(model_name, **load_kwargs))
        self.model = self._shared.load()
        logger.info("Qwen3-TTS model loaded")

    @staticmethod
    def _resolve_local_snapshot(model_id: str) -> Path | None:
        """Return a complete Hugging Face cache snapshot for *model_id*, if one exists.

        ``mlx_audio.tts.utils.load_model`` resolves a repo id through
        ``snapshot_download``, which always asks the Hub to resolve the revision even
        when every file is already cached. On a slow or blocked Hub connection that
        lookup makes startup wait on network timeouts, so we resolve the local
        snapshot ourselves and hand mlx-audio a filesystem path instead.
        """
        repo_id = str(model_id).strip()
        if not repo_id or "/" not in repo_id or Path(repo_id).expanduser().exists():
            return None

        from huggingface_hub import constants as hf_constants
        from huggingface_hub import try_to_load_from_cache

        candidates: list[Path] = []
        cached_config = try_to_load_from_cache(repo_id, "config.json")
        if isinstance(cached_config, (str, Path)):
            candidates.append(Path(cached_config).parent)

        snapshots_dir = Path(hf_constants.HF_HUB_CACHE) / f"models--{repo_id.replace('/', '--')}" / "snapshots"
        if snapshots_dir.is_dir():
            candidates.extend(path for path in sorted(snapshots_dir.iterdir()) if path.is_dir())

        for snapshot_path in candidates:
            if not (snapshot_path / "config.json").is_file():
                continue
            if not list(snapshot_path.glob("*.safetensors")) and not list(snapshot_path.glob("*.npz")):
                continue
            return snapshot_path
        return None

    def _setup_mlx(self, model_name: str) -> None:
        setup_started_at = perf_counter()
        try:
            from mlx_audio.tts.utils import load_model
        except ImportError as e:
            message = str(e)
            if any(
                dep in message
                for dep in (
                    "misaki",
                    "spacy",
                    "phonemizer",
                    "espeakng_loader",
                )
            ):
                raise ImportError(
                    "Qwen3-TTS on Apple Silicon requires mlx-audio and its TTS dependencies. "
                    f"Missing dependency: {message}. "
                    "Install with: pip install mlx-audio misaki spacy phonemizer-fork espeakng-loader"
                ) from e
            raise ImportError(
                "mlx-audio is required for Qwen3 TTS on Apple Silicon. Install with: pip install mlx-audio"
            ) from e

        cached_snapshot = self._resolve_local_snapshot(model_name)
        offline = self.mlx_local_files_only
        if cached_snapshot is not None and (self.mlx_prefer_local or offline):
            source = "local-cache"
            load_source: Any = cached_snapshot
        else:
            if offline:
                raise RuntimeError(
                    f"Qwen3-TTS MLX model {model_name!r} is not present in the local Hugging Face cache "
                    f"(offline mode enabled). Pre-download it first."
                )
            source = "local-cache-miss" if cached_snapshot is None else "hub"
            load_source = model_name

        key = ("tts", "qwen3", model_name, canonical_device("mps"), "mlx", self.mlx_quantization, str(load_source))
        self._shared = get_shared_model(key, lambda: load_model(load_source))
        load_started_at = perf_counter()
        self.model = self._shared.load()
        load_seconds = perf_counter() - load_started_at
        logger.info("MLX Audio Qwen3-TTS model loaded")
        logger.info(
            "Qwen3-TTS mlx load: source=%s load=%.2fs setup=%.2fs cache=%s",
            source,
            load_seconds,
            perf_counter() - setup_started_at,
            f"hit({cached_snapshot})" if cached_snapshot is not None else "miss",
        )

    def _normalize_faster_backend(self, backend: Any) -> str:
        value = str(backend or "ggml").strip().lower()
        if value not in VALID_FASTER_BACKENDS:
            raise ValueError(
                f"Unsupported qwen3_tts_backend value {backend!r}. Supported values: {', '.join(VALID_FASTER_BACKENDS)}"
            )
        return value

    def _normalize_ggml_quantization(self, quantization: Any) -> str:
        value = str(quantization or "BF16").strip().upper()
        if value not in VALID_GGML_QUANTIZATIONS:
            raise ValueError(
                "Unsupported qwen3_tts_ggml_quantization value "
                f"{quantization!r}. Supported values: {', '.join(VALID_GGML_QUANTIZATIONS)}"
            )
        return value

    def _normalize_optional_path(self, value: Any) -> Path | None:
        if value is None or not str(value).strip():
            return None
        return Path(value).expanduser().resolve()

    def _validate_ggml_options(self) -> None:
        has_talker = self.gguf_talker_path is not None
        has_codec = self.gguf_codec_path is not None
        if has_talker != has_codec:
            raise ValueError("qwen3_tts_gguf_talker_path and qwen3_tts_gguf_codec_path must be provided together.")

        has_cached_reference = self.ref_spk is not None or self.ref_rvq is not None
        if self.ref_audio is not None and has_cached_reference:
            raise ValueError(
                "qwen3_tts_ref_audio is mutually exclusive with cached qwen3_tts_ref_spk/qwen3_tts_ref_rvq references."
            )
        if self.ref_rvq is not None and self.ref_spk is None:
            raise ValueError("qwen3_tts_ref_rvq requires qwen3_tts_ref_spk.")
        if self.ref_rvq is not None and not self.ref_text:
            raise ValueError("qwen3_tts_ref_text is required when qwen3_tts_ref_rvq is provided.")
        if self.ref_rvq is not None and self.xvec_only:
            raise ValueError("qwen3_tts_ref_rvq requires qwen3_tts_xvec_only=False.")

        explicit_ggml_loading_option = (
            has_talker or self.ref_cache_dir is not None or has_cached_reference or self.ggml_quantization != "BF16"
        )
        if self.backend == "mlx" and explicit_ggml_loading_option:
            raise ValueError("GGML model and cached-reference options are unavailable with the mlx-audio backend.")
        if self.backend == "faster_qwen3_tts" and self.faster_backend != "ggml" and explicit_ggml_loading_option:
            raise ValueError("GGML model and cached qwentts.cpp references require backend='ggml'.")

        for label, path in (
            ("qwen3_tts_gguf_talker_path", self.gguf_talker_path),
            ("qwen3_tts_gguf_codec_path", self.gguf_codec_path),
            ("qwen3_tts_ref_spk", self.ref_spk),
            ("qwen3_tts_ref_rvq", self.ref_rvq),
        ):
            if path is not None and not path.is_file():
                raise FileNotFoundError(f"{label} does not point to a readable file: {path}")

    def _normalize_mlx_quantization(self, mlx_quantization: Any) -> Optional[str]:
        if mlx_quantization is None:
            return None

        value = str(mlx_quantization).strip().lower()
        if value in ("", "none", "default"):
            return None
        if value not in VALID_MLX_QUANTIZATION_SUFFIXES:
            raise ValueError(
                "Unsupported qwen3_tts_mlx_quantization value "
                f"{mlx_quantization!r}. Supported values: {', '.join(VALID_MLX_QUANTIZATION_SUFFIXES)}"
            )
        return value

    def _apply_mlx_quantization_suffix(self, model_name: str) -> str:
        if self.mlx_quantization is None:
            return model_name

        desired_suffix = f"-{self.mlx_quantization}"
        for suffix in VALID_MLX_QUANTIZATION_SUFFIXES:
            current_suffix = f"-{suffix}"
            if model_name.endswith(current_suffix):
                return model_name[: -len(current_suffix)] + desired_suffix

        return f"{model_name}{desired_suffix}"

    def _model_name_quantization_suffix(self, model_name: str) -> Optional[str]:
        if not model_name:
            return None

        for suffix in VALID_MLX_QUANTIZATION_SUFFIXES:
            if model_name.endswith(f"-{suffix}"):
                return suffix

        return None

    def _resolve_mlx_model_name(self, model_name: str) -> str:
        if not model_name:
            return self._apply_mlx_quantization_suffix(DEFAULT_MLX_MODEL)
        if model_name.startswith("mlx-community/"):
            if self.mlx_quantization is None and self._model_name_quantization_suffix(model_name) is None:
                return f"{model_name}-4bit"
            return self._apply_mlx_quantization_suffix(model_name)
        if model_name.startswith("Qwen/"):
            mapped = model_name.replace("Qwen/", "mlx-community/", 1)
            if self._model_name_quantization_suffix(mapped) is None:
                if self.mlx_quantization is None:
                    return f"{mapped}-4bit"
                mapped = f"{mapped}-bf16"
            return self._apply_mlx_quantization_suffix(mapped)
        return model_name

    def _resolve_streaming_chunk_size(self, streaming_chunk_size: int | None) -> int:
        if streaming_chunk_size is not None:
            return max(1, int(streaming_chunk_size))
        if self.backend == "mlx":
            return DEFAULT_MLX_STREAMING_CHUNK_SIZE
        return DEFAULT_FASTER_STREAMING_CHUNK_SIZE

    def _normalize_language(self, language: str | None) -> str:
        if language is None:
            return "auto"
        normalized = str(language).strip().replace("_", "-").lower()
        if not normalized:
            return "auto"
        return QWEN3_LANGUAGE_ALIASES.get(normalized, normalized)

    def _infer_model_type_from_name(self) -> str:
        gguf_talker_path = getattr(self, "gguf_talker_path", None)
        gguf_talker_name = Path(gguf_talker_path).name if gguf_talker_path is not None else None
        names = [gguf_talker_name, self.model_name]
        for value in names:
            name = str(value or "").lower()
            if "voicedesign" in name:
                return "voice_design"
            if "customvoice" in name:
                return "custom_voice"
            if "base" in name:
                return "base"
        return "base"

    def _resolve_audio_path(self, audio: Any) -> Path | None:
        if not isinstance(audio, (str, Path)) or not audio:
            return None

        candidate = Path(audio).expanduser()
        repo_root = Path(__file__).resolve().parents[1]
        search_paths = []

        if candidate.is_absolute():
            search_paths.append(candidate)
        else:
            search_paths.append(Path.cwd() / candidate)
            search_paths.append(repo_root / candidate)

        seen = set()
        for path in search_paths:
            normalized = str(path)
            if normalized in seen:
                continue
            seen.add(normalized)
            if path.exists():
                return path.resolve()

        return None

    def _has_voice_clone_reference(self) -> bool:
        return bool(self.ref_audio or getattr(self, "ref_spk", None))

    def _clear_cached_voice_reference(self) -> None:
        self.ref_spk = None
        self.ref_rvq = None

    def _prepare_mlx_ref_audio(self, ref_audio: Any) -> Any:
        if self.backend != "mlx" or ref_audio is None:
            return ref_audio

        if not isinstance(ref_audio, (str, Path)):
            return ref_audio

        resolved_path = self._resolve_audio_path(ref_audio)
        if resolved_path is None:
            raise FileNotFoundError(
                "Qwen3-TTS on Apple Silicon requires qwen3_tts_ref_audio to point to "
                f"a readable audio file. Got: {ref_audio!r}"
            )

        cache_key = str(resolved_path)
        cached_path = self._mlx_ref_audio_cache.get(cache_key)
        if cached_path and Path(cached_path).exists():
            return cached_path

        try:
            import soundfile as sf
            from scipy.signal import resample_poly

            waveform, sample_rate = sf.read(str(resolved_path), always_2d=False, dtype="float32")
            waveform = np.asarray(waveform, dtype=np.float32)
            if waveform.ndim > 1:
                waveform = waveform.mean(axis=1)
            target_sample_rate = getattr(self.model, "sample_rate", 24000)
            if sample_rate != target_sample_rate:
                gcd = np.gcd(int(sample_rate), int(target_sample_rate))
                waveform = resample_poly(
                    waveform,
                    up=int(target_sample_rate) // gcd,
                    down=int(sample_rate) // gcd,
                )
                sample_rate = target_sample_rate

            with tempfile.NamedTemporaryFile(
                prefix="qwen3_ref_",
                suffix=".wav",
                delete=False,
            ) as temp_file:
                normalized_path = temp_file.name

            sf.write(
                normalized_path,
                waveform,
                sample_rate,
                format="WAV",
                subtype="PCM_16",
            )
        except Exception as e:
            raise RuntimeError(f"Failed to normalize Qwen3-TTS reference audio {resolved_path}: {e}") from e

        self._mlx_ref_audio_cache[cache_key] = normalized_path
        self._mlx_temp_ref_audio_files.add(normalized_path)
        return normalized_path

    def _apply_session_voice_override(
        self,
        model_type: str,
        runtime_config: RuntimeConfig | None = None,
        response: RealtimeResponseCreateParams | None = None,
    ) -> None:
        session_voice: Optional[str] = None
        if response and response.audio and response.audio.output:
            resp_voice = response.audio.output.voice
            session_voice = str(resp_voice) if resp_voice else None
        if not session_voice and runtime_config is not None:
            audio = runtime_config.session.audio
            output = audio.output if audio is not None else None
            sess_voice = output.voice if output is not None else None
            session_voice = str(sess_voice) if sess_voice else None
        if not session_voice:
            return

        if model_type == "custom_voice":
            supported_speakers = self._supported_speakers()
            if supported_speakers is not None:
                speakers_by_lower = {speaker.lower(): speaker for speaker in supported_speakers}
                speaker = speakers_by_lower.get(session_voice.lower())
                if speaker is None:
                    supported_text = ", ".join(sorted(supported_speakers, key=str.lower)) or "unknown"
                    logger.warning(
                        "Ignoring Qwen3-TTS session voice override %r because it is not a supported "
                        "CustomVoice speaker. Supported speakers: %s",
                        session_voice,
                        supported_text,
                    )
                    return
                session_voice = speaker

            self.speaker = session_voice
            self.ref_audio = None
            self._clear_cached_voice_reference()
            return

        if self._resolve_audio_path(session_voice) is not None:
            self.ref_audio = session_voice
            self._clear_cached_voice_reference()
            return

        logger.warning(
            "Ignoring Qwen3-TTS session voice override because it is not an audio file path: %r",
            session_voice,
        )

    def warmup(self) -> None:
        logger.info(f"Warming up {self.__class__.__name__}")

        if self.backend == "faster_qwen3_tts":
            if self.parity_mode:
                logger.info("Qwen3-TTS parity mode enabled: skipping backend warmup")
            else:
                try:
                    self.model.warmup(prefill_len=100)
                except Exception as e:
                    logger.warning("Qwen3-TTS backend warmup failed: %s", e)

        try:
            for _ in self._warmup_process("Hello, this is a warmup."):
                pass
            logger.info(f"{self.__class__.__name__} warmed up")
        except Exception as e:
            logger.warning(f"Warmup generation failed: {e}")

    def _model_type(self) -> str:
        if self.backend == "mlx":
            config = getattr(self.model, "config", None)
            return getattr(config, "tts_model_type", None) or self._infer_model_type_from_name()

        inner = getattr(getattr(self.model, "model", None), "model", None)
        return getattr(inner, "tts_model_type", None) or self._infer_model_type_from_name()

    def _supported_speakers(self) -> list[str] | None:
        for candidate in (
            self.model,
            getattr(self.model, "model", None),
            getattr(getattr(self.model, "model", None), "model", None),
        ):
            get_speakers = getattr(candidate, "get_supported_speakers", None)
            if callable(get_speakers):
                speakers = get_speakers()
                if speakers is None:
                    return None
                return [str(speaker) for speaker in speakers if speaker]
        return None

    def _resolve_speaker(self) -> Optional[str]:
        if self.speaker:
            return self.speaker

        for candidate in (
            self.model,
            getattr(getattr(self.model, "model", None), "model", None),
        ):
            get_speakers = getattr(candidate, "get_supported_speakers", None)
            if callable(get_speakers):
                speakers = list(get_speakers() or [])
                if speakers:
                    return speakers[0]

        return None

    def _to_int16(self, audio: np.ndarray) -> np.ndarray:
        return np.clip(audio * 32768, -32768, 32767).astype(np.int16)

    def _estimate_seconds(self, text: Optional[str]) -> float:
        """这句话按语速估算要说多久（秒）。空文本返回 0。"""
        text = (text or "").strip()
        if not text:
            return 0.0
        word_count = len(re.findall(r"\w+", text, flags=re.UNICODE))
        char_count = len(re.sub(r"\s+", "", text))
        cjk_char_count = len(CJK_CHARACTER_PATTERN.findall(text))
        word_seconds = word_count / ESTIMATED_QWEN3_WORDS_PER_SECOND if word_count else 0.0
        char_seconds = char_count / ESTIMATED_QWEN3_CHARS_PER_SECOND if char_count else 0.0
        cjk_seconds = cjk_char_count / ESTIMATED_QWEN3_CJK_CHARS_PER_SECOND if cjk_char_count else 0.0
        punctuation_count = sum(unicodedata.category(ch).startswith("P") for ch in text)
        return (
            max(word_seconds, char_seconds, cjk_seconds)
            + punctuation_count * QWEN3_PUNCTUATION_PAUSE_SECONDS
            + QWEN3_BASE_PROMPT_SECONDS
        )

    def _generation_diagnostics(self, text: Optional[str], max_new_tokens: int) -> dict[str, Any]:
        """这次合成的文本量 / 预算 / 看门狗阈值（日志与看门狗共用同一份判断）。

        日志里带上它们是因为旧日志只有耗时和 RTF，根本看不出异常：28.75s 那次从日志上
        完全正常，而回答只有 33 个字。顺带把 speaker / lang 记进去——失控成簇出现，说明
        很可能是某个会持续下去的状态（说话人、语言判定）被弄坏了，得在事发那一刻留证。
        """
        cleaned = (text or "").strip()
        chars = len(re.sub(r"\s+", "", cleaned))
        estimated = self._estimate_seconds(cleaned)
        return {
            "note": (f"; text {chars} chars, estimated {estimated:.1f}s, budget {max_new_tokens} tok"),
            "estimated_seconds": estimated,
            "watchdog_seconds": estimated * QWEN3_TTS_WATCHDOG_FACTOR + QWEN3_TTS_WATCHDOG_SLACK_S,
            "budget_tokens": max_new_tokens,
            "budget_seconds": max_new_tokens / MLX_STREAMING_TOKENS_PER_SECOND,
        }

    def _estimate_max_new_tokens(self, text: Optional[str]) -> int:
        text = (text or "").strip()
        chunk_size = max(1, int(getattr(self, "streaming_chunk_size", 1)))
        configured_cap = max(1, int(getattr(self, "max_new_tokens", DEFAULT_QWEN3_TTS_MAX_NEW_TOKENS)))

        if not text:
            return min(configured_cap, MIN_QWEN3_TTS_UTTERANCE_TOKENS)

        estimated_tokens = math.ceil(
            self._estimate_seconds(text) * MLX_STREAMING_TOKENS_PER_SECOND * QWEN3_TOKEN_SAFETY_MARGIN
        )
        aligned_tokens = max(
            chunk_size,
            math.ceil(estimated_tokens / chunk_size) * chunk_size,
        )
        requested_tokens = max(MIN_QWEN3_TTS_UTTERANCE_TOKENS, aligned_tokens)
        resolved_tokens = min(configured_cap, requested_tokens)

        if resolved_tokens < requested_tokens:
            logger.warning(
                "Qwen3-TTS estimated %d codec tokens for a %d-character utterance, "
                "but max_new_tokens is capped at %d; output may still truncate.",
                requested_tokens,
                len(text),
                configured_cap,
            )

        logger.debug(
            "Qwen3-TTS using max_new_tokens=%d for a %d-character utterance (estimated %.1fs)",
            resolved_tokens,
            len(text),
            self._estimate_seconds(text),
        )
        return resolved_tokens

    def _warmup_process(self, llm_sentence: str) -> Iterator[bytes | np.ndarray]:
        model_type = self._model_type()
        if self._has_voice_clone_reference():
            yield from self._process_voice_clone(llm_sentence)
        elif model_type == "custom_voice":
            yield from self._process_custom_voice(llm_sentence)
        elif model_type == "voice_design":
            yield from self._process_voice_design(llm_sentence)
        else:
            raise ValueError(
                "Qwen3-TTS Base model requires a voice-clone reference. "
                "Provide qwen3_tts_ref_audio or qwen3_tts_ref_spk, or use a CustomVoice/VoiceDesign model."
            )

    def _resample_to_pipeline_sr(self, audio: np.ndarray, sr: int) -> np.ndarray:
        if sr == PIPELINE_SR:
            return audio
        from scipy.signal import resample_poly

        gcd = np.gcd(PIPELINE_SR, sr)
        return resample_poly(audio, up=PIPELINE_SR // gcd, down=sr // gcd)

    def _prepare_audio_chunk(self, item: Any) -> tuple[np.ndarray | None, int | None]:
        if isinstance(item, tuple):
            audio_chunk, sr, _timing = item
            return np.asarray(audio_chunk, dtype=np.float32), sr

        audio = getattr(item, "audio", None)
        if audio is None:
            return None, None

        audio_chunk = np.asarray(audio, dtype=np.float32).squeeze()
        sr = getattr(item, "sample_rate", None) or PIPELINE_SR
        return audio_chunk, sr

    def _stream(
        self,
        gen: Any,
        label: str,
        *,
        note: str = "",
        estimated_seconds: float | None = None,
        watchdog_seconds: float | None = None,
        budget_tokens: int | None = None,
        budget_seconds: float | None = None,
    ) -> Iterator[bytes | np.ndarray]:
        """Common streaming loop: log TTFA and RTF, yield int16 chunks.

        ``watchdog_seconds`` 是"这次合成跑飞了"的上限。正常合成的音频时长总是低于估计值
        （实测比值 0.71–1.34），所以超过"估计 × 1.6 + 1.5 秒"只可能是模型漏掉了结束标记、
        在往预算上限空转——多出来的全是听不见的填充。这时停掉这一次合成并留一条 warning：
        2026-09-13 实测 33 字的回复生成了 28.75 秒音频，用户只听到回答本身，剩下的时间
        里 MLX 锁和播放通道一直被占着。

        ``budget_seconds`` 用来识别**预算先兜住**的那种跑飞（看门狗阈值高于预算时）：
        音频用满预算就说明模型同样没吐结束标记，只是被上限截住了。
        """
        cancel_gen = self.cancel_scope.generation if self.cancel_scope else None
        start = perf_counter()
        total_samples = 0
        first_chunk = True
        found_speech = False
        leftover = np.array([], dtype=np.int16)

        for item in gen:
            if cancel_gen is not None and self.cancel_scope is not None and self.cancel_scope.is_stale(cancel_gen):
                logger.info("TTS generation cancelled (interruption)")
                return

            audio_chunk, sr = self._prepare_audio_chunk(item)
            if audio_chunk is None or sr is None or audio_chunk.size == 0:
                continue

            if first_chunk:
                logger.info(f"Qwen3-TTS TTFA: {perf_counter() - start:.2f}s ({label})")
                first_chunk = False

            audio_chunk = self._resample_to_pipeline_sr(audio_chunk, sr)
            audio_chunk = self._to_int16(audio_chunk)

            # Trim the initial silent ramp-up, but keep enough preroll to avoid
            # shaving soft initial phonemes at the start of the utterance.
            if not found_speech:
                threshold = int(32768 * 0.01)
                above = np.abs(audio_chunk) > threshold
                if not np.any(above):
                    continue
                start_idx = max(0, int(np.argmax(above)) - int(PIPELINE_SR * 0.040))
                audio_chunk = audio_chunk[start_idx:]
                found_speech = True

            audio_chunk = np.concatenate([leftover, audio_chunk])

            n = (len(audio_chunk) // self.blocksize) * self.blocksize
            for i in range(0, n, self.blocksize):
                yield audio_chunk[i : i + self.blocksize]
                total_samples += self.blocksize
            leftover = audio_chunk[n:]

            if watchdog_seconds is not None and total_samples / PIPELINE_SR > watchdog_seconds:
                logger.warning(
                    "Qwen3-TTS watchdog: stopped this synthesis at %.2fs "
                    "(estimated %.2fs%s) — the model never emitted end-of-speech, so the rest "
                    "would have been inaudible padding",
                    total_samples / PIPELINE_SR,
                    estimated_seconds if estimated_seconds is not None else float("nan"),
                    note,
                )
                break

        if len(leftover) > 0:
            chunk = np.pad(leftover, (0, self.blocksize - len(leftover)))
            yield chunk
            total_samples += len(leftover)

        generation_time = perf_counter() - start
        audio_duration = total_samples / PIPELINE_SR
        rtf = audio_duration / generation_time if generation_time > 0 else 0
        # 判据一（可靠）：用满预算 —— 模型没吐结束标记，被上限截住了。实测命中的合成落在
        # 预算的 99.8–99.9%，而正常停下来的只用到 38–79%；历史上那 5 次 28.75s 也全是
        # 28.75/28.80。这比"音频/估计"可靠得多（正常合成也会到 1.35–1.39 倍）。
        exhausted = (
            budget_seconds is not None
            and budget_seconds > 0
            and audio_duration >= budget_seconds * QWEN3_TTS_BUDGET_EXHAUSTED_FRACTION
        )
        # 判据二（兜底）：看门狗没触发但音频明显超出估计，说明同样没停下来。
        suspect_ratio = (
            estimated_seconds is not None and estimated_seconds > 0 and audio_duration > estimated_seconds * 2.0
        )
        if exhausted:
            logger.warning(
                "Qwen3-TTS hit the token budget (%s tok = %.2fs) after %.2fs of audio for an "
                "estimated %.2fs%s — the model never emitted end-of-speech, so the tail is "
                "inaudible padding and the reply was cut at the cap",
                budget_tokens,
                budget_seconds,
                audio_duration,
                estimated_seconds if estimated_seconds is not None else float("nan"),
                note,
            )
        elif suspect_ratio:
            logger.warning(
                "Qwen3-TTS produced %.2fs of audio for an estimated %.2fs%s — the model most "
                "likely never emitted end-of-speech, so the tail is inaudible padding",
                audio_duration,
                estimated_seconds,
                note,
            )
        flag = " SUSPECT-budget" if exhausted else (" SUSPECT-no-eos" if suspect_ratio else "")
        logger.info(
            f"Qwen3-TTS generated {audio_duration:.2f}s audio in {generation_time:.2f}s "
            f"(RTF: {rtf:.2f}, {label}{note}{flag})"
        )

    def _coalesce_pending_tts_input(self, current_input: TTSInput) -> tuple[str, Optional[str]]:
        """Combine already-queued text chunks before the next TTS synthesis call."""
        if not hasattr(self.queue_in, "mutex") or not hasattr(self.queue_in, "queue"):
            return current_input.text, current_input.language_code

        text = current_input.text
        language_code = current_input.language_code

        parts = [text.strip()] if text and text.strip() else []
        text_events: list[AssistantOutputEvent] = []

        def same_response(item: TTSInput | AssistantOutputEvent) -> bool:
            return (
                item.turn_id == current_input.turn_id
                and item.turn_revision == current_input.turn_revision
                and item.cancel_generation == current_input.cancel_generation
                and item.response_key == current_input.response_key
            )

        with self.queue_in.mutex:
            while self.queue_in.queue:
                next_item = self.queue_in.queue[0]
                if is_control_message(next_item, SESSION_END.kind):
                    break
                if isinstance(next_item, bytes) and next_item == PIPELINE_END:
                    break
                if isinstance(next_item, EndOfResponse):
                    break
                if isinstance(next_item, AssistantOutputEvent):
                    if not same_response(next_item) or any(
                        not isinstance(part, AssistantTextPart) for part in next_item.parts
                    ):
                        break
                    text_events.append(self.queue_in.queue.popleft())
                    continue
                if not isinstance(next_item, TTSInput):
                    break
                if not same_response(next_item):
                    break
                if (
                    language_code is not None
                    and next_item.language_code is not None
                    and next_item.language_code != language_code
                ):
                    break

                self.queue_in.queue.popleft()
                if next_item.text.strip():
                    parts.append(next_item.text.strip())
                if language_code is None:
                    language_code = next_item.language_code

        # These events preceded the inputs absorbed above. Forward them before
        # synthesis so protocol ordering remains text -> audio while Qwen still
        # gets to combine consecutive text chunks.
        for event in text_events:
            self.queue_out.put(cast(TTSOut, event))

        combined_text = " ".join(parts).strip()
        return combined_text, language_code

    def process(self, tts_input: TTSIn) -> Iterator[TTSOut]:
        speculative_turns = getattr(self, "speculative_turns", None)
        if isinstance(tts_input, EndOfResponse):
            if speculative_turns and not speculative_turns.is_latest_after_reopen_grace(
                tts_input.turn_id,
                tts_input.turn_revision,
            ):
                if tts_input.response_key is None:
                    return
                tts_input.cleanup_only = True
            yield AUDIO_RESPONSE_DONE
            return

        if speculative_turns and not speculative_turns.is_latest_after_reopen_grace(
            tts_input.turn_id,
            tts_input.turn_revision,
        ):
            logger.debug("Dropping stale TTS input for turn=%s rev=%s", tts_input.turn_id, tts_input.turn_revision)
            return
        if speculative_turns:
            speculative_turns.commit(tts_input.turn_id, tts_input.turn_revision)

        runtime_config = tts_input.runtime_config
        response = tts_input.response

        coalesced_text, _language_code = self._coalesce_pending_tts_input(tts_input)

        text = coalesced_text or "Hello."

        model_type = self._model_type()
        self._apply_session_voice_override(model_type, runtime_config, response)

        console.print(f"[green]ASSISTANT: {text}")

        try:
            if self._has_voice_clone_reference():
                audio_iter = self._process_voice_clone(text)
            elif model_type == "custom_voice":
                audio_iter = self._process_custom_voice(text)
            elif model_type == "voice_design":
                audio_iter = self._process_voice_design(text)
            else:
                raise ValueError(
                    "Qwen3-TTS Base model requires a voice-clone reference. "
                    "Provide qwen3_tts_ref_audio or qwen3_tts_ref_spk, or use a CustomVoice/VoiceDesign model."
                )
            first_audio = True
            for audio_chunk in audio_iter:
                if first_audio:
                    self._log_first_audio_latency(tts_input)
                    first_audio = False
                yield audio_chunk
        except Exception as exc:
            log_exception(logger, "Error during Qwen3-TTS generation", exc)

    def synthesize(self, text: str) -> Iterator[bytes | np.ndarray]:
        """Synthesize exact text directly, bypassing the pipeline queue and turn tracking.

        The conversational pipeline cannot speak arbitrary text (TTS is driven
        by the LLM), so the packaged ``local`` command uses this to speak
        verbatim announcements (e.g. task completions). It reuses the same
        already-loaded model and the shared MLX lock, so it serializes with
        conversational TTS instead of loading a second model.

        Yields int16 16 kHz audio chunks, matching the pipeline output rate.
        """
        text = (text or "").strip() or "Hello."
        model_type = self._model_type()
        if self._has_voice_clone_reference():
            yield from self._process_voice_clone(text)
        elif model_type == "custom_voice":
            yield from self._process_custom_voice(text)
        elif model_type == "voice_design":
            yield from self._process_voice_design(text)
        else:
            raise ValueError(
                "Qwen3-TTS Base model requires a voice-clone reference. "
                "Provide qwen3_tts_ref_audio or qwen3_tts_ref_spk, or use a CustomVoice/VoiceDesign model."
            )

    def _log_first_audio_latency(self, tts_input: TTSInput) -> None:
        if tts_input.speech_stopped_at_s is None:
            return
        latency_s = perf_counter() - tts_input.speech_stopped_at_s
        if latency_s < 0:
            return
        logger.info(
            "Last speech detected to first speech out: %.3fs (turn=%s rev=%s)",
            latency_s,
            tts_input.turn_id,
            tts_input.turn_revision,
        )

    def _mlx_stream_enabled(self) -> bool:
        """Whether Apple Silicon uses mlx-audio's incremental streaming decode.

        Streaming is the default: it keeps time-to-first-audio low (the first
        ~0.3s chunk arrives shortly after generation starts) instead of waiting
        for the whole utterance to synthesize. The announcer that previously
        contended with the pipeline on MPS is gone, so incremental decode is
        safe again. Set ``non_streaming_mode=True`` to opt into batch decode
        (correct, but TTFA becomes the full synthesis time).
        """
        return getattr(self, "non_streaming_mode", None) is not True

    def _faster_non_streaming_mode(self) -> bool | None:
        """faster-qwen3 historically defaulted non_streaming_mode to True."""
        return True if self.non_streaming_mode is None else self.non_streaming_mode

    def _mlx_streaming_interval(self) -> float:
        return max(1, self.streaming_chunk_size) / MLX_STREAMING_TOKENS_PER_SECOND

    def _mlx_stream_kwargs(self, max_tokens: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "verbose": False,
            "stream": self._mlx_stream_enabled(),
            **self.gen_kwargs,
        }
        if kwargs.get("stream"):
            kwargs.setdefault("streaming_interval", self._mlx_streaming_interval())
        return kwargs

    def _inference_lock(self):
        """Lock guarding the shared model for the (non-MLX) faster backend.

        Returns the shared model's lock when one was registered during setup,
        otherwise a no-op context (direct construction in tests).
        """
        shared = getattr(self, "_shared", None)
        return shared.lock if shared is not None else nullcontext()

    def _stream_mlx_generation(
        self,
        generation_fn: Callable,
        label: str,
        max_tokens: int,
        **generation_kwargs: Any,
    ) -> Iterator[bytes | np.ndarray]:
        # 诊断/看门狗都用这次要合成的文本，各条 mlx 路径都把它放在 kwargs 里传进来。
        diagnostics = self._generation_diagnostics(generation_kwargs.get("text"), max_tokens)
        with MLXLockContext(handler_name="Qwen3TTS", timeout=10.0) as acquired:
            if not acquired:
                raise TimeoutError("Timed out waiting for MLX lock")
            yield from self._stream(
                generation_fn(
                    **self._mlx_stream_kwargs(max_tokens=max_tokens),
                    **generation_kwargs,
                ),
                label=label,
                **diagnostics,
            )

    def _process_voice_clone(self, text: str) -> Iterator[bytes | np.ndarray]:
        utterance_max_new_tokens = self._estimate_max_new_tokens(text)
        if self.backend == "mlx":
            if self.xvec_only:
                logger.warning("mlx-audio Qwen3-TTS does not support xvec_only; ignoring it")
            if self.parity_mode:
                logger.info("Qwen3-TTS parity mode is CUDA-specific and is ignored on mlx-audio")

            yield from self._stream_mlx_generation(
                self.model.generate,
                label="voice_clone_mlx",
                max_tokens=utterance_max_new_tokens,
                text=text,
                ref_audio=self._prepare_mlx_ref_audio(self.ref_audio),
                ref_text=self.ref_text,
                lang_code=self.language,
            )
            return

        with self._inference_lock():
            yield from self._stream(
                self.model.generate_voice_clone_streaming(
                    text=text,
                    language=self.language,
                    ref_audio=self.ref_audio,
                    ref_spk=getattr(self, "ref_spk", None),
                    ref_rvq=getattr(self, "ref_rvq", None),
                    ref_text=self.ref_text,
                    xvec_only=self.xvec_only,
                    chunk_size=self.streaming_chunk_size,
                    max_new_tokens=utterance_max_new_tokens,
                    parity_mode=self.parity_mode,
                    non_streaming_mode=self._faster_non_streaming_mode(),
                ),
                label="voice_clone_parity" if self.parity_mode else "voice_clone",
                **self._generation_diagnostics(text, utterance_max_new_tokens),
            )

    def _process_custom_voice(self, text: str) -> Iterator[bytes | np.ndarray]:
        utterance_max_new_tokens = self._estimate_max_new_tokens(text)
        speaker = self._resolve_speaker()
        if not speaker:
            raise ValueError(
                "CustomVoice generation requires a speaker. "
                "Set qwen3_tts_speaker or use a voice-clone model with ref_audio."
            )

        if self.backend == "mlx":
            yield from self._stream_mlx_generation(
                self.model.generate_custom_voice,
                label="custom_voice_mlx",
                max_tokens=utterance_max_new_tokens,
                text=text,
                speaker=speaker,
                language=self.language,
                instruct=self.instruct,
            )
            return

        with self._inference_lock():
            yield from self._stream(
                self.model.generate_custom_voice_streaming(
                    text=text,
                    speaker=speaker,
                    language=self.language,
                    instruct=self.instruct,
                    chunk_size=self.streaming_chunk_size,
                    max_new_tokens=utterance_max_new_tokens,
                    non_streaming_mode=self._faster_non_streaming_mode(),
                ),
                label="custom_voice",
                **self._generation_diagnostics(text, utterance_max_new_tokens),
            )

    def _process_voice_design(self, text: str) -> Iterator[bytes | np.ndarray]:
        utterance_max_new_tokens = self._estimate_max_new_tokens(text)
        if self.backend == "mlx":
            yield from self._stream_mlx_generation(
                self.model.generate_voice_design,
                label="voice_design_mlx",
                max_tokens=utterance_max_new_tokens,
                text=text,
                instruct=self.instruct,
                language=self.language,
            )
            return

        with self._inference_lock():
            yield from self._stream(
                self.model.generate_voice_design_streaming(
                    text=text,
                    instruct=self.instruct,
                    language=self.language,
                    chunk_size=self.streaming_chunk_size,
                    max_new_tokens=utterance_max_new_tokens,
                    non_streaming_mode=self._faster_non_streaming_mode(),
                ),
                label="voice_design",
                **self._generation_diagnostics(text, utterance_max_new_tokens),
            )

    def on_session_end(self) -> None:
        self.speaker = self._initial_speaker
        self.ref_audio = self._initial_ref_audio
        self.ref_spk = self._initial_ref_spk
        self.ref_rvq = self._initial_ref_rvq
        logger.debug("Qwen3-TTS session state reset")

    def cleanup(self) -> None:
        try:
            del self.model
            for path in list(getattr(self, "_mlx_temp_ref_audio_files", set())):
                try:
                    Path(path).unlink(missing_ok=True)
                except Exception:
                    pass
            if self.backend == "mlx":
                try:
                    import mlx.core as mx

                    mx.clear_cache()
                except Exception:
                    pass
            else:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            logger.info("Qwen3-TTS handler cleaned up")
        except Exception as e:
            logger.warning(f"Cleanup error: {e}")
