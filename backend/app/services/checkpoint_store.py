"""Resumable enhancement checkpoints with TTL expiration and startup stale cleanup."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from app.logging_utils import log_suppressed

logger = logging.getLogger("CheckpointStore")

CHECKPOINTS_SUBDIR = "checkpoints"
MANIFEST_FILENAME = "manifest.json"
CHECKPOINT_TERMINAL_STATUSES = ("done", "cancelled")
_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
_FINGERPRINT_WINDOW = 512 * 1024  # 512 KiB head + tail


@dataclass
class CleanupReport:
    removed_checkpoints: list[str] = field(default_factory=list)
    removed_temp_entries: list[str] = field(default_factory=list)
    resumable_manifests: list[dict[str, Any]] = field(default_factory=list)


def checkpoints_root(temp_storage_dir: str) -> Path:
    return Path(temp_storage_dir) / CHECKPOINTS_SUBDIR


def checkpoint_dir_for(temp_storage_dir: str, checkpoint_key: str) -> Path:
    if not _SAFE_KEY_RE.fullmatch(checkpoint_key or ""):
        raise ValueError(f"Invalid checkpoint key: {checkpoint_key!r}")
    return checkpoints_root(temp_storage_dir) / checkpoint_key


def manifest_path_for(ckpt_dir: Path) -> Path:
    return ckpt_dir / MANIFEST_FILENAME


def compute_checkpoint_key(
    input_path: str,
    *,
    strategy: str,
    target_height: int,
    restore_audio: bool,
    chunk_duration: int,
) -> str:
    """Build a fast deterministic content+settings key for resumable checkpoints."""
    hasher = hashlib.sha256()
    stat = os.stat(input_path)
    hasher.update(f"{stat.st_size}:{strategy}:{target_height}:{restore_audio}:{chunk_duration}".encode("utf-8"))

    with open(input_path, "rb") as f:
        if stat.st_size <= _FINGERPRINT_WINDOW * 2:
            hasher.update(f.read())
        else:
            hasher.update(f.read(_FINGERPRINT_WINDOW))
            f.seek(-_FINGERPRINT_WINDOW, os.SEEK_END)
            hasher.update(f.read(_FINGERPRINT_WINDOW))
    return hasher.hexdigest()[:32]


def read_manifest(ckpt_dir: Path) -> Optional[dict[str, Any]]:
    path = manifest_path_for(ckpt_dir)
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        log_suppressed(logger, f"Could not read checkpoint manifest {path}", exc)
        return None


def write_manifest_atomic(ckpt_dir: Path, data: dict[str, Any]) -> None:
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    target = manifest_path_for(ckpt_dir)
    tmp = ckpt_dir / f".{MANIFEST_FILENAME}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, target)


def is_manifest_stale(
    manifest: Optional[dict[str, Any]],
    *,
    now: float,
    ttl_seconds: int,
) -> bool:
    """Return True if a checkpoint manifest is terminal, malformed, or past its TTL."""
    if not isinstance(manifest, dict):
        return True
    status = str(manifest.get("status") or "").lower()
    if status in CHECKPOINT_TERMINAL_STATUSES:
        return True

    updated_at = manifest.get("updated_at")
    expires_at = manifest.get("expires_at")
    if not isinstance(updated_at, (int, float)) or not isinstance(expires_at, (int, float)):
        return True

    if now >= float(expires_at):
        return True
    if (now - float(updated_at)) >= ttl_seconds:
        return True
    return False


def valid_recording_segments(
    ckpt_dir: Path,
    recorded_segments: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Verify recorded MP4 segment files exist cleanly inside `<ckpt_dir>/segments`."""
    seg_dir = ckpt_dir / "segments"
    valid: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in recorded_segments or ():
        if not isinstance(item, dict):
            continue
        fname = os.path.basename(str(item.get("file") or ""))
        if not fname or fname in seen:
            continue
        seg_path = seg_dir / fname
        if seg_path.is_file() and seg_path.stat().st_size > 1_024:
            seen.add(fname)
            valid.append({
                "file": fname,
                "start_s": float(item.get("start_s") or 0.0),
                "end_s": float(item.get("end_s") or 0.0),
                "duration_s": float(item.get("duration_s") or 0.0),
            })
    return valid


def valid_completed_chunks(
    ckpt_dir: Path,
    total_chunks: int,
    recorded_chunks: list[int] | None = None,
) -> list[int]:
    """Verify recorded chunk outputs still exist cleanly on disk with non-zero bytes."""
    enhanced_dir = ckpt_dir / "enhanced"
    candidates = recorded_chunks if recorded_chunks is not None else list(range(total_chunks))
    valid: list[int] = []
    seen: set[int] = set()
    for idx in candidates:
        if not isinstance(idx, int) or idx < 0 or idx >= total_chunks or idx in seen:
            continue
        chunk_file = enhanced_dir / f"enhanced_chunk_{idx:04d}.mp4"
        if chunk_file.is_file() and chunk_file.stat().st_size > 0:
            seen.add(idx)
            valid.append(idx)
    return sorted(valid)


