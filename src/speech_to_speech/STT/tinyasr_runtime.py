"""Native FFI adapter for the tinyasr full-context transcription API.

tinyasr ships a Rust C API rather than a Python package.  This module keeps the
ctypes boundary in one place: the STT handler loads one shared set of models and
creates an independent ``tinyasr_file`` for every utterance transcribed.
"""

from __future__ import annotations

import ctypes
import gzip
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable

import numpy as np

logger = logging.getLogger(__name__)

TINYASR_API_VERSION = 10
TINYASR_SAMPLE_RATE = 16_000
_DEFAULT_CHUNK_MS = 320
_ERROR_BUFFER_SIZE = 512
_DECOMPRESS_LOCK = threading.Lock()


def _cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    cache = Path(base).expanduser() if base else Path.home() / ".cache"
    return cache / "speech-to-speech" / "tinyasr"


def _library_name() -> str:
    if sys.platform == "darwin":
        return "libtinyasr.dylib"
    if os.name == "nt":
        return "tinyasr.dll"
    return "libtinyasr.so"


def _resolve_library_path(library_path: str | Path | None) -> Path:
    name = _library_name()
    explicit = library_path or os.environ.get("TINYASR_LIBRARY")
    if explicit:
        candidate = Path(explicit).expanduser()
        candidate = candidate / name if candidate.is_dir() else candidate
        if candidate.is_file():
            return candidate.resolve()
        raise ImportError(f"tinyasr native library not found at configured path: {candidate}")
    candidates = [
        _cache_root() / "native" / name,
        Path.cwd() / "target" / "release" / name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    searched = ", ".join(str(candidate) for candidate in candidates)
    raise ImportError(
        f"tinyasr native library ({name}) was not found. Searched: {searched}. "
        "Build tinyasr with its C API as a shared library and pass --tinyasr_library_path "
        "or set TINYASR_LIBRARY."
    )


def _default_model_dir() -> Path:
    configured = os.environ.get("TINYASR_MODEL_DIR")
    return Path(configured).expanduser() if configured else _cache_root() / "models"


def _resolve_model_path(
    explicit: str | Path | None,
    *,
    model_dir: str | Path | None,
    filename: str,
) -> Path:
    names = (filename, f"{filename}.gz")
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        candidates = [candidate / name for name in names] if candidate.is_dir() else [candidate]
    else:
        directories = [Path(model_dir).expanduser()] if model_dir is not None else []
        directories.extend([_default_model_dir(), _cache_root() / "models"])
        candidates = [directory / name for directory in directories for name in names]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        f"tinyasr model file {filename!r} was not found. Tried: "
        f"{', '.join(str(candidate) for candidate in candidates)}. Download the model assets from "
        "https://huggingface.co/TelegramMessenger/TinyASR or pass --tinyasr_asr_model / "
        "--tinyasr_vad_model."
    )


def _ensure_uncompressed(path: Path) -> Path:
    """Return an uncompressed model path, expanding cached ``.gz`` assets once."""
    if path.suffix != ".gz":
        return path
    sibling = path.with_suffix("")
    try:
        if sibling.is_file() and sibling.stat().st_mtime_ns >= path.stat().st_mtime_ns:
            return sibling.resolve()
    except OSError:
        pass

    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
    target_dir = _cache_root() / "uncompressed"
    target = target_dir / f"{digest}-{path.name[:-3]}"
    with _DECOMPRESS_LOCK:
        try:
            if target.is_file() and target.stat().st_mtime_ns >= path.stat().st_mtime_ns:
                return target
        except OSError:
            pass
        target_dir.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target_dir, prefix=target.name, suffix=".tmp", delete=False) as tmp:
                temporary_path = Path(tmp.name)
            with gzip.open(path, "rb") as source, temporary_path.open("wb") as destination:
                while chunk := source.read(1024 * 1024):
                    destination.write(chunk)
            os.replace(temporary_path, target)
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise
    logger.info("Expanded tinyasr model %s -> %s", path, target)
    return target


def _join_words(words: Iterable[dict[str, Any]]) -> str:
    """Join the C API's word objects using tinyasr's own ``join`` contract."""
    text = ""
    for word in words:
        value = word.get("text")
        if not isinstance(value, str):
            continue
        if text and not word.get("join", False):
            text += " "
        text += value
    return text


def _join_pieces(pieces: Iterable[str], language: str) -> str:
    values = [piece.strip() for piece in pieces if piece.strip()]
    if not values:
        return ""
    base_language = language.replace("_", "-").split("-", 1)[0].lower()
    if base_language in {"zh", "yue"}:
        return "".join(values)
    return " ".join(values)


