"""Vendor-mode memory client: protocol surface and fail-closed behaviour.

Vendor mode drives VoiceMem inside the voice process, so it has to speak the
same protocol as the sidecar. It did not: ``MemoryProvider`` calls
``request(method, params)`` for prefetch/observe/flush, the vendor client only
had typed helpers, and the resulting ``AttributeError`` escaped the provider's
``SidecarError`` guards and tore down the live conversation. These tests pin
both halves of the fix.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from speech_to_speech.memory import MemoryConfig, MemoryProvider
from speech_to_speech.memory.vendor_client import VendorClient, VendorClientError


class _FakeStreamBackend:
    """Text-only prefetch backend, as voicemem's VoiceStream presents itself."""

    def __init__(self, context: str = "") -> None:
        self.context = context

    async def feed_partial(self, text: str, ended: bool = False) -> Any:
        del text, ended
        return SimpleNamespace(memory_context=self.context)

    async def feed_text(self, text: str) -> Any:
        del text
        return SimpleNamespace(memory_context=self.context)


class _FakeBackend:
    """Memory backend: no voicemem, no network, no model."""

    def __init__(self, context: str = "") -> None:
        self.context = context
        self.written: list[tuple[str, str]] = []

    def ingest(self, text: str, *, speaker: str) -> None:
        self.written.append((text, speaker))

    def search(self, query: str, *, top_k: int) -> list[Any]:
        del query, top_k
        return []

    def delete_all(self) -> None:
        self.written.clear()

    def open_stream(self) -> _FakeStreamBackend:
        return _FakeStreamBackend(self.context)


def _adapter(memory_root: Path, *, context: str = "") -> Any:
    """The real adapter over a fake backend: exercises the vendor glue for real."""
    from speech_to_speech.memory.vendor_client import _add_vendor_paths

    _add_vendor_paths()
    from voicemem.adapter import VoiceMemAdapter

    backend = _FakeBackend(context)
    adapter = VoiceMemAdapter(
        memory_root=memory_root,
        backend=backend,
        allow_cloud_extraction=True,
        is_unlocked=lambda: False,
    )
    adapter.fake_backend = backend  # type: ignore[attr-defined]
    return adapter


@pytest.fixture
def vendor(tmp_path: Path):
    """An unlocked vendor client backed by the real adapter and turn writer."""
    adapter = _adapter(tmp_path / "mem", context="- 用户住在杭州")
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=adapter,
        # Long debounce: writes happen only when a test flushes or closes, so
        # assertions never race the writer's background timer.
        debounce_s=30.0,
    )
    client.set_permission(unlocked=True)
    yield client
    client.close()


# ── protocol surface ────────────────────────────────────────────────────────


def test_vendor_accepts_every_sidecar_protocol_verb(vendor: VendorClient) -> None:
    """MemoryProvider drives the client through request(), exactly as on the sidecar."""
    from speech_to_speech.memory import vendor_client as vendor_module

    assert vendor_module._RPC_METHODS == {
        "health",
        "set_permission",
        "recall",
        "observe",
        "prefetch_partial",
        "prefetch_final",
        "flush",
        "close",
    }
    for method in ("observe", "prefetch_partial", "prefetch_final", "flush"):
        vendor.request(method, {"sessionId": "s1", "turnId": "t1", "revision": 0, "text": "我住哪里", "turns": []})


def test_vendor_prefetch_returns_the_memory_context(vendor: VendorClient) -> None:
    result = vendor.request(
        "prefetch_final",
        {"sessionId": "s1", "turnId": "t1", "revision": 0, "text": "我住哪里"},
    )

    assert result["context"] == "- 用户住在杭州"
    assert result["stale"] is False


def test_vendor_partial_prefetch_is_also_supported(vendor: VendorClient) -> None:
    result = vendor.request(
        "prefetch_partial",
        {"sessionId": "s1", "turnId": "t1", "revision": 0, "text": "我住在哪里呢"},
    )

    assert result["context"] == "- 用户住在杭州"


