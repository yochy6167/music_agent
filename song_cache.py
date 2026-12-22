"""Downloaded songs on the player's disk: checking a download, and cleaning up.

Songs uploaded to our server are downloaded once and kept. Two things keep that
safe over months on an SD card:

* A download counts only when it is whole: the size the server announced and,
  when the server sends one, the SHA-256 (X-Content-SHA256) must match. The
  marker next to the file (<file>.complete) records both, so a cut or damaged
  file is never taken for a cached song.
* The cache never fills the disk: it keeps under a size limit (by default half
  of the space it could use, at most 20GB), always leaves free space for the
  system, drops songs not played for a month, and removes leftovers of broken
  downloads. Songs that play now or soon are never removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

AUTO_SHARE = 0.5  # of (free space + what the cache already holds)
AUTO_MAX_BYTES = 20 * 1024**3
AUTO_MIN_BYTES = 500 * 1024**2
STALE_PART_S = 6 * 3600
# A file that just got its final name may not have its marker yet
FRESH_GRACE_S = 600


def _env_mb(name: str) -> Optional[int]:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw or raw == "auto":
        return None
    try:
        return max(0, int(float(raw))) * 1024 * 1024
    except ValueError:
        return None


def configured_max_bytes() -> Optional[int]:
    """SONG_CACHE_MAX_MB if set to a number; None means automatic."""
    return _env_mb("SONG_CACHE_MAX_MB")


def min_free_bytes() -> int:
    value = _env_mb("SONG_CACHE_MIN_FREE_MB")
    return 1500 * 1024 * 1024 if value is None else value


def max_age_days() -> float:
    try:
        return float(os.environ.get("SONG_CACHE_MAX_AGE_DAYS", "30") or 30)
    except ValueError:
        return 30.0


def marker_path(path: Path) -> Path:
    return Path(str(path) + ".complete")


def write_marker(path: Path, size: int, sha256: Optional[str]) -> None:
    data = {"size": int(size), "sha256": sha256, "at": int(time.time())}
    tmp = Path(str(marker_path(path)) + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, marker_path(path))


def read_marker(path: Path) -> Optional[dict]:
    """The marker's data; {} for an old plain "ok" marker; None when there is none."""
    try:
        raw = marker_path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return {}


def is_complete(path: Path) -> bool:
    """A whole, checked download (the size on disk is the size that was checked)."""
    marker = read_marker(path)
    if marker is None:
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= 0:
        return False
    expected = marker.get("size")
    return not isinstance(expected, int) or expected == size


def forget(path: Path, *, with_part: bool = True) -> None:
    """Remove a cached song, its marker and (unless told not to) its unfinished download."""
    items = [path, marker_path(path)] + ([Path(str(path) + ".part")] if with_part else [])
    for item in items:
        try:
            item.unlink()
        except OSError:
            pass


class DownloadCheck:
    """Hashes the bytes as they are written, then judges the result."""

    def __init__(self, expected_size: Optional[int], expected_sha256: Optional[str]):
        self.expected_size = expected_size
        sha = (expected_sha256 or "").strip().lower()
        self.expected_sha256 = sha if len(sha) == 64 and all(c in "0123456789abcdef" for c in sha) else None
        self._hash = hashlib.sha256()
        self.size = 0

    def update(self, chunk: bytes) -> None:
        self._hash.update(chunk)
        self.size += len(chunk)

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def problem(self) -> Optional[str]:
        if self.size <= 0:
            return "empty download"
        if self.expected_size is not None and self.size != self.expected_size:
            return f"short download ({self.size} of {self.expected_size} bytes)"
        if self.expected_sha256 and self.sha256 != self.expected_sha256:
            return "checksum mismatch (the file arrived damaged)"
        return None


def _disk_free(directory: Path) -> int:
    try:
        return shutil.disk_usage(directory).free
    except OSError:
        return 0


def cache_limit(directory: Path, current_bytes: int) -> int:
    configured = configured_max_bytes()
    if configured is not None:
        return configured
    usable = _disk_free(directory) + current_bytes
    return int(min(AUTO_MAX_BYTES, max(AUTO_MIN_BYTES, usable * AUTO_SHARE)))


def collect_garbage(
    directory: Path,
    patterns: Iterable[str],
    keep: Iterable[Path] = (),
    *,
    now: Optional[float] = None,
) -> dict:
    """Clean the cache; returns what was removed (for the log)."""
    now = time.time() if now is None else now
    keep_set = {Path(p).resolve() for p in keep}
    removed = {"broken": 0, "old": 0, "space": 0, "bytes": 0}
    if not directory.is_dir():
        return removed

    # Leftovers of downloads that never finished
    for part in directory.glob("*.part"):
        try:
            if now - part.stat().st_mtime > STALE_PART_S:
                removed["bytes"] += part.stat().st_size
                part.unlink()
                removed["broken"] += 1
        except OSError:
            pass
    for marker in directory.glob("*.complete"):
        song = Path(str(marker)[: -len(".complete")])
        if not song.exists():
            try:
                marker.unlink()
            except OSError:
                pass

    songs: list[tuple[Path, int, float]] = []
    for pattern in patterns:
        for path in directory.glob(pattern):
            if not path.is_file() or path.suffix in {".part", ".complete", ".tmp"}:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if path.resolve() not in keep_set and now - st.st_mtime > FRESH_GRACE_S and not is_complete(path):
                # A cut or damaged file: it would only be played half
                removed["bytes"] += st.st_size
                forget(path)
                removed["broken"] += 1
                continue
            songs.append((path, st.st_size, st.st_mtime))

    # Not played for a long time (the mtime is touched on every use)
    cutoff = now - max_age_days() * 86400
    still: list[tuple[Path, int, float]] = []
    for path, size, used in songs:
        if used < cutoff and path.resolve() not in keep_set:
            forget(path)
            removed["old"] += 1
            removed["bytes"] += size
        else:
            still.append((path, size, used))

    # Over the size limit, or the disk runs low: least recently used go first
    total = sum(size for _, size, _ in still)
    limit = cache_limit(directory, total)
    floor = min_free_bytes()
    for path, size, _used in sorted(still, key=lambda item: item[2]):
        if total <= limit and _disk_free(directory) >= floor:
            break
        if path.resolve() in keep_set:
            continue
        forget(path)
        total -= size
        removed["space"] += 1
        removed["bytes"] += size

    if removed["broken"] or removed["old"] or removed["space"]:
        logger.info(
            "Song cache cleanup: %d broken, %d unused for %.0f days, %d for space (%.1f MB freed); "
            "cache now %.1f MB of %.1f MB allowed, %.1f GB free on disk",
            removed["broken"], removed["old"], max_age_days(), removed["space"], removed["bytes"] / 1024**2,
            total / 1024**2, limit / 1024**2, _disk_free(directory) / 1024**3,
        )
    return removed
