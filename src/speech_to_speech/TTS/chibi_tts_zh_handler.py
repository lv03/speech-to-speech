from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from threading import Event
from typing import Any, Iterator

import numpy as np

from speech_to_speech.pipeline.cancel_scope import CancelScope
from speech_to_speech.pipeline.handler_types import TTSOut
from speech_to_speech.pipeline.messages import TTSInput
from speech_to_speech.pipeline.speculative_turns import SpeculativeTurnTracker
from speech_to_speech.speech_languages import SpeechLanguageCapabilities
from speech_to_speech.TTS.base_tts_handler import BaseTTSHandler
from speech_to_speech.TTS.chibi_tts_zh_runtime import ChibiTTSZhRuntime
from speech_to_speech.TTS.pcm_blocks import padded_waveform_blocks
from speech_to_speech.utils.model_registry import get_shared_model
from speech_to_speech.utils.utils import TORCH_DEVICES, resolve_device

logger = logging.getLogger(__name__)

PROSODY_MODES = ("native", "duration", "duration_pitch", "yomi")
PROSODY_STYLES = ("默认", "疑问", "撒娇", "惊喜", "安慰")


def _resolve_root(root: str | None) -> Path:
    configured = root or os.environ.get("CHIBI_TTS_ZH_ROOT")
    candidate = Path(configured).expanduser() if configured else Path.cwd()
    if not candidate.is_dir():
        raise ValueError(f"chibi-tts-zh checkout not found: {candidate}")
    required = (
        candidate / "checkpoints" / "ggg-v9" / "model",
        candidate / "datasets" / "ggg-v9" / "yomi",
    )
    missing = [str(path) for path in required if not path.is_dir()]
    if missing:
        raise ValueError(f"{candidate} is not a complete chibi-tts-zh GGG v9 checkout; missing: {', '.join(missing)}")
    return candidate.resolve()


class ChibiTTSZhHandler(BaseTTSHandler):
    """Mandarin single-voice synthesis with the local chibi-tts-zh GGG v9 model.

    The model and its matching chibi-yomi-zh compact reader share the pipeline's
    PyTorch runtime.  The model is loaded once at setup; each incoming assistant
    segment is synthesized at 24 kHz, resampled to the pipeline's 16 kHz PCM16,
    and emitted in fixed-size blocks.
    """

    def setup(
        self,
        should_listen: Event,
        root: str | None = None,
        device: str = "cpu",
        speed: float = 1.0,
        pitch_shift: float = 0.0,
        pitch_range: float = 1.0,
        seed: int = 0,
        blocksize: int = 512,
        prosody_mode: str = "native",
        style: str = "默认",
        prosody_strength: float = 0.3,
        gen_kwargs: dict[str, Any] | None = None,
        cancel_scope: CancelScope | None = None,
        speculative_turns: SpeculativeTurnTracker | None = None,
    ) -> None:
        del gen_kwargs
        if blocksize <= 0:
            raise ValueError(f"blocksize must be positive, got {blocksize}")
        if not math.isfinite(speed) or not 0.25 <= speed <= 4.0:
            raise ValueError("chibi_tts_zh_speed must be finite and between 0.25 and 4")
        if not math.isfinite(pitch_shift):
            raise ValueError("chibi_tts_zh_pitch_shift must be finite")
        if not math.isfinite(pitch_range) or not 0.0 <= pitch_range <= 3.0:
            raise ValueError("chibi_tts_zh_pitch_range must be finite and between 0 and 3")
        if prosody_mode not in PROSODY_MODES:
            raise ValueError(f"chibi_tts_zh_prosody_mode must be one of {', '.join(PROSODY_MODES)}")
        if style not in PROSODY_STYLES:
            raise ValueError(f"chibi_tts_zh_style must be one of {', '.join(PROSODY_STYLES)}")
        if (
            isinstance(prosody_strength, bool)
            or not isinstance(prosody_strength, (float, int))
            or not math.isfinite(prosody_strength)
            or not 0.0 <= prosody_strength <= 1.0
        ):
            raise ValueError("chibi_tts_zh_prosody_strength must be between 0 and 1")

        self.should_listen = should_listen
        self.cancel_scope = cancel_scope
        self.speculative_turns = speculative_turns
        self.blocksize = blocksize
        self.speed = speed
        self.pitch_shift = pitch_shift
        self.pitch_range = pitch_range
        self.seed = seed
        self.prosody_mode = prosody_mode
        self.style = style
        self.prosody_strength = float(prosody_strength)
        self.language_capabilities = SpeechLanguageCapabilities(
            languages=frozenset({"zh"}),
            supports_language_selection=False,
            supports_auto=False,
        )

        self.root = _resolve_root(root)
        resolved_device = resolve_device(device, TORCH_DEVICES, "Chibi TTS ZH")
        self.device = resolved_device
        self._shared = get_shared_model(
            ("tts", "chibi-tts-zh", str(self.root), resolved_device),
            lambda: ChibiTTSZhRuntime(self.root, device=resolved_device),
        )
        self.runtime = self._shared.load()
        self.sample_rate = int(self.runtime.sample_rate)
        self.model = self.runtime

    def _speak(self, text: str):
        return self._shared.run(
            lambda runtime: runtime.speak(
                text,
                speed=self.speed,
                pitch_shift=self.pitch_shift,
                pitch_range=self.pitch_range,
                seed=self.seed,
                prosody_mode=self.prosody_mode,
                style=self.style,
                prosody_strength=self.prosody_strength,
            )
        )

    def _synthesize_input(self, tts_input: TTSInput) -> Iterator[TTSOut]:
        text = tts_input.text
        if not text.strip():
            return
        cancel_generation = tts_input.cancel_generation
        if cancel_generation is None and self.cancel_scope is not None:
            cancel_generation = self.cancel_scope.generation
        timer = self._latency_timer(tts_input, cancel_generation)

        result = self._speak(text)
        if self._is_stale(cancel_generation):
            logger.info("chibi-tts-zh output cancelled (interruption)")
            return
        audio = np.asarray(result.audio, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return
        timer.first_provider_audio()

        for block in padded_waveform_blocks(audio, int(result.sample_rate), self.blocksize):
            if self._is_stale(cancel_generation):
                logger.info("chibi-tts-zh output cancelled (interruption)")
                return
            yield block
