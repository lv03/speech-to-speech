"""In-process memory client for the source-integrated VoiceMem (no sidecar).

Vendor mode exists because a separate voicemem venv is awkward once the engine
is vendored into ``speech_to_speech.memory.voicemem_vendor``: the adapter can be
imported directly instead of being driven over a child process.

It nevertheless speaks **the same protocol** as the sidecar
(``experiments/voicemem/sidecar.py``) so ``MemoryProvider`` can drive either
without knowing which it has::

    health, set_permission, recall, observe, prefetch_partial,
    prefetch_final, flush, close

``MemoryProvider`` reaches the four middle verbs through ``request(method,
params)`` — the same call it makes on ``SidecarClient`` — so this class must
implement that surface, not just the typed helpers. Missing it is not a small
bug: the ``AttributeError`` escaped the provider's ``SidecarError`` guards and
tore down the live conversation on the user's first utterance.

Turn bookkeeping mirrors the sidecar exactly: final turns go through
``session.SessionWriter`` (dedup + debounced batching, persisted in
``{memory_root}/observed-turns.json``), and prefetch runs the adapter's
per-session :class:`PrefetchStream`, whose calls are async and therefore need
one long-lived event loop per client.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Same default as the sidecar's ``--debounce-s``.
DEFAULT_DEBOUNCE_S = 2.0

#: Dedup/batch state file, shared with the sidecar so switching modes keeps it.
STATE_FILENAME = "observed-turns.json"

_RPC_METHODS = frozenset(
    {
        "health",
        "set_permission",
        "recall",
        "observe",
        "prefetch_partial",
        "prefetch_final",
        "flush",
        "close",
    }
)


def _describe_failure(exc: BaseException, deadline_s: float | None) -> str:
    """Message for a failed call, never empty.

    ``asyncio``'s TimeoutError stringifies to "" — every timeout used to surface
    as ``prefetch_final failed: `` with no hint of what happened.
    """
    text = str(exc).strip()
    if text:
        return f"{type(exc).__name__}: {text}"
    if isinstance(exc, TimeoutError):
        budget = f" after {deadline_s:.1f}s" if deadline_s else ""
        return f"timed out{budget}"
    return type(exc).__name__


class VendorClientError(RuntimeError):
    """Raised when the vendor adapter fails."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def _vendor_sources() -> tuple[Path, Path]:
    """``(experiments, experiments/voicemem)`` for the vendored glue modules.

    ``experiments/`` holds the ``voicemem`` namespace package; its own directory
    holds the top-level helper modules the adapter imports by bare name
    (``session``, ``prefetch``, ``injection``).
    """
    root = Path(__file__).resolve().parents[3]
    return root / "experiments", root / "experiments" / "voicemem"


def _add_vendor_paths() -> None:
    for path in _vendor_sources():
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


