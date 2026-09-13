"""Fail-closed provider around the memory backend.

The voice loop calls this, never voicemem. Every method swallows backend
failures into a logged warning and a safe default (empty context, no injection),
because a memory outage must never break a conversation.

That contract is why the guards below catch broad exceptions rather than just
``SidecarError``: a client that fails in a way nobody anticipated — as the
vendor client did when its protocol surface was incomplete — must degrade
memory, not tear down the live session.
"""

from __future__ import annotations

import atexit
import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any

from .config import MemoryConfig
from .injection import DEFAULT_MAX_CHARS, InjectionDecision, build_injection
from .sidecar_client import SidecarClient
from .vendor_client import VendorClient

#: Either boundary: the sidecar child process, or the in-process vendor client.
MemoryClient = SidecarClient | VendorClient

logger = logging.getLogger(__name__)


class MemoryProviderError(RuntimeError):
    """Raised only for programmer errors (bad config), never for outages."""


class MemoryProviderTimeout(RuntimeError):
    """One client call exceeded its budget and was abandoned.

    The call may still be running inside the backend; what matters is that the
    caller (the voice client's event loop) gets control back on time.
    """


#: Memory calls run in this pool so a wedged backend cannot pin the caller.
_DEADLINE_POOL_WORKERS = 2

#: Reads are speculative: the voice client only waits a couple of seconds for
#: them, so letting one run for the full interactive budget (30s by default)
#: just keeps the pool and the backend's event loop busy with work whose result
#: nobody wants. Measured here: a read that overran its 15s LLM timeout was
#: retried to ~30s, so every turn had an abandoned read still running.
_PREFETCH_MAX_TIMEOUT_MS = 4000


