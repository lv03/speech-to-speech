from __future__ import annotations

import logging
import os
from time import perf_counter
from typing import Any, Iterator

from speech_to_speech.pipeline.console import console
from speech_to_speech.pipeline.handler_types import STTIn, STTOut
from speech_to_speech.pipeline.messages import PartialTranscription, Transcription
from speech_to_speech.speech_languages import SpeechLanguageCapabilities
from speech_to_speech.STT.base_stt_handler import BaseSTTHandler
from speech_to_speech.STT.tinyasr_runtime import TinyASRRuntime
from speech_to_speech.utils.model_registry import get_shared_model

logger = logging.getLogger(__name__)


class TinyASRSTTHandler(BaseSTTHandler):
    """Transcribe VAD utterances with tinyasr's quantized full-context model.

    The speech pipeline's VAD/Smart Turn still decides when an utterance starts
    and ends. tinyasr runs its own Silero VAD internally over the complete VAD
    segment to cut sentences and decode each finished sentence in full context.
    """

    def setup(
        self,
        model_dir: str | None = None,
        asr_model: str | None = None,
        vad_model: str | None = None,
        para_model: str | None = None,
        language: str = "zh",
        beam: int = 4,
        threads: int = 4,
        library_path: str | None = None,
        gen_kwargs: dict[str, Any] | None = None,
    ) -> None:
        del gen_kwargs
        self.language = language.strip()
        if not self.language or self.language.lower() == "auto":
            raise ValueError(
                "tinyasr recognizes one explicit language per session and does not auto-detect. "
                "Pass --tinyasr_language, for example zh or en."
            )
        self.language_capabilities = SpeechLanguageCapabilities(
            languages=frozenset({self.language}),
            supports_language_selection=False,
            supports_auto=False,
        )
        self.beam = beam
        self.threads = threads
        self._shared = get_shared_model(
            (
                "stt",
                "tinyasr",
                os.path.abspath(model_dir) if model_dir else None,
                os.path.abspath(asr_model) if asr_model else None,
                os.path.abspath(vad_model) if vad_model else None,
                os.path.abspath(para_model) if para_model else None,
                language.strip().casefold(),
                beam,
                threads,
                os.path.abspath(library_path) if library_path else os.environ.get("TINYASR_LIBRARY"),
            ),
            lambda: TinyASRRuntime(
                asr_model=asr_model,
                vad_model=vad_model,
                model_dir=model_dir,
                language=language,
                beam=beam,
                threads=threads,
                para_model=para_model,
                library_path=library_path,
            ),
        )
        try:
            self._runtime = self._shared.load()
        except (ImportError, FileNotFoundError) as exc:
            raise ModuleNotFoundError(str(exc)) from exc
        self.model = self._runtime

    def process(self, vad_audio: STTIn) -> Iterator[STTOut]:
        started_at = perf_counter()
        text = self._runtime.transcribe(vad_audio.audio)
        elapsed = perf_counter() - started_at
        audio_seconds = len(vad_audio.audio) / 16000
        logger.debug(
            "tinyasr %s transcription: %.3fs for %.2fs audio (%.1fx realtime)",
            vad_audio.mode or "final",
            elapsed,
            audio_seconds,
            audio_seconds / elapsed if elapsed > 0 else 0.0,
        )

        if vad_audio.mode == "progressive":
            yield PartialTranscription.from_audio(vad_audio, text)
            return

        console.print(f"[yellow]USER: {text}")
        self._record_final_stt(vad_audio, elapsed)
        yield Transcription.from_audio(vad_audio, text, self.language)