def test_vendor_observe_queues_and_flush_writes(vendor: VendorClient) -> None:
    observed = vendor.request(
        "observe",
        {"sessionId": "s1", "turns": [{"turnId": "t1", "revision": 0, "text": "我住在杭州"}]},
    )
    assert observed["accepted"] == ["t1"]

    flushed = vendor.request("flush", {"sessionId": "s1"})

    assert flushed["batches"] == 1
    assert vendor._adapter.fake_backend.written == [("- 我住在杭州", "user")]


def test_vendor_observe_reports_duplicates(vendor: VendorClient) -> None:
    payload = {"sessionId": "s1", "turns": [{"turnId": "t1", "revision": 0, "text": "我住在杭州"}]}
    vendor.request("observe", payload)
    again = vendor.request("observe", payload)

    assert again["accepted"] == []
    assert again["rejected"] == [{"turnId": "t1", "reason": "duplicate"}]


def test_vendor_observe_rejects_malformed_turns(vendor: VendorClient) -> None:
    result = vendor.request("observe", {"sessionId": "s1", "turns": ["nope"]})

    assert result["accepted"] == []
    assert result["rejected"] == [{"turnId": "", "reason": "malformed"}]


def test_vendor_rejects_unknown_methods(vendor: VendorClient) -> None:
    with pytest.raises(VendorClientError, match="unsupported memory method"):
        vendor.request("drop_tables", {})


def test_locked_vendor_refuses_reads_and_writes(tmp_path: Path) -> None:
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_adapter(tmp_path / "mem"),
    )
    try:
        with pytest.raises(VendorClientError, match="locked"):
            client.request("prefetch_final", {"sessionId": "s", "turnId": "t", "revision": 0, "text": "x"})
        with pytest.raises(VendorClientError, match="locked"):
            client.request("observe", {"sessionId": "s", "turns": []})
    finally:
        client.close()


def test_vendor_health_reports_readiness_and_pending_turns(vendor: VendorClient) -> None:
    health = vendor.health()

    assert health["ok"] is True
    assert health["backendReady"] is True
    assert health["unlocked"] is True
    assert health["backend"] == "voicemem-vendor"
    assert health["pendingTurns"] == 0


def test_vendor_health_surfaces_a_backend_failure(tmp_path: Path) -> None:
    class _BrokenAdapter:
        def _ensure_backend(self) -> Any:
            raise RuntimeError("qmd embedder unreachable")

        def set_permission(self, is_unlocked: Any) -> None:
            del is_unlocked

    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_BrokenAdapter(),
    )
    try:
        health = client.health()
    finally:
        client.close()

    # A dead embedder must show up in the app's health event, not look healthy.
    assert health["ok"] is False
    assert health["backendReady"] is False
    assert "qmd embedder unreachable" in health["backendError"]


def test_vendor_close_flushes_buffered_turns(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path / "mem")
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=adapter,
        debounce_s=30.0,  # long enough that only close() can flush it
    )
    client.set_permission(unlocked=True)
    client.request("observe", {"sessionId": "s1", "turns": [{"turnId": "t1", "revision": 0, "text": "记住我"}]})

    client.close()

    # SessionWriter batches a session's turns; one turn is one "- text" line.
    assert adapter.fake_backend.written == [("- 记住我", "user")]


# ── provider contract: memory failures never break a conversation ───────────


def _vendor_provider(tmp_path: Path, client: Any) -> MemoryProvider:
    config = MemoryConfig(
        backend="voicemem",
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        extraction_model="test-model",
        embedder_base_url="http://127.0.0.1:9",
    )
    assert config.is_vendor_mode is True
    return MemoryProvider(config, client=client)


def test_provider_defaults_to_the_vendor_client_without_sidecar_paths(tmp_path: Path) -> None:
    config = MemoryConfig(
        backend="voicemem",
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        embedder_base_url="http://127.0.0.1:9",
    )
    provider = MemoryProvider(config)
    try:
        assert isinstance(provider._ensure_client(), VendorClient)
    finally:
        provider.close()


