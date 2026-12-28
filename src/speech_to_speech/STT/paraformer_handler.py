from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from time import perf_counter
from typing import Any, Iterator

import numpy as np
import torch

from speech_to_speech.pipeline.console import console
from speech_to_speech.pipeline.handler_types import STTIn, STTOut
from speech_to_speech.pipeline.messages import PartialTranscription, Transcription
from speech_to_speech.STT.base_stt_handler import BaseSTTHandler
from speech_to_speech.utils.model_registry import canonical_device, get_shared_model
from speech_to_speech.utils.modelscope_cache import find_cached_snapshot
from speech_to_speech.utils.utils import TORCH_DEVICES, resolve_device

logger = logging.getLogger(__name__)

_LATIN = r"A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u024F"

_CJK_ONLY_RE = re.compile(r"^[\u4e00-\u9fff]+$")

PARAFORMER_MODEL_FILES = ("configuration.json", "config.yaml", "model.pt")


def _modelscope_repo_id(model_name: str) -> str:
    """Return the ModelScope repository for a FunASR model alias."""
    try:
        from funasr.download.name_maps_from_hub import name_maps_ms
    except ImportError:  # pragma: no cover - partial funasr installations
        return model_name
    return str(name_maps_ms.get(model_name, model_name))


def _cached_model_path(model_name: str) -> dict[str, str]:
    """Pin a complete cached snapshot so funasr does not list the Hub."""
    repo_id = _modelscope_repo_id(model_name)
    if "/" not in repo_id:
        return {}
    cached = find_cached_snapshot(repo_id, PARAFORMER_MODEL_FILES)
    if cached is None:
        logger.info("Paraformer STT %s: no complete cached snapshot, leaving resolution to funasr", repo_id)
        return {}
    logger.info("Paraformer STT: using cached snapshot at %s", cached)
    return {"model_path": str(cached)}


def _space_each(text: str) -> str:
    """Match SEACO-Paraformer's per-character spacing for hotword text."""
    cleaned = text.replace(" ", "")
    if not _CJK_ONLY_RE.match(cleaned):
        return cleaned
    return " ".join(cleaned)


# FunASR's English SentencePiece checkpoints already return rendered spacing,
# whereas Chinese checkpoints' timestamp path joins every token with a space
# ("我 有 3 4 个") while their plain path does not ("我有34个"). For non-English
# checkpoints, drop token spaces except word boundaries between Latin/digit runs
# (still collapsing split multi-digit numbers like "3 4" -> "34") and after
# ASCII sentence punctuation before a Latin letter.
_ZH_TOKEN_SPACE = re.compile(
    rf"(?<![{_LATIN}0-9',.;:!?])\s+"
    rf"|\s+(?![{_LATIN}0-9'])"
    r"|(?<=\d)\s+(?=\d)"
    rf"|(?<=[,.;:!?])\s+(?![{_LATIN}])"
)


def _join_tokens(text: str, language: str = "zh") -> str:
    stripped = text.strip()
    if language == "en":
        return stripped
    return _ZH_TOKEN_SPACE.sub("", stripped)


