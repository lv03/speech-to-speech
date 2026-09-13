"""Tests for the optional memory provider (sidecar boundary, fail-closed paths).

The sidecar is spawned with ``--backend fake`` from the experiment directory, so
these tests need no voicemem install, model or network.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from speech_to_speech.memory import MemoryConfig, MemoryProvider
from speech_to_speech.memory.config import MemoryConfigError

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR = REPO_ROOT / "experiments" / "voicemem" / "sidecar.py"


def _config(tmp_path: Path, **overrides) -> MemoryConfig:
    values = {
        "backend": "voicemem",
        "sidecar_python": sys.executable,
        "sidecar_script": str(SIDECAR),
        "memory_root": str(tmp_path / "mem"),
        "extraction_base_url": "http://127.0.0.1:9/v1",
        "extraction_model": "test-model",
        "embedder_backend": "qmd",
        "embedder_base_url": "http://127.0.0.1:9",
        "sidecar_backend": "fake",
        "interactive_timeout_ms": 15_000,
        "background_timeout_ms": 30_000,
    }
    values.update(overrides)
    return MemoryConfig(**values)


@pytest.fixture
def provider(tmp_path):
    instance = MemoryProvider(_config(tmp_path))
    yield instance
    instance.close()


def test_disabled_provider_does_nothing(tmp_path):
    instance = MemoryProvider(MemoryConfig())
    assert instance.enabled is False
    assert instance.start() is False
    assert instance.prefetch_final(session_id="s", turn_id="t", revision=1, text="我住哪里") == ""
    assert instance.build_injection("有记忆").inject is False
    assert instance.observe(session_id="s", turns=[{"turn_id": "t", "text": "x"}])["accepted"] == []
    assert instance.health()["backend"] == "off"
    instance.close()


def test_enabled_without_paths_is_rejected():
    with pytest.raises(MemoryConfigError):
        MemoryProvider(MemoryConfig(backend="voicemem"))


def test_start_locks_the_sidecar_and_reports_health(provider):
    assert provider.start() is True
    assert provider.unlocked is False
    assert provider.health()["ok"] is True


def test_locked_provider_never_prefetches_or_writes(provider):
    provider.start()
    assert provider.prefetch_final(session_id="s", turn_id="t", revision=1, text="我住哪里") == ""
    assert provider.observe(session_id="s", turns=[{"turn_id": "t", "text": "我住在杭州"}])["accepted"] == []


def test_unlocked_provider_observes_then_prefetches(provider):
    provider.start()
    provider.set_unlocked(True)
    accepted = provider.observe(session_id="s1", turns=[{"turn_id": "t1", "revision": 1, "text": "我住在杭州"}])
    assert accepted["accepted"] == ["t1"]
    assert provider.flush(session_id="s1") == 1
    context = provider.prefetch_final(session_id="s1", turn_id="t2", revision=1, text="我住哪里")
    assert "我住在杭州" in context


def test_injection_requires_unlock_and_content(provider):
    provider.start()
    provider.set_unlocked(True)
    decision = provider.build_injection("用户住在杭州")
    assert decision.inject is True
    assert decision.message is not None and decision.message["role"] == "system"

    assert provider.build_injection("").reason == "empty"
    provider.set_unlocked(False)
    assert provider.build_injection("用户住在杭州").reason == "locked"


def test_partial_before_final_returns_no_context(provider):
    provider.start()
    provider.set_unlocked(True)
    provider.observe(session_id="s1", turns=[{"turn_id": "t1", "text": "我对花生过敏"}])
    provider.flush(session_id="s1")
    assert provider.prefetch_partial(session_id="s1", turn_id="t2", revision=1, text="我对") == ""


def test_sidecar_crash_is_self_healing_but_stays_locked(provider):
    provider.start()
    provider.set_unlocked(True)
    client = provider._client  # noqa: SLF001 - test needs the process handle
    assert client is not None
    client._child.kill()  # noqa: SLF001
    client._child.wait()

    # The next call respawns the sidecar, which comes back locked, so the read
    # fails closed and the provider reports the outage.
    assert provider.prefetch_final(session_id="s", turn_id="t", revision=1, text="我住哪里") == ""
    assert provider.degraded_reason
    assert provider.health()["unlocked"] is False

    # Re-unlocking restores the read path.
    provider.set_unlocked(True)
    provider.observe(session_id="s1", turns=[{"turn_id": "t1", "text": "我住在杭州"}])
    provider.flush(session_id="s1")
    assert "我住在杭州" in provider.prefetch_final(session_id="s1", turn_id="t2", revision=1, text="我住哪里")


def test_close_is_idempotent_and_unregisters_the_atexit_hook(tmp_path):
    instance = MemoryProvider(_config(tmp_path))
    instance.close()
    instance.close()  # must not raise
    assert instance._client is None  # noqa: SLF001


def test_disabled_provider_close_is_safe():
    instance = MemoryProvider(MemoryConfig())
    instance.close()
    instance.close()


def test_extraction_endpoint_is_scoped_to_the_sidecar_child(tmp_path):
    instance = MemoryProvider(_config(tmp_path))
    env = instance._config.child_env()  # noqa: SLF001
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:9/v1"
    assert env["OPENAI_MODEL"] == "test-model"
    assert env["MEM0_TELEMETRY"] == "false"
    assert env["VOICEMEM_MEMORY_LANGUAGE"] == "zh"
    instance.close()


def test_missing_extraction_endpoint_is_rejected(tmp_path):
    with pytest.raises(MemoryConfigError):
        MemoryProvider(
            MemoryConfig(
                backend="voicemem",
                sidecar_python=sys.executable,
                sidecar_script=str(SIDECAR),
                memory_root=str(tmp_path / "mem"),
                embedder_base_url="http://127.0.0.1:9",
            )
        )


def test_enabled_provider_requires_an_embedder_endpoint(tmp_path):
    with pytest.raises(MemoryConfigError):
        MemoryProvider(
            MemoryConfig(
                backend="voicemem",
                sidecar_python=sys.executable,
                sidecar_script=str(SIDECAR),
                memory_root=str(tmp_path / "mem"),
                extraction_base_url="http://127.0.0.1:9/v1",
            )
        )


def test_child_env_pins_the_qmd_embedder(tmp_path):
    instance = MemoryProvider(_config(tmp_path))
    env = instance._config.child_env()  # noqa: SLF001
    assert env["S2S_MEMORY_EMBEDDER"] == "qmd"
    assert env["S2S_MEMORY_EMBEDDER_BASE_URL"] == "http://127.0.0.1:9"
    instance.close()


def test_unready_backend_reports_the_reason_instead_of_starting(tmp_path):
    """A sidecar that is up but cannot embed must degrade, not silently work."""

    class UnreadyClient:
        def start(self):
            return None

        def health(self):
            return {"ok": True, "backendReady": False, "backendError": "MemoryBackendUnavailableError: embeddings unavailable"}

        def set_permission(self, **_kwargs):
            return {}

        def close(self):
            return None

    instance = MemoryProvider(_config(tmp_path), client=UnreadyClient())
    assert instance.start() is False
    assert "embeddings unavailable" in instance.degraded_reason
    instance.close()


def test_ready_backend_starts_normally(tmp_path):
    class ReadyClient:
        def start(self):
            return None

        def health(self):
            return {"ok": True, "backendReady": True}

        def set_permission(self, **_kwargs):
            return {}

        def close(self):
            return None

    instance = MemoryProvider(_config(tmp_path), client=ReadyClient())
    assert instance.start() is True
    assert instance.degraded_reason == ""
    instance.close()


def test_missing_embed_route_names_the_patch(monkeypatch):
    """A 404 from /embed means the QMD bundle lost its embed-route patch."""
    from speech_to_speech.memory import embedder as embedder_module

    class _Response:
        status_code = 404

    class _NotFound(Exception):
        response = _Response()

    class _Http:
        def post(self, *args, **kwargs):
            raise _NotFound("Not Found")

    client = embedder_module.QmdEmbedder(base_url="http://[::1]:1")
    monkeypatch.setattr(client, "_http", lambda: _Http())

    with pytest.raises(embedder_module.EmbeddingUnavailableError) as caught:
        client.embed_texts(["x"])

    assert "qmd-embed-route.patch" in str(caught.value)


def test_other_embed_failures_stay_terse(monkeypatch):
    from speech_to_speech.memory import embedder as embedder_module

    class _Http:
        def post(self, *args, **kwargs):
            raise ConnectionError("refused")

    client = embedder_module.QmdEmbedder(base_url="http://[::1]:1")
    monkeypatch.setattr(client, "_http", lambda: _Http())

    with pytest.raises(embedder_module.EmbeddingUnavailableError) as caught:
        client.embed_texts(["x"])

    assert str(caught.value) == "QMD embed endpoint failed: ConnectionError"


def test_loopback_endpoints_ignore_the_system_proxy():
    """httpx 默认 trust_env=True，会读 macOS 的**系统**代理设置（不看环境变量）。

    QMD 的嵌入端点是 `http://[::1]:PORT/embed`：走系统代理时被送到本机代理（Clash），
    代理对回环地址回 502，embedder 如实报 `HTTPStatusError` —— 守护进程明明好好的，
    记忆却被判成"嵌入不可用"而整体降级，而 `env | grep -i proxy` 里一个字都看不到。
    """
    from speech_to_speech.memory.embedder import trust_env_for

    for loopback in ("http://[::1]:63282", "http://127.0.0.1:7890", "http://localhost:8080",
                     "http://127.0.0.53:9", "http://0.0.0.0:1"):
        assert trust_env_for(loopback) is False, loopback

    # 远程端点仍然照系统设置走代理（自建 embedding 服务可能需要它）。
    for remote in ("https://api.deepseek.com", "http://192.168.1.10:8080", "https://hf-mirror.com"):
        assert trust_env_for(remote) is True, remote



def test_slow_client_calls_are_abandoned_at_the_budget(tmp_path):
    """Memory work is best-effort: a hanging client must not pin the caller."""
    import threading
    import time

    blocked = threading.Event()

    class BlockingClient:
        def start(self):
            return None

        def health(self):
            return {"ok": True, "backendReady": True}

        def set_permission(self, **_kwargs):
            return {}

        def request(self, *_args, **_kwargs):
            blocked.wait(30)  # never released
            return {}

        def close(self):
            return None

    instance = MemoryProvider(
        _config(tmp_path, interactive_timeout_ms=80, background_timeout_ms=80),
        client=BlockingClient(),
    )
    instance.set_unlocked(True)  # reads/writes are gated on the security gate
    started = time.monotonic()

    assert instance.prefetch_final(session_id="s", turn_id="t", revision=0, text="我住哪里") == ""
    assert instance.observe(session_id="s", turns=[{"turn_id": "t", "text": "x"}])["accepted"] == []
    assert instance.flush(session_id="s") == 0
    assert instance.health()["ok"] is False
    elapsed = time.monotonic() - started

    assert elapsed < 5.0, elapsed
    assert "budget" in instance.degraded_reason
    blocked.set()
    instance.close()


def test_shutdown_does_not_wait_for_abandoned_calls(tmp_path):
    import threading
    import time

    blocked = threading.Event()

    class BlockingClient:
        def health(self):
            return {"ok": True, "backendReady": True}

        def set_permission(self, **_kwargs):
            return {}

        def request(self, *_args, **_kwargs):
            blocked.wait(30)
            return {}

        def close(self):
            return None

    instance = MemoryProvider(_config(tmp_path, interactive_timeout_ms=50), client=BlockingClient())
    assert instance.start() is True
    assert instance.prefetch_final(session_id="s", turn_id="t", revision=0, text="x") == ""

    started = time.monotonic()
    instance.close()

    assert time.monotonic() - started < 3.0
    blocked.set()


def test_read_calls_use_a_tight_budget_and_coalesce_partials(tmp_path):
    """Speculative reads must not outlive the turn that wanted them."""
    import threading
    import time

    started = threading.Event()
    release = threading.Event()

    class SlowClient:
        def __init__(self):
            self.requests = []
            self.timeouts = []

        def health(self):
            return {"ok": True, "backendReady": True}

        def set_permission(self, **_kwargs):
            return {}

        def request(self, method, params=None, *, timeout_ms=None):
            self.requests.append(method)
            self.timeouts.append(timeout_ms)
            started.set()
            release.wait(10)
            return {"context": ""}

        def close(self):
            return None

    client = SlowClient()
    # 30s interactive budget: the read path must cap it far below that.
    instance = MemoryProvider(_config(tmp_path, interactive_timeout_ms=30_000), client=client)
    instance.set_unlocked(True)

    first = threading.Thread(
        target=lambda: instance.prefetch_partial(session_id="s", turn_id="t", revision=0, text="我住哪")
    )
    first.start()
    assert started.wait(5)

    started_at = time.monotonic()
    # A newer partial arrives while the first is still running: dropped, not queued.
    assert instance.prefetch_partial(session_id="s", turn_id="t", revision=1, text="我住哪里") == ""
    assert time.monotonic() - started_at < 1.0

    # The final read still waits for the lock, but on the capped budget.
    final_started = threading.Event()

    def final_call():
        final_started.set()
        instance.prefetch_final(session_id="s", turn_id="t", revision=1, text="我住哪里")

    release.set()
    final_thread = threading.Thread(target=final_call)
    final_thread.start()
    final_started.wait(5)
    first.join(5)
    final_thread.join(10)

    assert client.requests == ["prefetch_partial", "prefetch_final"]
    assert all(timeout is not None and timeout <= 4000 for timeout in client.timeouts), client.timeouts
    instance.close()


def test_the_read_budget_can_be_tightened_but_never_widened(tmp_path):
    """本地链路的 LLM 请求就等在这次读上：调用方要能收紧预算，但天花板不变。

    读多久用户就多听多久静音，所以 LLM handler 传 500ms；而"放宽"是绝不能允许的——
    读路径的 cap 始终是 ``min(interactive_timeout_ms, 4000)``。
    """

    class RecordingClient:
        def __init__(self):
            self.timeouts: list[int | None] = []

        def health(self):
            return {"ok": True}

        def set_permission(self, **_kwargs):
            return {}

        def request(self, method, params=None, *, timeout_ms=None):
            self.timeouts.append(timeout_ms)
            return {"context": "我住在杭州"}

        def close(self):
            return None

    client = RecordingClient()
    instance = MemoryProvider(_config(tmp_path, interactive_timeout_ms=15_000), client=client)
    instance.set_unlocked(True)

    instance.prefetch_final(session_id="s", turn_id="t", revision=0, text="我住哪里", budget_ms=500)
    instance.prefetch_final(session_id="s", turn_id="t", revision=0, text="我住哪里", budget_ms=99_999)
    instance.prefetch_final(session_id="s", turn_id="t", revision=0, text="我住哪里")

    assert client.timeouts == [500, 4000, 4000]
    instance.close()


def test_timeout_failures_are_reported_with_the_budget(tmp_path):
    """A timed-out read used to log `prefetch_final failed:` with nothing after it."""
    from speech_to_speech.memory.vendor_client import VendorClient, VendorClientError

    class WedgedAdapter:
        def set_permission(self, is_unlocked):
            del is_unlocked

        def open_prefetch(self):
            raise TimeoutError()  # empty str(), like asyncio's TimeoutError

    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=WedgedAdapter(),
        timeout_ms=250,
    )
    client.set_permission(unlocked=True)

    with pytest.raises(VendorClientError) as caught:
        client.request("prefetch_final", {"sessionId": "s", "turnId": "t", "revision": 0, "text": "x"})

    message = str(caught.value)
    assert message != "prefetch_final failed: "
    assert "timed out" in message and "0.2s" in message, message
    client.close()