class MemoryProvider:
    """Prefetch, observe and inject; disabled by default."""

    def __init__(
        self,
        config: MemoryConfig,
        *,
        client: MemoryClient | None = None,
        client_factory: Callable[[], MemoryClient] | None = None,
    ) -> None:
        config.validate()
        self._config = config
        self._unlocked = False
        self._degraded_reason = ""
        self._client = client
        self._client_factory = client_factory or self._default_client_factory
        self._deadline_pool: ThreadPoolExecutor | None = None
        #: Guards the speculative read path: one partial prefetch per session at a
        #: time, and stale ones are dropped instead of queued.
        self._prefetch_locks: dict[str, threading.Lock] = {}
        self._prefetch_locks_guard = threading.Lock()
        self._max_chars = int(config.max_context_chars or DEFAULT_MAX_CHARS)
        # The sidecar is a child process; make sure it is stopped even when the
        # session never started (e.g. the voice engine exits right after boot).
        atexit.register(self.close)

    # ── lifecycle ────────────────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def unlocked(self) -> bool:
        return self._unlocked

    @property
    def degraded_reason(self) -> str:
        return self._degraded_reason

    def start(self) -> bool:
        """Spawn the sidecar and verify it answers. Returns False when degraded."""
        if not self.enabled:
            return False
        try:
            health = self._call("health", lambda: self._ensure_client().health())
            self._ensure_client().set_permission(unlocked=False)
            if health.get("backendReady") is False:
                # The sidecar is up but its embedding backend is not: report the
                # reason instead of pretending memory works.
                self._degraded_reason = str(health.get("backendError") or "memory backend is not ready")[:200]
                return False
            self._degraded_reason = "" if health.get("ok") else str(health.get("warning") or "unhealthy")
            return bool(health.get("ok"))
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade("start", exc)
            return False

    def set_unlocked(self, unlocked: bool) -> None:
        """Mirror the voiceprint/security gate into the sidecar."""
        self._unlocked = bool(unlocked)
        if not self.enabled:
            return
        try:
            self._ensure_client().set_permission(unlocked=self._unlocked)
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade("set_permission", exc)

    def close(self) -> None:
        try:
            atexit.unregister(self.close)
        except Exception:  # pragma: no cover - unregister is best effort
            pass
        pool, self._deadline_pool = self._deadline_pool, None
        if pool is not None:
            # Abandoned calls may still be running; never wait for them.
            pool.shutdown(wait=False, cancel_futures=True)
        if self._client is not None:
            try:
                self._client.close()
            except Exception as exc:  # noqa: BLE001 - close must never raise
                logger.warning("memory backend close failed: %s", exc)
            finally:
                self._client = None
        self._unlocked = False

    # ── read path ────────────────────────────────────────────────────────────

    def prefetch_partial(self, *, session_id: str, turn_id: str, revision: int, text: str,
                         budget_ms: int | None = None) -> str:
        return self._prefetch("prefetch_partial", session_id, turn_id, revision, text, budget_ms=budget_ms)

    def prefetch_final(self, *, session_id: str, turn_id: str, revision: int, text: str,
                       budget_ms: int | None = None) -> str:
        return self._prefetch("prefetch_final", session_id, turn_id, revision, text, budget_ms=budget_ms)

    def build_injection(self, context: str, *, is_user_turn: bool = True) -> InjectionDecision:
        return build_injection(
            context,
            enabled=self.enabled,
            unlocked=self._unlocked,
            is_user_turn=is_user_turn,
            max_chars=self._max_chars,
        )

    # ── write path ───────────────────────────────────────────────────────────

    def observe(self, *, session_id: str, turns: Iterable[Mapping[str, Any]]) -> dict:
        """Queue final turns for batched extraction. Never blocks on extraction."""
        if not (self.enabled and self._unlocked):
            return {"accepted": [], "rejected": [], "pendingTurns": 0}
        payload = [
            {
                "turnId": str(turn.get("turn_id", turn.get("turnId", ""))),
                "revision": int(turn.get("turn_revision", turn.get("revision", 0)) or 0),
                "text": str(turn.get("text", "")),
            }
            for turn in turns
        ]
        try:
            return self._call(
                "observe",
                lambda: self._ensure_client().request("observe", {"sessionId": session_id, "turns": payload}),
            )
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade("observe", exc)
            return {"accepted": [], "rejected": [], "pendingTurns": 0}

    def flush(self, *, session_id: str | None = None) -> int:
        if not (self.enabled and self._unlocked):
            return 0
        params = {"sessionId": session_id} if session_id else {}
        try:
            result = self._call(
                "flush",
                lambda: self._ensure_client().request(
                    "flush", params, timeout_ms=self._config.background_timeout_ms
                ),
                timeout_ms=self._config.background_timeout_ms,
            )
            return int(result.get("batches", 0))
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade("flush", exc)
            return 0

    def health(self) -> dict:
        if not self.enabled:
            return {"ok": True, "backend": "off"}
        try:
            payload = dict(self._call("health", lambda: self._ensure_client().health()))
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade("health", exc)
            return {"ok": False, "backend": "voicemem", "warning": self._degraded_reason}
        if self._degraded_reason:
            # The client may still answer health while turns are failing: report
            # the live degradation instead of a stale "ok".
            payload["ok"] = False
            payload["warning"] = self._degraded_reason
        return payload

    # ── internals ────────────────────────────────────────────────────────────

    def _prefetch(self, method: str, session_id: str, turn_id: str, revision: int, text: str,
                  *, budget_ms: int | None = None) -> str:
        if not (self.enabled and self._unlocked):
            return ""
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        final = method == "prefetch_final"
        lock = self._prefetch_lock(session_id)
        if not final and not lock.acquire(blocking=False):
            # A partial arrives on every transcription delta; the previous one is
            # still running, and its answer is already stale.
            logger.debug("memory %s skipped: a speculative read is still running", method)
            return ""
        if final:
            lock.acquire()
        try:
            return self._prefetch_with_budget(method, session_id, turn_id, revision, cleaned,
                                              final=final, budget_ms=budget_ms)
        finally:
            lock.release()

    def _prefetch_lock(self, session_id: str) -> threading.Lock:
        with self._prefetch_locks_guard:
            lock = self._prefetch_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._prefetch_locks[session_id] = lock
            return lock

    def _prefetch_with_budget(
        self,
        method: str,
        session_id: str,
        turn_id: str,
        revision: int,
        cleaned: str,
        *,
        final: bool,
        budget_ms: int | None = None,
    ) -> str:
        # 调用方可以**收紧**预算（本地链路的 LLM 请求就等在这一次读上，多等 100ms
        # 用户就多听 100ms 静音），但绝不能放宽：读路径的天花板始终是
        # ``min(interactive_timeout_ms, _PREFETCH_MAX_TIMEOUT_MS)``。
        cap_ms = min(self._config.interactive_timeout_ms, _PREFETCH_MAX_TIMEOUT_MS)
        budget_ms = cap_ms if budget_ms is None else max(1, min(int(budget_ms), cap_ms))
        try:
            result = self._call(
                method,
                lambda: self._ensure_client().request(
                    method,
                    {
                        "sessionId": session_id,
                        "turnId": turn_id,
                        "revision": int(revision),
                        "text": cleaned,
                    },
                    timeout_ms=budget_ms,
                ),
                timeout_ms=budget_ms,
            )
            self._degraded_reason = ""
            return str(result.get("context", ""))[: self._max_chars]
        except Exception as exc:  # noqa: BLE001 - a memory outage must never raise
            self._degrade(method, exc)
            return ""

    def _ensure_client(self):
        """Return the sidecar client or the in-process vendor client."""
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _call(self, method: str, fn: Callable[[], Any], *, timeout_ms: int | None = None) -> Any:
        """Run one client call with a hard deadline.

        Memory work is best-effort, so a call that overruns its budget is
        abandoned: raising here lets the existing degrade paths record it and
        answer the turn without memory. Without this, one slow call (a wedged
        prefetch stream, a stuck HTTP retry) blocked the voice client for as
        long as the backend felt like it — which is how an unanswered tool call
        once left a session permanently mute.
        """
        budget_ms = timeout_ms if timeout_ms is not None else self._config.interactive_timeout_ms
        budget_s = max(0.001, float(budget_ms) / 1000.0)
        if self._deadline_pool is None:
            self._deadline_pool = ThreadPoolExecutor(
                max_workers=_DEADLINE_POOL_WORKERS,
                thread_name_prefix="s2s-memory",
            )
        future = self._deadline_pool.submit(fn)
        try:
            return future.result(timeout=budget_s)
        except FutureTimeoutError as exc:
            future.cancel()
            raise MemoryProviderTimeout(
                f"memory {method} exceeded its {budget_ms} ms budget"
            ) from exc

    def _default_client_factory(self):
        """Create the client the configured mode calls for."""
        if self._config.is_vendor_mode:
            # Source-integrated mode: drive the adapter in this process.
            return VendorClient(
                memory_root=str(self._config.memory_root),
                extraction_base_url=str(self._config.extraction_base_url),
                extraction_model=self._config.extraction_model,
                embedder_base_url=self._config.embedder_base_url,
                vector_store=self._config.vector_store,
                timeout_ms=self._config.interactive_timeout_ms,
                background_timeout_ms=self._config.background_timeout_ms,
            )
        else:
            # Sidecar mode (kept for installations that pin an isolated venv).
            assert self._config.sidecar_python and self._config.sidecar_script
            return SidecarClient(
                self._config.sidecar_python,
                [
                    self._config.sidecar_script,
                    "--memory-root",
                    str(self._config.memory_root),
                    "--backend",
                    self._config.sidecar_backend,
                ],
                env=self._config.child_env(),
                timeout_ms=self._config.interactive_timeout_ms,
                background_timeout_ms=self._config.background_timeout_ms,
            )

    def _degrade(self, method: str, exc: BaseException) -> None:
        self._degraded_reason = f"{method}: {exc}"[:200]
        error_type = "vendor" if self._config.is_vendor_mode else "sidecar"
        logger.warning("memory %s %s failed: %s", error_type, method, exc)


__all__ = ["MemoryProvider", "MemoryProviderError", "MemoryProviderTimeout"]