class VendorClient:
    """Direct client that drives VoiceMemAdapter inside the voice process."""

    def __init__(
        self,
        *,
        memory_root: str,
        extraction_base_url: str,
        extraction_model: str | None = None,
        embedder_base_url: str | None = None,
        vector_store: str = "sqlite_vec",
        timeout_ms: int = 30_000,
        background_timeout_ms: int = 120_000,
        debounce_s: float = DEFAULT_DEBOUNCE_S,
        adapter: Any | None = None,
    ) -> None:
        self.memory_root = memory_root
        self.extraction_base_url = extraction_base_url
        self.extraction_model = extraction_model
        self.embedder_base_url = embedder_base_url
        self.vector_store = vector_store
        self.timeout_ms = int(timeout_ms)
        self.background_timeout_ms = max(int(timeout_ms), int(background_timeout_ms))
        self.debounce_s = max(0.0, float(debounce_s))
        # Injectable adapter: tests drive the client with a fake backend, the
        # same way ``VoiceMemAdapter(backend=...)`` does.
        self._adapter: Any = adapter
        self._writer: Any = None
        self._streams: dict[str, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        # Prefetch, observe and flush arrive on different threads (the bridge
        # offloads each provider call), and a loop tolerates one runner at a
        # time: without this, a close during an in-flight prefetch raised
        # "This event loop is already running".
        self._loop_lock = threading.Lock()
        self._unlocked = False
        #: Budget for the call in flight, set by ``request``/``_dispatch``.
        self._deadline_s: float | None = None
        self._last_error = ""
        self._backend_ready: bool | None = None
        self._backend_error = ""

    # ── lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Build the adapter and its turn writer, once."""
        self._ensure_adapter()
        self._ensure_writer()

    def _ensure_adapter(self) -> Any:
        if self._adapter is not None:
            return self._adapter

        _experiments_dir, vendor_dir = _vendor_sources()
        if not (vendor_dir / "adapter.py").is_file():
            raise VendorClientError(
                f"vendor memory sources not found under {vendor_dir}; vendor mode needs the "
                "repository tree (or configure the sidecar with sidecar_python/sidecar_script)"
            )
        _add_vendor_paths()
        try:
            from voicemem.adapter import VoiceMemAdapter

            if self.embedder_base_url:
                os.environ["S2S_MEMORY_EMBEDDER"] = "qmd"
                os.environ["S2S_MEMORY_EMBEDDER_BASE_URL"] = self.embedder_base_url
            if self.vector_store:
                os.environ["S2S_MEMORY_VECTOR_STORE"] = self.vector_store
            if self.extraction_model:
                os.environ["OPENAI_MODEL"] = self.extraction_model

            self._adapter = VoiceMemAdapter(
                memory_root=self.memory_root,
                api_key=None,  # read from the environment by the backend
                base_url=self.extraction_base_url,
                allow_cloud_extraction=True,  # already gated by the app's consent setting
                is_unlocked=lambda: self._unlocked,
            )
        except VendorClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a client failure
            raise VendorClientError(f"Failed to initialize vendor adapter: {exc}") from exc
        return self._adapter

    def _ensure_writer(self) -> Any:
        """Batching writer for final turns; mirrors the sidecar's own writer."""
        if self._writer is not None:
            return self._writer
        _add_vendor_paths()
        try:
            from session import SessionWriter

            self._writer = SessionWriter(
                self._ensure_adapter(),
                state_path=Path(self.memory_root).expanduser() / STATE_FILENAME,
                debounce_s=self.debounce_s,
                on_error=self._record_error,
            )
        except VendorClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported as a client failure
            raise VendorClientError(f"Failed to initialize the turn writer: {exc}") from exc
        return self._writer

    def close(self, *, timeout_ms: int | None = None) -> None:
        """Flush buffered turns and release the adapter, streams and event loop."""
        del timeout_ms
        if self._writer is not None:
            writer, self._writer = self._writer, None
            try:
                writer.close()
            except Exception as exc:  # noqa: BLE001 - close must never raise
                logger.warning("vendor turn writer close failed: %s", exc)
        for stream in self._streams.values():
            try:
                stream.cancel()
            except Exception as exc:  # noqa: BLE001 - defensive
                logger.debug("vendor prefetch stream cancel failed: %s", exc)
        self._streams.clear()
        with self._loop_lock:
            if self._loop is not None:
                if not self._loop.is_closed():
                    self._cancel_pending_tasks(self._loop)
                    self._loop.close()
                self._loop = None
        if self._adapter is not None:
            try:
                self._adapter.flush()
            except Exception as exc:  # noqa: BLE001 - defensive
                logger.warning("vendor adapter flush failed: %s", exc)
            self._adapter = None

    # ── protocol surface ─────────────────────────────────────────────────────

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> dict:
        """Run one sidecar-protocol method in-process, under a deadline.

        The caller's budget is a hard one, exactly as for the sidecar: a slow
        call must end as "no memory this turn", never as a stalled voice client.
        The deadline covers the event-loop part of the work (awaitables run with
        ``asyncio.wait_for``); blocking helper work (turn writer, adapter calls)
        is bounded by the provider, which gives up on the same budget.
        """
        if method not in _RPC_METHODS:
            raise VendorClientError(f"unsupported memory method: {method}")
        budget_ms = self.background_timeout_ms if method == "flush" else (timeout_ms or self.timeout_ms)
        self._deadline_s = max(0.001, float(budget_ms) / 1000.0)
        payload = dict(params or {})
        try:
            result = self._dispatch(method, payload)
        except VendorClientError:
            raise
        except Exception as exc:  # noqa: BLE001 - one typed failure for the caller
            self._record_error(exc)
            raise VendorClientError(f"{method} failed: {_describe_failure(exc, self._deadline_s)}") from exc
        if method not in ("health", "close", "set_permission"):
            # A working data-path call clears the warning an earlier one raised,
            # so health recovers instead of reporting a stale failure forever.
            self._last_error = ""
        return result

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict:
        if method == "health":
            return self.health()
        if method == "set_permission":
            return self.set_permission(unlocked=bool(params.get("unlocked")))
        if method == "recall":
            return self._recall(params)
        if method == "observe":
            return self._observe(params)
        if method in ("prefetch_partial", "prefetch_final"):
            return self._prefetch(params, final=method == "prefetch_final")
        if method == "flush":
            return self._flush(params)
        self.close()
        return {"closed": True}

    def health(self) -> dict[str, Any]:
        """Report readiness, probing the backend so a missing embedder is visible."""
        try:
            adapter = self._ensure_adapter()
        except VendorClientError as exc:
            self._backend_ready = False
            self._backend_error = str(exc)[:200]
            return self._health_payload()
        self._probe_backend(adapter)
        return self._health_payload()

    def _health_payload(self) -> dict[str, Any]:
        ready = bool(self._backend_ready)
        warning = self._last_error or ("" if ready else self._backend_error)
        return {
            "ok": ready and not warning,
            "backend": "voicemem-vendor",
            "backendReady": ready,
            "backendError": self._backend_error,
            "unlocked": self._unlocked,
            "pendingTurns": self._pending(),
            "warning": warning,
        }

    def _probe_backend(self, adapter: Any) -> None:
        """Build the backend once so an unavailable embedder is reported, not hidden."""
        if self._backend_ready:
            # Only success is sticky; a failed probe is retried, so memory comes
            # back on its own when the embedding endpoint returns.
            return
        ensure = getattr(adapter, "_ensure_backend", None)
        if ensure is None:  # fake adapter: nothing to probe
            self._backend_ready = True
            return
        try:
            ensure()
            self._backend_ready = True
        except Exception as exc:  # noqa: BLE001 - reported through health, never raised
            self._backend_ready = False
            self._backend_error = f"{type(exc).__name__}: {exc}"[:200]

    def set_permission(self, *, unlocked: bool) -> dict[str, Any]:
        """Mirror the security gate; locked sessions may neither read nor write."""
        self._unlocked = bool(unlocked)
        if self._adapter is not None:
            self._adapter.set_permission(lambda: self._unlocked)
        return {"unlocked": self._unlocked}

    def recall(
        self,
        query: str,
        *,
        top_k: int | None = None,
        timeout_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Recall memories matching the query."""
        del timeout_ms
        hits = self._ensure_adapter().recall(query, top_k=top_k)
        return [
            {
                "text": hit.text,
                "memoryId": hit.memory_id,
                "observedAt": hit.observed_at,
                "score": hit.score,
                "speaker": hit.speaker,
                "channel": hit.channel,
            }
            for hit in hits
        ]

    def ingest(
        self,
        text: str,
        *,
        turn_id: str,
        turn_revision: int = 0,
        speaker: str = "user",
        timeout_ms: int | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """Ingest one final transcription, bypassing the batching writer."""
        del timeout_ms, speaker, background
        success = self._ensure_adapter().ingest_final_turn(
            text,
            turn_id=turn_id,
            turn_revision=turn_revision,
        )
        return {"ok": bool(success), "turnId": turn_id, "turnRevision": turn_revision}

    def delete_all(self, *, timeout_ms: int | None = None) -> None:
        """Delete every memory this client owns."""
        del timeout_ms
        self._ensure_adapter().delete_all()

    # ── protocol internals ───────────────────────────────────────────────────

    def _recall(self, params: dict[str, Any]) -> dict:
        self._require_unlocked()
        query = str(params.get("query", "")).strip()
        top_k = params.get("topK")
        hits = self._ensure_adapter().recall(query, top_k=int(top_k) if top_k else None)
        context = "\n".join(f"- {hit.text}" for hit in hits)
        return {"context": context, "hitCount": len(hits)}

    def _observe(self, params: dict[str, Any]) -> dict:
        self._require_unlocked()
        session_id = str(params.get("sessionId", "")).strip() or "default"
        turns = params.get("turns") or []
        if not isinstance(turns, list):
            raise VendorClientError("turns must be a list")
        writer = self._ensure_writer()
        accepted: list[str] = []
        rejected: list[dict[str, str]] = []
        for turn in turns:
            if not isinstance(turn, dict):
                rejected.append({"turnId": "", "reason": "malformed"})
                continue
            turn_id = str(turn.get("turnId", ""))
            result = writer.submit_final_turn(
                str(turn.get("text", "")),
                turn_id=turn_id,
                turn_revision=int(turn.get("revision", 0) or 0),
                session_id=session_id,
            )
            if result.accepted:
                accepted.append(turn_id)
            else:
                rejected.append({"turnId": turn_id, "reason": result.reason})
        return {"accepted": accepted, "rejected": rejected, "pendingTurns": writer.pending(session_id)}

    def _flush(self, params: dict[str, Any]) -> dict:
        self._require_unlocked()
        session_id = str(params.get("sessionId", "")).strip() or None
        return {"batches": int(self._ensure_writer().flush(session_id))}

    def _prefetch(self, params: dict[str, Any], *, final: bool) -> dict:
        """Drive one speculative retrieval tick; returns the block once it is ready."""
        self._require_unlocked()
        session_id = str(params.get("sessionId", "")).strip() or "default"
        stream = self._streams.get(session_id)
        if stream is None:
            stream = self._ensure_adapter().open_prefetch()
            self._streams[session_id] = stream
        turn_id = str(params.get("turnId", ""))
        revision = int(params.get("revision", 0) or 0)
        text = str(params.get("text", ""))
        if final:
            state = self._run(stream.feed_final(turn_id, revision, text))
        else:
            state = self._run(stream.feed_partial(turn_id, revision, text))
        return {
            "context": str(getattr(state, "memory_context", "") or ""),
            "stale": bool(getattr(state, "stale", False)),
        }

    def _pending(self) -> int:
        if self._writer is None:
            return 0
        try:
            return int(self._writer.pending())
        except Exception as exc:  # noqa: BLE001 - health must always answer
            logger.debug("vendor pendingTurns failed: %s", exc)
            return 0

    @staticmethod
    def _cancel_pending_tasks(loop: asyncio.AbstractEventLoop) -> None:
        # Caller holds _loop_lock, so this never runs against a loop another
        # thread is driving.
        """Cancel in-flight work before the loop closes.

        voicemem's stream keeps a speculation task per session; closing the loop
        underneath it logs "Task was destroyed but it is pending" and leaks the
        task's resources.
        """
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        if not pending:
            return
        for task in pending:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

    def _run(self, awaitable: Any) -> Any:
        """Run one backend call on the client's persistent loop, under the deadline.

        voicemem's prefetch stream owns speculation tasks for the life of the
        session, so a fresh ``asyncio.run`` per call would break it (same reason
        the sidecar keeps one loop). ``wait_for`` keeps a wedged stream from
        holding the caller — and with it the voice client's event loop — open
        indefinitely.
        """
        if not inspect.isawaitable(awaitable):
            return awaitable
        deadline = self._deadline_s
        with self._loop_lock:
            if deadline is None:
                return self._event_loop().run_until_complete(awaitable)
            return self._event_loop().run_until_complete(asyncio.wait_for(awaitable, deadline))

    def _event_loop(self) -> asyncio.AbstractEventLoop:
        """The client's persistent loop, created on first use."""
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
        return self._loop

    def _require_unlocked(self) -> None:
        if not self._unlocked:
            raise VendorClientError("memory is locked; unlock the session first")

    def _record_error(self, exc: BaseException) -> None:
        self._last_error = f"{type(exc).__name__}: {exc}"[:200]


__all__ = ["VendorClient", "VendorClientError"]