class ParaformerSTTHandler(BaseSTTHandler):
    """
    Handles the Speech To Text generation using a Paraformer model.
    The default for this model is set to Chinese.
    This model was contributed by @wuhongsheng.
    """

    def setup(
        self,
        model_name: str = "paraformer-zh",
        device: str = "cuda",
        gen_kwargs: dict[str, Any] = {},
    ) -> None:
        logger.info("Loading Paraformer STT model: %s", model_name)
        # Only the last part names the language; FunASR still needs the full path or ID.
        checkpoint = Path(model_name).name
        self.language = checkpoint.split("-")[1] if "-" in checkpoint else "zh"
        self.device = resolve_device(device, TORCH_DEVICES, "Paraformer STT")
        self.gen_kwargs = dict(gen_kwargs)
        self._prepare_hotwords()
        try:
            from funasr import AutoModel
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "Paraformer STT requires the optional 'paraformer' extra. "
                "Install it with `pip install speech-to-speech[paraformer]`."
            ) from exc
        cached_kwargs = _cached_model_path(model_name)
        self._shared = get_shared_model(
            ("stt", "paraformer", model_name, canonical_device(self.device)),
            lambda: AutoModel(model=model_name, device=self.device, **cached_kwargs),
        )
        self.model = self._shared.load()
        self.warmup()

    def _prepare_hotwords(self) -> None:
        """Normalize files and SEACO spacing for model and text hotwords."""
        hotword_file = self.gen_kwargs.pop("hotword_file", None)
        if hotword_file:
            terms = self._read_hotword_terms(hotword_file)
            if terms:
                existing = str(self.gen_kwargs.get("hotword") or "").strip()
                self.gen_kwargs["hotword"] = " ".join(filter(None, [existing, *terms]))

        postprocess_file = self.gen_kwargs.pop("postprocess_hotword_file", None)
        raw = self.gen_kwargs.pop("postprocess_hotwords", None)
        if postprocess_file and not raw:
            raw = self._read_postprocess_hotwords(postprocess_file)
        if not raw:
            self._postprocess_hotwords = {}
            return
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("Ignoring invalid postprocess_hotwords JSON: %r", raw)
                self._postprocess_hotwords = {}
                return
        if not isinstance(raw, dict):
            logger.warning(
                "Ignoring postprocess_hotwords: expected a JSON object mapping wrong text to target text, got %r",
                raw,
            )
            self._postprocess_hotwords = {}
            return
        self._postprocess_hotwords = {_space_each(str(wrong)): _space_each(str(right)) for wrong, right in raw.items()}
        logger.info("Paraformer text-level hotwords: %s", self._postprocess_hotwords)

    @staticmethod
    def _read_hotword_terms(path: str) -> list[str]:
        terms: list[str] = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    terms.append(line)
        if not terms:
            logger.warning("No hotwords found in %s", path)
        return terms

    @staticmethod
    def _read_postprocess_hotwords(path: str) -> dict[str, str]:
        mapping: dict[str, str] = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                for separator in ("=>", "->"):
                    if separator in line:
                        wrong, right = (part.strip() for part in line.split(separator, 1))
                        if wrong and right:
                            mapping[wrong] = right
                        break
                else:
                    mapping[line] = line
        if not mapping:
            logger.warning("No hotword corrections found in %s", path)
        return mapping

    def warmup(self) -> None:
        logger.info(f"Warming up {self.__class__.__name__}")

        # 2 warmup steps for no compile or compile mode with CUDA graphs capture
        n_steps = 1
        dummy_input = np.array([0] * 512, dtype=np.float32)
        for _ in range(n_steps):
            _ = _join_tokens(self._shared.run(lambda m: m.generate(dummy_input))[0]["text"], self.language)

    def _apply_text_hotwords(self, text: str) -> str:
        for wrong, right in getattr(self, "_postprocess_hotwords", {}).items():
            text = text.replace(wrong, right)
        return text

    def process(self, vad_audio: STTIn) -> Iterator[STTOut]:
        logger.debug("infering paraformer...")

        started_at_s = perf_counter()
        raw_text = self._shared.run(lambda m: m.generate(vad_audio.audio, **self.gen_kwargs))[0]["text"]
        pred_text = _join_tokens(self._apply_text_hotwords(raw_text), self.language)
        # Same idea as ChatTTSHandler: MPS cache clear only on Apple Silicon.
        if self.device == "mps":
            torch.mps.empty_cache()

        logger.debug("finished paraformer inference")
        console.print(f"[yellow]USER: {pred_text}")

        if vad_audio.mode == "progressive":
            yield PartialTranscription.from_audio(vad_audio, pred_text)
            return

        self._record_final_stt(vad_audio, perf_counter() - started_at_s)
        yield Transcription.from_audio(vad_audio, pred_text, self.language)
