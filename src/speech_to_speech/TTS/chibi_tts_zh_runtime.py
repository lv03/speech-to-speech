"""In-process runtime for the local chibi-tts-zh GGG v9 model.

The frozen GGG v9 inference path uses ``torch``, ``safetensors`` and
``pypinyin``.  Its compact reader does not import Transformers or the training
frontend, so it can share the speech pipeline's PyTorch runtime directly.  The
handler wraps calls with the process-wide shared-model lock.
"""

from __future__ import annotations

import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator

import numpy as np

from speech_to_speech.TTS.pypinyin_tone_convert import to_finals, to_initials

_IMPORT_LOCK = threading.Lock()


@dataclass(frozen=True)
class ChibiAudio:
    audio: np.ndarray
    sample_rate: int
    voice: str = "GGG"


def _add_checkout_sources(root: Path) -> None:
    """Make the local checkout importable without installing its training extras."""
    sources = (root / "src", root.parent / "chibi-yomi-zh" / "src")
    with _IMPORT_LOCK:
        for source in sources:
            if source.is_dir():
                value = str(source)
                if value not in sys.path:
                    sys.path.insert(0, value)


@contextmanager
def _temporary_tone_convert_modules() -> Iterator[None]:
    """Expose only Chibi's two tone helpers during its first import, then restore."""
    names = ("pypinyin", "pypinyin.contrib", "pypinyin.contrib.tone_convert")
    previous = {name: sys.modules.get(name) for name in names}

    package = ModuleType("pypinyin")
    package.__path__ = []  # type: ignore[attr-defined]
    contrib = ModuleType("pypinyin.contrib")
    contrib.__path__ = []  # type: ignore[attr-defined]
    tone_convert = ModuleType("pypinyin.contrib.tone_convert")
    tone_convert.to_initials = to_initials  # type: ignore[attr-defined]
    tone_convert.to_finals = to_finals  # type: ignore[attr-defined]
    package.contrib = contrib  # type: ignore[attr-defined]
    contrib.tone_convert = tone_convert  # type: ignore[attr-defined]
    sys.modules[names[0]] = package
    sys.modules[names[1]] = contrib
    sys.modules[names[2]] = tone_convert
    try:
        yield
    finally:
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


class ChibiTTSZhRuntime:
    """Loaded GGG v9 student and matching compact reader in the main process."""

    def __init__(self, root: str | Path, *, device: str = "cpu") -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"chibi-tts-zh checkout directory not found: {self.root}")
        _add_checkout_sources(self.root)
        try:
            if "chibi_yomi_zh.text" in sys.modules:
                from chibi_tts_zh.runtime import load_ggg_v9
            else:
                with _temporary_tone_convert_modules():
                    from chibi_tts_zh.runtime import load_ggg_v9
        except ModuleNotFoundError as exc:
            missing = exc.name or "a chibi dependency"
            raise ImportError(
                f"In-process chibi-tts-zh requires {missing!r}. "
                'Install the lightweight runtime dependencies with `pip install "speech-to-speech[chibi-tts-zh]"`.'
            ) from exc

        self._runtime: Any = load_ggg_v9(str(self.root), device)
        self.sample_rate = int(self._runtime.model.config.sample_rate)
        self.voice = "GGG"

    def speak(
        self,
        text: str,
        *,
        speed: float = 1.0,
        pitch_shift: float = 0.0,
        pitch_range: float = 1.0,
        seed: int = 0,
        prosody_mode: str = "native",
        style: str = "默认",
        prosody_strength: float = 0.3,
    ) -> ChibiAudio:
        wave, _readings = self._runtime.speak(
            text,
            speed=speed,
            pitch_shift=pitch_shift,
            pitch_range=pitch_range,
            seed=seed,
            prosody_mode=prosody_mode,
            style=style,
            prosody_strength=prosody_strength,
        )
        audio = wave.detach().float().cpu().numpy().reshape(-1)
        return ChibiAudio(
            audio=np.ascontiguousarray(audio, dtype=np.float32),
            sample_rate=self.sample_rate,
            voice=self.voice,
        )