def remove_checkpoint(ckpt_dir: Path) -> None:
    shutil.rmtree(ckpt_dir, ignore_errors=True)


def prepare_checkpoint(
    *,
    temp_storage_dir: str,
    checkpoint_key: str,
    job_id: str,
    input_path: str,
    strategy: str,
    title: Optional[str],
    cleanup_input: bool,
    fps: float,
    duration: float,
    width: int,
    height: int,
    target_height: int,
    chunk_duration: int,
    ttl_seconds: int,
    now: Optional[float] = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Create or resume a non-stale checkpoint directory for an enhance job.

    Returns (ckpt_dir, manifest, resumed_existing).
    """
    current_time = now if now is not None else time.time()
    ckpt_dir = checkpoint_dir_for(temp_storage_dir, checkpoint_key)
    existing = read_manifest(ckpt_dir)

    if existing and not is_manifest_stale(existing, now=current_time, ttl_seconds=ttl_seconds):
        existing_source = str(existing.get("source_path") or "")
        if not (existing_source and os.path.isfile(existing_source) and os.path.getsize(existing_source) > 0):
            if os.path.isfile(input_path) and os.path.getsize(input_path) > 0:
                existing_source = _persist_source_copy(ckpt_dir, input_path)
            else:
                existing_source = ""
        if existing_source:
            existing["job_id"] = job_id
            existing["source_path"] = existing_source
            existing["status"] = "in_progress"
            existing["error"] = None
            existing["updated_at"] = current_time
            existing["expires_at"] = current_time + ttl_seconds
            if title and not existing.get("title"):
                existing["title"] = title
            write_manifest_atomic(ckpt_dir, existing)
            return ckpt_dir, existing, True

    # Reset stale/missing checkpoint cleanly
    remove_checkpoint(ckpt_dir)
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "chunks").mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "enhanced").mkdir(parents=True, exist_ok=True)

    source_path = _persist_source_copy(ckpt_dir, input_path) if cleanup_input else input_path
    manifest: dict[str, Any] = {
        "job_id": job_id,
        "checkpoint_key": checkpoint_key,
        "strategy": strategy,
        "title": title,
        "filename": title or os.path.basename(input_path),
        "cleanup_input": cleanup_input,
        "source_path": source_path,
        "status": "in_progress",
        "error": None,
        "audio_state": "pending",
        "split_done": False,
        "total_chunks": 0,
        "completed_chunks": [],
        "fps": fps,
        "duration": duration,
        "width": width,
        "height": height,
        "target_height": target_height,
        "chunk_duration": chunk_duration,
        "created_at": current_time,
        "updated_at": current_time,
        "expires_at": current_time + ttl_seconds,
    }
    write_manifest_atomic(ckpt_dir, manifest)
    return ckpt_dir, manifest, False


def _persist_source_copy(ckpt_dir: Path, input_path: str) -> str:
    ext = os.path.splitext(input_path)[1] or ".mp4"
    dest = ckpt_dir / f"source_input{ext}"
    if dest.is_file() and dest.stat().st_size > 0:
        return str(dest)
    try:
        os.link(input_path, dest)
    except OSError:
        shutil.copy2(input_path, dest)
    return str(dest)


def update_checkpoint_manifest(
    ckpt_dir: Path,
    manifest: dict[str, Any],
    *,
    ttl_seconds: int,
    now: Optional[float] = None,
    **updates: Any,
) -> dict[str, Any]:
    current_time = now if now is not None else time.time()
    manifest.update(updates)
    manifest["updated_at"] = current_time
    manifest["expires_at"] = current_time + ttl_seconds
    write_manifest_atomic(ckpt_dir, manifest)
    return manifest


def _extract_temp_filename(url_or_path: Optional[str]) -> Optional[str]:
    if not url_or_path:
        return None
    text = url_or_path.strip()
    if not text:
        return None
    parsed = urlparse(text)
    path = parsed.path or text
    if "/temp_storage/" in path:
        return os.path.basename(path.rstrip("/"))
    if "/" not in text:
        return text
    return os.path.basename(path)


def collect_protected_filenames(
    db_session_factory: Optional[Callable[[], Any]] = None,
) -> set[str]:
    """Gather filenames inside temp_storage currently referenced in videos.db."""
    protected: set[str] = set()
    if db_session_factory is None:
        try:
            from app.db import SessionLocal
            db_session_factory = SessionLocal
        except Exception as exc:
            log_suppressed(logger, "Could not import SessionLocal for protected file scan", exc)
            return protected

    try:
        from app.db import Video
        with db_session_factory() as db:
            for video in db.query(Video.url, Video.thumbnail).all():
                for candidate in (video.url, video.thumbnail):
                    name = _extract_temp_filename(candidate)
                    if name:
                        protected.add(name)
    except Exception as exc:
        log_suppressed(logger, "Could not query Video records during temp cleanup", exc)
    return protected


def _entry_latest_mtime(path: Path) -> float:
    latest = path.stat().st_mtime
    if path.is_dir():
        for root, _, files in os.walk(path):
            root_path = Path(root)
            try:
                latest = max(latest, root_path.stat().st_mtime)
            except OSError:
                pass
            for fn in files:
                try:
                    latest = max(latest, (root_path / fn).stat().st_mtime)
                except OSError:
                    pass
    return latest


def cleanup_stale_storage(
    temp_storage_dir: str,
    *,
    checkpoint_ttl_seconds: int,
    temp_storage_ttl_seconds: int,
    now: Optional[float] = None,
    protected_filenames: Optional[set[str]] = None,
    active_checkpoint_keys: Optional[set[str]] = None,
    remove_orphan_work_dirs: bool = False,
) -> CleanupReport:
    """Remove expired/corrupt checkpoints and stale unreferenced temp files/dirs.

    Non-stale incomplete checkpoints are marked `interrupted` so they can be
    resumed safely after a restart without losing prior chunk progress.
    """
    current_time = now if now is not None else time.time()
    storage_dir = Path(temp_storage_dir)
    report = CleanupReport()
    if not storage_dir.is_dir():
        return report

    protected = set(protected_filenames or ())
    active_keys = set(active_checkpoint_keys or ())
    ckpt_root = checkpoints_root(temp_storage_dir)

    # 1. Sweep checkpoints
    if ckpt_root.is_dir():
        for entry in sorted(ckpt_root.iterdir()):
            if entry.name in active_keys:
                continue
            if not entry.is_dir():
                try:
                    entry.unlink()
                    report.removed_checkpoints.append(entry.name)
                except OSError:
                    pass
                continue

            manifest = read_manifest(entry)
            if is_manifest_stale(manifest, now=current_time, ttl_seconds=checkpoint_ttl_seconds):
                shutil.rmtree(entry, ignore_errors=True)
                report.removed_checkpoints.append(entry.name)
                continue

            assert manifest is not None
            kind = str(manifest.get("kind") or "enhance").lower()
            if kind == "recording":
                valid_segs = valid_recording_segments(entry, manifest.get("segments"))
                if not valid_segs:
                    shutil.rmtree(entry, ignore_errors=True)
                    report.removed_checkpoints.append(entry.name)
                    continue
                if manifest.get("status") == "in_progress":
                    manifest["status"] = "interrupted"
                manifest["segments"] = valid_segs
                manifest["recorded_seconds"] = round(
                    sum(float(s.get("duration_s") or 0.0) for s in valid_segs), 3
                )
                manifest["last_media_time_s"] = max(
                    [float(s.get("end_s") or 0.0) for s in valid_segs],
                    default=float(manifest.get("last_media_time_s") or 0.0),
                )
                write_manifest_atomic(entry, manifest)
                report.resumable_manifests.append(manifest)
                continue

            source_path = str(manifest.get("source_path") or "")
            if not (source_path and os.path.isfile(source_path) and os.path.getsize(source_path) > 0):
                shutil.rmtree(entry, ignore_errors=True)
                report.removed_checkpoints.append(entry.name)
                continue

            if manifest.get("status") == "in_progress":
                manifest["status"] = "interrupted"
                write_manifest_atomic(entry, manifest)

            total_chunks = int(manifest.get("total_chunks") or 0)
            valid_chunks = valid_completed_chunks(entry, total_chunks, manifest.get("completed_chunks"))
            manifest["completed_chunks"] = valid_chunks
            report.resumable_manifests.append(manifest)

            src_name = _extract_temp_filename(source_path)
            if src_name and os.path.dirname(os.path.abspath(source_path)) == os.path.abspath(temp_storage_dir):
                protected.add(src_name)

    # 2. Sweep stale unreferenced files / orphaned work dirs in temp_storage root
    for entry in sorted(storage_dir.iterdir()):
        if entry.name == CHECKPOINTS_SUBDIR:
            continue
        if entry.name in protected:
            continue

        try:
            age = current_time - _entry_latest_mtime(entry)
        except OSError:
            continue

        # Orphaned legacy *_work dirs have no active worker on startup -> remove on startup
        # or whenever they exceed temp_storage_ttl_seconds.
        is_orphan_work_dir = remove_orphan_work_dirs and entry.is_dir() and entry.name.endswith("_work")
        is_empty_file = entry.is_file() and entry.stat().st_size == 0
        if is_orphan_work_dir or age >= temp_storage_ttl_seconds or (is_empty_file and age >= 60):
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
                report.removed_temp_entries.append(entry.name)
            except OSError as exc:
                log_suppressed(logger, f"Could not remove stale temp entry {entry}", exc)

    return report
