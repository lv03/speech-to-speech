"""Direct adapter client for vendor-integrated VoiceMem (no sidecar process)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class VendorClientError(RuntimeError):
    """Raised when the vendor adapter fails."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class VendorClient:
    """Direct client that calls VoiceMemAdapter without spawning a process."""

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
    ) -> None:
        self.memory_root = memory_root
        self.extraction_base_url = extraction_base_url
        self.extraction_model = extraction_model
        self.embedder_base_url = embedder_base_url
        self.vector_store = vector_store
        self.timeout_ms = int(timeout_ms)
        self.background_timeout_ms = max(int(timeout_ms), int(background_timeout_ms))
        self._adapter = None
        self._unlocked = False

    def start(self) -> None:
        """Initialize the vendor adapter."""
        if self._adapter is not None:
            return
        
        # 确保 experiments 在 sys.path 中
        experiments_dir = Path(__file__).resolve().parents[3] / "experiments"
        if experiments_dir.is_dir() and str(experiments_dir) not in sys.path:
            sys.path.insert(0, str(experiments_dir))
        
        try:
            from voicemem.adapter import VoiceMemAdapter
            
            self._adapter = VoiceMemAdapter(
                memory_root=self.memory_root,
                api_key=None,  # 从环境变量读取
                base_url=self.extraction_base_url,
                allow_cloud_extraction=True,  # 已经通过外部检查
            )
            # 设置 embedder
            if self.embedder_base_url:
                import os
                os.environ["S2S_MEMORY_EMBEDDER"] = "qmd"
                os.environ["S2S_MEMORY_EMBEDDER_BASE_URL"] = self.embedder_base_url
            if self.vector_store:
                import os
                os.environ["S2S_MEMORY_VECTOR_STORE"] = self.vector_store
            if self.extraction_model:
                import os
                os.environ["OPENAI_MODEL"] = self.extraction_model
                
        except Exception as exc:
            raise VendorClientError(f"Failed to initialize vendor adapter: {exc}") from exc

    def close(self, *, timeout_ms: int | None = None) -> None:
        """Cleanup adapter resources."""
        if self._adapter is not None:
            try:
                if hasattr(self._adapter, 'flush'):
                    self._adapter.flush()
            except Exception as exc:
                logger.warning("vendor adapter flush failed: %s", exc)
            self._adapter = None

    def health(self) -> dict[str, Any]:
        """Check adapter health."""
        if self._adapter is None:
            self.start()
        
        try:
            # Vendor 模式总是准备好的（直接导入）
            return {
                "ok": True,
                "backend": "voicemem-vendor",
                "backendReady": True,
                "unlocked": self._unlocked,
                "pendingTurns": 0,
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": "voicemem-vendor",
                "backendReady": False,
                "backendError": str(exc),
                "unlocked": False,
                "pendingTurns": 0,
            }

    def set_permission(self, *, unlocked: bool) -> None:
        """Set unlock status."""
        self._unlocked = bool(unlocked)
        if self._adapter is not None:
            try:
                self._adapter.set_permission(lambda: self._unlocked)
            except Exception as exc:
                logger.warning("set_permission failed: %s", exc)

    def recall(
        self,
        query: str,
        *,
        top_k: int | None = None,
        timeout_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Recall memories matching the query."""
        if self._adapter is None:
            self.start()
        
        try:
            hits = self._adapter.recall(query, top_k=top_k)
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
        except Exception as exc:
            logger.warning("recall failed: %s", exc)
            return []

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
        """Ingest a final transcription."""
        if self._adapter is None:
            self.start()
        
        try:
            success = self._adapter.ingest_final_turn(
                text,
                turn_id=turn_id,
                turn_revision=turn_revision,
            )
            return {
                "ok": success,
                "turnId": turn_id,
                "turnRevision": turn_revision,
            }
        except Exception as exc:
            logger.warning("ingest failed: %s", exc)
            return {
                "ok": False,
                "turnId": turn_id,
                "turnRevision": turn_revision,
                "error": str(exc),
            }

    def delete_all(self, *, timeout_ms: int | None = None) -> None:
        """Delete all memories."""
        if self._adapter is None:
            self.start()
        
        try:
            self._adapter.delete_all()
        except Exception as exc:
            raise VendorClientError(f"delete_all failed: {exc}") from exc


__all__ = ["VendorClient", "VendorClientError"]
