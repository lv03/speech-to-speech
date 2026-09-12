"""Offline-first resolution of ModelScope repository snapshots.

``modelscope.snapshot_download`` asks the Hub to list the repository's files
before it returns, even when every file is already on disk: the downloader
reuses the old cache directory but still calls ``list_repo_files`` first. On a
blocked or unreachable ``modelscope.cn`` that call burns five connection
timeouts, so an artifact that is fully cached turns into minutes of stall — and
a caller that cannot continue without the model dies outright. The wake-word
gate killed the whole voice engine exactly this way.

Callers that know which files they need resolve the cached snapshot here and
hand their model loader a filesystem path, so no Hub metadata call happens at
all. The Hub is only consulted when nothing usable is cached, which is the
caller's decision to make, not this module's.

Both cache layouts in the wild are probed:

- ``{root}/models/{owner}--{name}/snapshots/{revision}`` — current SDK, where
  ``{root}`` is ``$MODELSCOPE_CACHE`` or ``~/.cache/modelscope``.
- ``{root}/hub/models/{owner}/{name}/snapshots/{revision}`` — SDK <= 1.37,
  which also escaped dots in the repository name as ``___``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator, Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

#: Cache root override understood by ModelScope itself.
CACHE_ENV = "MODELSCOPE_CACHE"

_DEFAULT_CACHE = Path.home() / ".cache" / "modelscope"
_REPO_LAYOUTS = ("models", "hub/models")
#: Revisions tried first when several snapshots of one repository are cached.
_PREFERRED_REVISIONS = ("master", "main")


def cache_roots() -> list[Path]:
    """ModelScope cache roots to probe, override first."""
    roots: list[Path] = []
    override = os.environ.get(CACHE_ENV)
    if override:
        roots.append(Path(override).expanduser())
    if _DEFAULT_CACHE not in roots:
        roots.append(_DEFAULT_CACHE)
    return roots


def missing_files(directory: Path, required_files: Sequence[str]) -> list[str]:
    """Names from *required_files* absent in *directory* (empty when complete)."""
    return [name for name in required_files if not (directory / name).is_file()]


def is_complete_snapshot(directory: Path | None, required_files: Sequence[str]) -> bool:
    """Whether *directory* holds every required file of a model snapshot."""
    return directory is not None and not missing_files(directory, required_files)


def _repository_dir_names(repo_id: str) -> list[Path]:
    """Directory names a repository may use under a cache root, newest first."""
    owner, _, name = repo_id.partition("/")
    if not owner or not name:
        return []
    return [
        Path(f"{owner}--{name}"),
        Path(owner, name),
        Path(owner, name.replace(".", "___")),
    ]


def _ordered_revisions(snapshots_dir: Path) -> Iterator[Path]:
    """Snapshot directories of one repository, default revision first."""
    revisions = sorted(
        (path for path in snapshots_dir.iterdir() if path.is_dir()),
        key=lambda path: (path.name not in _PREFERRED_REVISIONS, path.name),
    )
    yield from revisions


def cached_snapshot_dirs(repo_id: str, roots: Sequence[Path] | None = None) -> Iterator[Path]:
    """Yield every plausible cached snapshot directory for *repo_id*, best first."""
    for root in cache_roots() if roots is None else roots:
        for layout in _REPO_LAYOUTS:
            for repo_dir_name in _repository_dir_names(repo_id):
                snapshots_dir = root / layout / repo_dir_name / "snapshots"
                if snapshots_dir.is_dir():
                    yield from _ordered_revisions(snapshots_dir)


def _sdk_cached_snapshot(repo_id: str) -> Path | None:
    """Ask the SDK for its own cached snapshot without touching the network.

    ``local_files_only=True`` resolves purely from the local cache and never
    creates directories, so this covers layouts this module does not know about
    at the cost of one import.
    """
    try:
        from modelscope import snapshot_download
    except ImportError:
        return None
    try:
        return Path(snapshot_download(repo_id, local_files_only=True))
    except Exception as exc:  # noqa: BLE001 - a miss is a normal outcome here
        logger.debug("ModelScope offline resolution failed for %s: %s", repo_id, exc)
        return None


def find_cached_snapshot(
    repo_id: str,
    required_files: Sequence[str],
    *,
    roots: Sequence[Path] | None = None,
) -> Path | None:
    """Return a complete cached snapshot of *repo_id*, or ``None``.

    A snapshot counts only when it contains every file in *required_files*, so
    a partially downloaded or older cache entry is never handed to a model
    loader. Nothing here touches the network.
    """
    for candidate in cached_snapshot_dirs(repo_id, roots=roots):
        if is_complete_snapshot(candidate, required_files):
            return candidate
    sdk_candidate = _sdk_cached_snapshot(repo_id)
    if is_complete_snapshot(sdk_candidate, required_files):
        return sdk_candidate
    return None
