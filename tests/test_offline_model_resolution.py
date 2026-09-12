"""Offline resolution of the ModelScope artifacts the voice pipeline loads.

The wake-word, voiceprint and paraformer STT models live on ModelScope, and the
SDK's ``snapshot_download`` asks the Hub to list a repository's files even when
every file is already cached. On a blocked ``modelscope.cn`` that turned cached
model loads into five connection timeouts each, and the wake-word gate took the
whole voice engine down with it, so these tests pin the cache-first resolution
that replaced it.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable

import pytest

import speech_to_speech.security.gate as gate_module
import speech_to_speech.security.voiceprint as voiceprint_module
import speech_to_speech.security.wake_word as wake_word_module
import speech_to_speech.STT.paraformer_handler as paraformer_module
from speech_to_speech.utils import modelscope_cache
from speech_to_speech.utils.model_registry import reset_shared_models

KWS_REPO = wake_word_module.KWS_MODEL_ID
VOICEPRINT_REPO = voiceprint_module.DEFAULT_MODEL


@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point cache probing at a temp root, never the developer's real cache."""
    cache_root = tmp_path / "modelscope"
    monkeypatch.setattr(modelscope_cache, "_DEFAULT_CACHE", cache_root)
    monkeypatch.delenv(modelscope_cache.CACHE_ENV, raising=False)
    return cache_root