def normalize_tinyasr_audio(audio: np.ndarray) -> np.ndarray:
    """Convert pipeline PCM to tinyasr's contiguous mono float32 at 16 kHz."""
    samples = np.asarray(audio)
    if samples.ndim > 1:
        # Pipeline VAD audio is mono. Average a leading channel axis if a caller
        # hands us a channels-first or frames-first stereo buffer.
        axis = 0 if samples.shape[0] <= 2 < samples.shape[-1] else -1
        samples = samples.mean(axis=axis)
    if samples.dtype == np.int16:
        samples = samples.astype(np.float32) / 32768.0
    elif samples.dtype == np.int32:
        samples = samples.astype(np.float32) / 2147483648.0
    elif samples.dtype == np.uint8:
        samples = (samples.astype(np.float32) - 128.0) / 128.0
    else:
        samples = samples.astype(np.float32, copy=False)
    return np.ascontiguousarray(np.clip(samples, -1.0, 1.0), dtype=np.float32)


class _NativeTinyASR:
    """Typed ctypes bindings for the tinyasr v10 C ABI."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lib = ctypes.CDLL(str(path))
        self._bind()
        version = int(self.lib.tinyasr_version())
        if version != TINYASR_API_VERSION:
            raise RuntimeError(
                f"tinyasr native library reports API version {version}; this adapter requires "
                f"version {TINYASR_API_VERSION}. Rebuild tinyasr from the matching source."
            )

    def _bind(self) -> None:
        lib = self.lib
        c_char_p = ctypes.c_char_p
        c_void_p = ctypes.c_void_p
        c_size_t = ctypes.c_size_t

        lib.tinyasr_version.argtypes = []
        lib.tinyasr_version.restype = ctypes.c_uint32
        lib.tinyasr_load_file.argtypes = [c_char_p, c_char_p, c_char_p, c_size_t]
        lib.tinyasr_load_file.restype = c_void_p
        lib.tinyasr_free.argtypes = [c_void_p]
        lib.tinyasr_free.restype = None
        lib.tinyasr_set_threads.argtypes = [c_void_p, ctypes.c_uint32]
        lib.tinyasr_set_threads.restype = None
        lib.tinyasr_set_para_file.argtypes = [c_void_p, c_char_p, c_char_p, c_size_t]
        lib.tinyasr_set_para_file.restype = ctypes.c_int
        lib.tinyasr_chunk_ms.argtypes = [c_void_p]
        lib.tinyasr_chunk_ms.restype = ctypes.c_uint32
        lib.tinyasr_lang_count.argtypes = [c_void_p]
        lib.tinyasr_lang_count.restype = ctypes.c_uint32
        lib.tinyasr_lang.argtypes = [c_void_p, ctypes.c_uint32]
        lib.tinyasr_lang.restype = c_char_p
        lib.tinyasr_file_new.argtypes = [c_void_p, c_char_p, ctypes.c_uint32, c_char_p, c_size_t]
        lib.tinyasr_file_new.restype = c_void_p
        lib.tinyasr_file_push.argtypes = [c_void_p, ctypes.POINTER(ctypes.c_float), c_size_t]
        lib.tinyasr_file_push.restype = None
        lib.tinyasr_file_finish.argtypes = [c_void_p]
        lib.tinyasr_file_finish.restype = None
        lib.tinyasr_file_next.argtypes = [c_void_p]
        lib.tinyasr_file_next.restype = c_char_p
        lib.tinyasr_file_free.argtypes = [c_void_p]
        lib.tinyasr_file_free.restype = None

    @staticmethod
    def _error(buffer: ctypes.Array[ctypes.c_char]) -> str:
        return bytes(buffer.value).decode("utf-8", errors="replace").strip() or "unknown error"

    def load_models(self, asr_path: Path, vad_path: Path, para_path: Path | None, threads: int) -> int:
        error = ctypes.create_string_buffer(_ERROR_BUFFER_SIZE)
        models = self.lib.tinyasr_load_file(os.fsencode(asr_path), os.fsencode(vad_path), error, _ERROR_BUFFER_SIZE)
        if not models:
            raise RuntimeError(f"tinyasr could not load recognizer {asr_path} and VAD {vad_path}: {self._error(error)}")
        pointer = int(models)
        try:
            self.lib.tinyasr_set_threads(models, max(0, int(threads)))
            if para_path is not None:
                if not self.lib.tinyasr_set_para_file(models, os.fsencode(para_path), error, _ERROR_BUFFER_SIZE):
                    raise RuntimeError(f"tinyasr could not load paragraph model {para_path}: {self._error(error)}")
        except Exception:
            self.lib.tinyasr_free(models)
            raise
        return pointer

    def languages(self, models: int) -> list[str]:
        result: list[str] = []
        for index in range(int(self.lib.tinyasr_lang_count(models))):
            value = self.lib.tinyasr_lang(models, index)
            if value:
                result.append(value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value))
        return result

    def new_file(self, models: int, language: str, beam: int) -> int:
        error = ctypes.create_string_buffer(_ERROR_BUFFER_SIZE)
        handle = self.lib.tinyasr_file_new(
            models, language.encode("utf-8"), max(1, int(beam)), error, _ERROR_BUFFER_SIZE
        )
        if not handle:
            raise RuntimeError(f"tinyasr could not create a {language!r} transcription session: {self._error(error)}")
        return int(handle)

    def free_models(self, models: int | None) -> None:
        if models is not None:
            self.lib.tinyasr_free(models)

    def free_file(self, handle: int | None) -> None:
        if handle is not None:
            self.lib.tinyasr_file_free(handle)


class TinyASRRuntime:
    """Loaded tinyasr models plus full-context per-utterance transcription."""

    def __init__(
        self,
        *,
        asr_model: str | Path | None = None,
        vad_model: str | Path | None = None,
        model_dir: str | Path | None = None,
        language: str = "zh",
        beam: int = 4,
        threads: int = 4,
        para_model: str | Path | None = None,
        library_path: str | Path | None = None,
    ) -> None:
        self.language = language.strip()
        if not self.language or self.language.lower() == "auto":
            raise ValueError(
                "tinyasr recognizes one explicit language per session and does not auto-detect. "
                "Pass --tinyasr_language, for example zh or en."
            )
        if beam < 1:
            raise ValueError("tinyasr_beam must be at least 1")
        if threads < 0:
            raise ValueError("tinyasr_threads must not be negative")

        self.library_path = _resolve_library_path(library_path)
        asr_path = _ensure_uncompressed(
            _resolve_model_path(asr_model, model_dir=model_dir, filename=f"{self.language}.tzf")
        )
        vad_path = _ensure_uncompressed(_resolve_model_path(vad_model, model_dir=model_dir, filename="silero_vad.onnx"))
        para_path = None
        if para_model is not None:
            para_path = _ensure_uncompressed(
                _resolve_model_path(para_model, model_dir=model_dir, filename="tinypar.tpar")
            )

        self._native = _NativeTinyASR(self.library_path)
        self._models: int | None = self._native.load_models(asr_path, vad_path, para_path, threads)
        try:
            self.languages = self._native.languages(self._models)
            if not self._supports_language(self.language):
                raise ValueError(
                    f"tinyasr model {asr_path} does not recognize {self.language!r}. "
                    f"Available languages: {', '.join(self.languages) or 'none'}. "
                    "Choose a matching model file and --tinyasr_language."
                )
            chunk_ms = int(self._native.lib.tinyasr_chunk_ms(self._models))
            self.chunk_ms = chunk_ms if chunk_ms > 0 else _DEFAULT_CHUNK_MS
            self.beam = beam
            logger.info(
                "Loaded tinyasr %s (API v%s, languages=%s, chunk=%sms, threads=%s)",
                asr_path,
                TINYASR_API_VERSION,
                ",".join(self.languages),
                self.chunk_ms,
                threads,
            )
        except Exception:
            self._native.free_models(self._models)
            self._models = None
            raise

    def _supports_language(self, language: str) -> bool:
        requested = language.casefold()
        requested_base = requested.replace("_", "-").split("-", 1)[0]
        for available in self.languages:
            normalized = available.casefold()
            if normalized == requested or normalized.replace("_", "-").split("-", 1)[0] == requested_base:
                return True
        return False

    def _drain(self, handle: int, pieces: list[str]) -> None:
        while value := self._native.lib.tinyasr_file_next(handle):
            raw = value.decode("utf-8") if isinstance(value, bytes) else str(value)
            words = json.loads(raw)
            if not isinstance(words, list):
                raise RuntimeError("tinyasr returned a non-list transcription payload")
            piece = _join_words(word for word in words if isinstance(word, dict))
            if piece.strip():
                pieces.append(piece)

    def transcribe(self, audio: np.ndarray) -> str:
        if self._models is None:
            raise RuntimeError("tinyasr runtime is closed")
        samples = normalize_tinyasr_audio(audio)
        handle = self._native.new_file(self._models, self.language, self.beam)
        pieces: list[str] = []
        try:
            chunk_samples = max(1, self.chunk_ms * TINYASR_SAMPLE_RATE // 1000)
            for offset in range(0, samples.size, chunk_samples):
                chunk = np.ascontiguousarray(samples[offset : offset + chunk_samples], dtype=np.float32)
                self._native.lib.tinyasr_file_push(
                    handle,
                    chunk.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    chunk.size,
                )
                self._drain(handle, pieces)
            self._native.lib.tinyasr_file_finish(handle)
            self._drain(handle, pieces)
        finally:
            self._native.free_file(handle)
        return _join_pieces(pieces, self.language)

    def close(self) -> None:
        models = getattr(self, "_models", None)
        if models is not None:
            self._models = None
            self._native.free_models(models)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