def test_provider_degrades_when_the_client_breaks(tmp_path: Path) -> None:
    """Regression: an unanticipated client failure must not tear down the session.

    The vendor client shipped without ``request``, so the first user turn raised
    ``AttributeError`` out of the provider and killed the live conversation.
    """

    class _IncompleteClient:
        def health(self) -> dict:
            return {"ok": True, "backend": "voicemem-vendor"}

        def set_permission(self, *, unlocked: bool) -> None:
            del unlocked

        def close(self) -> None:
            return None

    provider = _vendor_provider(tmp_path, _IncompleteClient())
    provider.set_unlocked(True)

    assert provider.prefetch_final(session_id="s", turn_id="t", revision=0, text="我住哪里") == ""
    assert provider.observe(session_id="s", turns=[{"turn_id": "t", "text": "我住哪里"}])["accepted"] == []
    assert provider.flush(session_id="s") == 0
    # With no context retrieved there is nothing to inject: the turn carries on
    # as if memory were off, which is the whole point of failing closed here.
    assert provider.build_injection("").inject is False
    # The failure is reported, not raised; degraded_reason carries the last one.
    assert "has no attribute 'request'" in provider.degraded_reason
    provider.close()


def test_provider_end_to_end_through_the_vendor_client(tmp_path: Path) -> None:
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_adapter(tmp_path / "mem", context="- 用户住在杭州"),
    )
    provider = _vendor_provider(tmp_path, client)
    try:
        assert provider.start() is True
        provider.set_unlocked(True)

        context = provider.prefetch_final(session_id="s", turn_id="t1", revision=0, text="我住哪里")
        assert context == "- 用户住在杭州"
        assert provider.build_injection(context).inject is True

        observed = provider.observe(
            session_id="s",
            turns=[{"turn_id": "t1", "turn_revision": 0, "text": "我住在杭州"}],
        )
        assert observed["accepted"] == ["t1"]
        assert provider.flush(session_id="s") == 1
        assert client._adapter.fake_backend.written == [("- 我住在杭州", "user")]
    finally:
        provider.close()


# ── bridge level: the layer that actually died mid-conversation ─────────────


class _IncompleteClient:
    """A client missing the protocol surface, as the vendor client once was."""

    def health(self) -> dict:
        return {"ok": True, "backend": "voicemem-vendor"}

    def set_permission(self, *, unlocked: bool) -> None:
        del unlocked

    def close(self) -> None:
        return None


def test_bridge_survives_a_turn_through_a_broken_vendor_client(tmp_path: Path) -> None:
    """The reported crash: first utterance tore the session down."""
    import asyncio

    from speech_to_speech.memory.bridge import MemoryBridge

    provider = _vendor_provider(tmp_path, _IncompleteClient())
    bridge = MemoryBridge(provider=provider)

    async def turn() -> Any:
        bridge.on_lock_changed(False)
        await bridge.on_partial(item_id="item_1", text="我住在")
        decision = await bridge.on_final(item_id="item_1", text="我住在杭州")
        await bridge.close()
        return decision

    decision = asyncio.run(turn())

    assert decision.inject is False  # no memory this turn, but the session lives


def test_bridge_injects_the_context_retrieved_through_vendor_mode(tmp_path: Path) -> None:
    import asyncio

    from speech_to_speech.memory.bridge import MemoryBridge

    adapter = _adapter(tmp_path / "mem", context="- 用户住在杭州")
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=adapter,
        debounce_s=30.0,
    )
    provider = _vendor_provider(tmp_path, client)
    provider.start()
    bridge = MemoryBridge(provider=provider)

    async def turn() -> Any:
        bridge.on_lock_changed(False)
        await bridge.on_partial(item_id="item_1", text="我住在")
        decision = await bridge.on_final(item_id="item_1", text="我住在杭州")
        await bridge.close()
        return decision

    try:
        decision = asyncio.run(turn())
    finally:
        provider.close()

    assert decision.inject is True
    assert "杭州" in decision.message["content"]
    # The block is cached per item, and on_final queued the turn for extraction;
    # provider.close() flushes that queue on the way out.
    assert bridge.take_context("item_1") == "- 用户住在杭州"
    assert adapter.fake_backend.written == [("- 我住在杭州", "user")]