def _make_dir(path: Path, files: Iterable[str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for name in files:
        (path / name).write_text("stub", encoding="utf-8")
    return path


def _make_snapshot(root: Path, layout: str, repo_dir: str, files: Iterable[str]) -> Path:
    return _make_dir(root / layout / repo_dir / "snapshots" / "master", files)


def _install_fake_modelscope(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[..., str],
) -> None:
    """Stub ``modelscope`` with *handler* standing in for ``snapshot_download``."""
    module = ModuleType("modelscope")
    module.snapshot_download = handler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "modelscope", module)


def _raise(exception: Exception) -> Callable[..., str]:
    def handler(*args: Any, **kwargs: Any) -> str:
        raise exception

    return handler


def _no_cached_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the wake-word resolver down its download path."""
    monkeypatch.setattr(wake_word_module, "find_cached_snapshot", lambda *a, **k: None)


# ── cache probing ───────────────────────────────────────────────────────────


def test_finds_snapshot_in_current_sdk_layout(_isolated_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _make_snapshot(_isolated_cache, "models", KWS_REPO.replace("/", "--"), wake_word_module.KWS_MODEL_FILES)
    _install_fake_modelscope(monkeypatch, _raise(AssertionError("the Hub must not be consulted")))

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES) == snapshot


def test_finds_snapshot_in_legacy_sdk_layout(_isolated_cache: Path) -> None:
    owner, name = KWS_REPO.split("/")
    escaped = name.replace(".", "___")
    snapshot = _make_snapshot(
        _isolated_cache, "hub/models", f"{owner}/{escaped}", wake_word_module.KWS_MODEL_FILES
    )

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES) == snapshot


def test_honours_the_cache_root_override(_isolated_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = tmp_path / "elsewhere"
    snapshot = _make_snapshot(override, "models", KWS_REPO.replace("/", "--"), ("tokens.txt",))
    monkeypatch.setenv(modelscope_cache.CACHE_ENV, str(override))

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, ("tokens.txt",)) == snapshot


def test_prefers_the_default_revision(_isolated_cache: Path) -> None:
    repo_dir = KWS_REPO.replace("/", "--")
    _make_dir(_isolated_cache / "models" / repo_dir / "snapshots" / "v2-abc", ("tokens.txt",))
    master = _make_dir(_isolated_cache / "models" / repo_dir / "snapshots" / "master", ("tokens.txt",))

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, ("tokens.txt",)) == master


def test_incomplete_snapshot_is_not_a_hit(_isolated_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    partial = ("tokens.txt",)
    _make_snapshot(_isolated_cache, "models", KWS_REPO.replace("/", "--"), partial)
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES) is None


def test_skips_an_incomplete_snapshot_for_a_complete_one(
    _isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = KWS_REPO.replace("/", "--")
    _make_dir(_isolated_cache / "models" / repo_dir / "snapshots" / "master", ("tokens.txt",))
    _make_dir(_isolated_cache / "models" / repo_dir / "snapshots" / "main", wake_word_module.KWS_MODEL_FILES)
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))

    found = modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES)

    assert found is not None
    assert found.name == "main"


def test_falls_back_to_the_sdk_offline_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _make_dir(tmp_path / "sdk-layout", wake_word_module.KWS_MODEL_FILES)
    calls: list[dict[str, Any]] = []

    def handler(repo_id: str, **kwargs: Any) -> str:
        calls.append(kwargs)
        return str(snapshot)

    _install_fake_modelscope(monkeypatch, handler)

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES) == snapshot
    assert calls == [{"local_files_only": True}]


def test_nothing_cached_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))

    assert modelscope_cache.find_cached_snapshot(KWS_REPO, wake_word_module.KWS_MODEL_FILES) is None


# ── wake word ───────────────────────────────────────────────────────────────


def test_resolve_model_dir_uses_an_explicit_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = _make_dir(tmp_path / "kws", wake_word_module.KWS_MODEL_FILES)
    _install_fake_modelscope(monkeypatch, _raise(AssertionError("nothing should be downloaded")))

    assert wake_word_module._resolve_model_dir(explicit) == explicit


def test_resolve_model_dir_honours_the_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    override = _make_dir(tmp_path / "kws", wake_word_module.KWS_MODEL_FILES)
    monkeypatch.setenv(wake_word_module.MODEL_DIR_ENV, str(override))
    monkeypatch.setattr(
        wake_word_module, "find_cached_snapshot", lambda *a, **k: pytest.fail("cache probe must not run")
    )

    assert wake_word_module._resolve_model_dir() == override


def test_resolve_model_dir_rejects_an_incomplete_explicit_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(wake_word_module.MODEL_DIR_ENV, str(_make_dir(tmp_path / "kws", ("tokens.txt",))))

    with pytest.raises(RuntimeError, match="keywords.txt"):
        wake_word_module._resolve_model_dir()


def test_resolve_model_dir_loads_a_cached_snapshot_without_the_hub(
    _isolated_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = _make_snapshot(
        _isolated_cache, "models", KWS_REPO.replace("/", "--"), wake_word_module.KWS_MODEL_FILES
    )
    _install_fake_modelscope(monkeypatch, _raise(AssertionError("the Hub must not be consulted")))

    assert wake_word_module._resolve_model_dir() == snapshot


def test_resolve_model_dir_downloads_when_nothing_is_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloaded = _make_dir(tmp_path / "downloaded", wake_word_module.KWS_MODEL_FILES)
    calls: list[dict[str, Any]] = []

    def handler(repo_id: str, **kwargs: Any) -> str:
        calls.append(kwargs)
        if kwargs.get("local_files_only"):
            raise RuntimeError("not cached")
        return str(downloaded)

    _no_cached_snapshot(monkeypatch)
    _install_fake_modelscope(monkeypatch, handler)

    assert wake_word_module._resolve_model_dir() == downloaded
    assert calls == [{}], "the fallback download must not be an offline lookup"


def test_resolve_model_dir_explains_an_unreachable_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cached_snapshot(monkeypatch)
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("Connection to modelscope.cn timed out")))

    with pytest.raises(RuntimeError, match=wake_word_module.MODEL_DIR_ENV) as caught:
        wake_word_module._resolve_model_dir()

    assert "timed out" in str(caught.value)


def test_resolve_model_dir_rejects_an_incomplete_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cached_snapshot(monkeypatch)
    _install_fake_modelscope(monkeypatch, lambda repo_id, **kwargs: str(_make_dir(tmp_path / "half", ("tokens.txt",))))

    with pytest.raises(RuntimeError, match="incomplete"):
        wake_word_module._resolve_model_dir()


def test_gate_forwards_the_model_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(gate_module, "WakeWordDetector", lambda **kwargs: captured.update(kwargs) or object())

    gate_module.SecurityGateHandler(
        threading.Event(),
        queue_in=None,  # type: ignore[arg-type]
        queue_out=None,  # type: ignore[arg-type]
        setup_kwargs={"wake_word_model_dir": "/tmp/kws"},
    )

    assert captured["model_dir"] == "/tmp/kws"


# ── voiceprint ──────────────────────────────────────────────────────────────


class _StubFunasrModel:
    """Stands in for a funasr model: handler setup warms it up on construction."""

    def generate(self, *args: Any, **kwargs: Any) -> list[dict[str, str]]:
        return [{"text": "stub"}]


def _fake_funasr(monkeypatch: pytest.MonkeyPatch, captured: dict[str, Any]) -> None:
    module = ModuleType("funasr")

    def auto_model(**kwargs: Any) -> _StubFunasrModel:
        captured.update(kwargs)
        return _StubFunasrModel()

    module.AutoModel = auto_model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "funasr", module)


def test_voiceprint_resolves_a_cached_snapshot(_isolated_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _make_snapshot(
        _isolated_cache,
        "models",
        VOICEPRINT_REPO.replace("/", "--"),
        voiceprint_module.VOICEPRINT_MODEL_FILES,
    )
    captured: dict[str, Any] = {}
    _fake_funasr(monkeypatch, captured)

    assert voiceprint_module.Voiceprint().model is not None
    # The repository id stays: funasr registers the model under it.
    assert captured["model"] == VOICEPRINT_REPO
    assert captured["model_path"] == str(snapshot)


def test_voiceprint_leaves_downloads_to_funasr(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _fake_funasr(monkeypatch, captured)
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))

    assert voiceprint_module.Voiceprint().model is not None
    assert captured["model"] == VOICEPRINT_REPO
    assert "model_path" not in captured


def test_voiceprint_ignores_a_local_model_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model_dir = _make_dir(tmp_path / "voiceprint", voiceprint_module.VOICEPRINT_MODEL_FILES)
    captured: dict[str, Any] = {}
    _fake_funasr(monkeypatch, captured)
    monkeypatch.setattr(
        voiceprint_module, "find_cached_snapshot", lambda *a, **k: pytest.fail("local paths need no probe")
    )

    assert voiceprint_module.Voiceprint(model_name=str(model_dir)).model is not None
    assert captured["model"] == str(model_dir)
    assert "model_path" not in captured


# ── paraformer STT ──────────────────────────────────────────────────────────

PARAFORMER_REPO = "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"


def _run_paraformer(
    monkeypatch: pytest.MonkeyPatch,
    captured: dict[str, Any],
    model_name: str,
    *,
    repo_id: str = PARAFORMER_REPO,
) -> None:
    # Two process-wide states are pinned here. The model registry would
    # otherwise hand back an instance an earlier test loaded, and funasr's alias
    # table resolves differently depending on whether the real funasr was
    # already imported (its own mapping is covered by the test below).
    reset_shared_models()
    _fake_funasr(monkeypatch, captured)
    monkeypatch.setattr(paraformer_module, "_modelscope_repo_id", lambda name: repo_id)
    handler = object.__new__(paraformer_module.ParaformerSTTHandler)
    handler.setup(model_name=model_name, device="cpu", gen_kwargs={})


def test_paraformer_alias_maps_to_its_modelscope_repository() -> None:
    assert paraformer_module._modelscope_repo_id("paraformer-zh") == PARAFORMER_REPO


def test_paraformer_uses_a_cached_snapshot(_isolated_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _make_snapshot(
        _isolated_cache, "models", PARAFORMER_REPO.replace("/", "--"), paraformer_module.PARAFORMER_MODEL_FILES
    )
    captured: dict[str, Any] = {}
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))

    _run_paraformer(monkeypatch, captured, "paraformer-zh")

    # The alias stays: funasr reads the model class from the snapshot's
    # configuration.json, and only the download step is skipped.
    assert captured["model"] == "paraformer-zh"
    assert captured["model_path"] == str(snapshot)


def test_paraformer_downloads_when_nothing_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(paraformer_module, "find_cached_snapshot", lambda *a, **k: None)

    _run_paraformer(monkeypatch, captured, "paraformer-zh")

    assert captured["model"] == "paraformer-zh"
    assert "model_path" not in captured


def test_paraformer_ignores_an_incomplete_snapshot(_isolated_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # model.pt is missing, so the snapshot cannot be loaded.
    _make_snapshot(
        _isolated_cache,
        "models",
        PARAFORMER_REPO.replace("/", "--"),
        ("configuration.json", "config.yaml"),
    )
    captured: dict[str, Any] = {}
    _install_fake_modelscope(monkeypatch, _raise(RuntimeError("not cached")))
    _run_paraformer(monkeypatch, captured, "paraformer-zh")

    assert "model_path" not in captured