def test_vendor_health_recovers_after_the_backend_comes_back(tmp_path: Path) -> None:
    class _FlakyAdapter:
        def __init__(self) -> None:
            self.calls = 0

        def _ensure_backend(self) -> Any:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("qmd embedder unreachable")
            return self

        def set_permission(self, is_unlocked: Any) -> None:
            del is_unlocked

    adapter = _FlakyAdapter()
    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=adapter,
    )
    try:
        assert client.health()["backendReady"] is False
        assert client.health()["backendReady"] is True
    finally:
        client.close()


def test_vendor_close_cancels_pending_loop_tasks(tmp_path: Path) -> None:
    """voicemem keeps a speculation task alive; closing the loop must cancel it."""
    import asyncio

    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_adapter(tmp_path / "mem"),
    )
    loop = client._event_loop()  # type: ignore[attr-defined]

    async def never_finishes() -> None:
        await asyncio.sleep(3600)

    task = loop.create_task(never_finishes())
    client.close()

    assert task.cancelled() or task.done()


def test_vendored_package_has_every_module_the_glue_imports() -> None:
    """Vendor completeness: a missing module only surfaces on the first turn.

    ``stream.py`` was left out of the initial vendoring, so vendor-mode prefetch
    died with ModuleNotFoundError instead of returning context.
    """
    import speech_to_speech.memory.voicemem_vendor as vendor

    for module in ("core", "orchestrator", "memory_api", "stream", "reply", "config"):
        assert importlib.import_module(f"{vendor.__name__}.{module}").__name__

    stream = importlib.import_module(f"{vendor.__name__}.stream")
    assert hasattr(stream, "VoiceStream")  # core.VoiceMem.stream() returns one
    assert isinstance(stream.SOUND_ONLY_TEXT, str)  # orchestrator imports it


def test_vendor_close_during_an_in_flight_prefetch_is_safe(tmp_path: Path) -> None:
    """The reported failure: closing while a prefetch drove the loop.

    The bridge offloads prefetch and close to different threads, so closing used
    to hit "This event loop is already running" and skip the cleanup.
    """
    import asyncio
    import threading

    class _SlowStream:
        async def feed_partial(self, turn_id: str, revision: int, text: str) -> Any:
            await asyncio.sleep(0.3)
            return SimpleNamespace(memory_context="ctx", stale=False)

        async def feed_final(self, turn_id: str, revision: int, text: str) -> Any:
            return await self.feed_partial(turn_id, revision, text)

        def cancel(self) -> None:
            return None

    class _SlowAdapter:
        def set_permission(self, is_unlocked: Any) -> None:
            del is_unlocked

        def open_prefetch(self) -> _SlowStream:
            return _SlowStream()

    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_SlowAdapter(),
    )
    client.set_permission(unlocked=True)

    failures: list[BaseException] = []

    def prefetch() -> None:
        try:
            client.request("prefetch_partial", {"sessionId": "s", "turnId": "t", "revision": 0, "text": "x"})
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            failures.append(exc)

    worker = threading.Thread(target=prefetch)
    worker.start()
    while client._loop is None:  # type: ignore[attr-defined]
        pass

    client.close()  # must wait for the in-flight call instead of racing it
    worker.join(timeout=5)

    assert failures == []


def test_vendor_request_honours_its_budget(tmp_path: Path) -> None:
    """A wedged prefetch stream must not hold the caller open."""
    import asyncio
    import time

    class _WedgedStream:
        async def feed_partial(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(30)
            raise AssertionError("never reached")

        async def feed_final(self, *args: Any, **kwargs: Any) -> Any:
            return await self.feed_partial()

        def cancel(self) -> None:
            return None

    class _WedgedAdapter:
        def set_permission(self, is_unlocked: Any) -> None:
            del is_unlocked

        def open_prefetch(self) -> _WedgedStream:
            return _WedgedStream()

    client = VendorClient(
        memory_root=str(tmp_path / "mem"),
        extraction_base_url="http://127.0.0.1:9/v1",
        adapter=_WedgedAdapter(),
        timeout_ms=150,
    )
    client.set_permission(unlocked=True)
    started = time.monotonic()

    with pytest.raises(VendorClientError, match="prefetch_final failed"):
        client.request("prefetch_final", {"sessionId": "s", "turnId": "t", "revision": 0, "text": "x"})

    assert time.monotonic() - started < 5.0  # the budget, not the 30s sleep
    client.close()
