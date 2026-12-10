"""
Resumable segment checkpoints and unbounded cap helpers for video recording.

Pure functions handle key computation, cap resolution, and combined resume
progress; thin I/O helpers manage checkpoint directories under
`<temp_storage_dir>/checkpoints/<key>/segments/`, seek restoration on resume,
and final segment concatenation.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

import imageio_ffmpeg

from app.config import get_settings
from app.services.file_security import remove_unsafe_file, scan_file_for_threats
from app.services.checkpoint_store import (
    checkpoint_dir_for,
    is_manifest_stale,
    read_manifest,
    remove_checkpoint,
    update_checkpoint_manifest,
    valid_recording_segments,
    write_manifest_atomic,
)
from app.services.scraper.media import _validate_mp4
from app.services.video_utils import ensure_min_quality

logger = logging.getLogger("VideoScraper")
DEFAULT_RECORD_SEGMENT_SECONDS = 1800  # 30-minute checkpoint increments


def should_enable_recording_checkpoint(
    duration_s: float | None,
    min_duration_s: int = DEFAULT_RECORD_SEGMENT_SECONDS,
) -> bool:
    """Only checkpoint videos longer than `min_duration_s` (30 mins by default)."""
    if duration_s is None or duration_s <= 0:
        return True
    return float(duration_s) > float(min_duration_s)


def resolve_recording_cap(
    duration_s: float | None,
    max_record_seconds: int | None,
    pad_s: int = 2,
) -> int | None:
    """Compute recording cap in seconds, preserving unbounded capture when max_record_seconds is None."""
    target = math.ceil(float(duration_s) + pad_s) if duration_s and duration_s > 0 else None
    if target is not None and max_record_seconds is not None:
        return max(1, min(target, max_record_seconds))
    if target is not None:
        return max(1, target)
    return max_record_seconds


def compute_recording_progress(
    base_recorded_s: float,
    session_elapsed_s: float,
    total_duration_s: float | None,
    session_cap_s: int | None,
) -> int:
    """Compute overall 0..99 progress accounting for previously checkpointed duration."""
    total_done = max(0.0, float(base_recorded_s) + float(session_elapsed_s))
    target = float(total_duration_s) if total_duration_s and total_duration_s > 0 else None
    if target is None and session_cap_s and session_cap_s > 0:
        target = float(base_recorded_s) + float(session_cap_s)
    if not target or target <= 0:
        return min(95, max(1, int(total_done // 10)))
    return min(99, max(0, int((total_done / target) * 100)))


def normalize_recording_url(url: str) -> str:
    """Strip URL fragment so recording checkpoints key consistently on the video page URL."""
    parsed = urlparse((url or "").strip())
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.params, parsed.query, ""))


def compute_recording_checkpoint_key(url: str) -> str:
    """Build a deterministic safe directory key for a URL's recording checkpoint."""
    digest = hashlib.sha256(normalize_recording_url(url).encode("utf-8")).hexdigest()[:28]
    return f"rec_{digest}"


def prepare_recording_checkpoint(
    *,
    temp_storage_dir: str,
    url: str,
    job_id: str,
    ttl_seconds: int,
    category: str = "",
    referer: Optional[str] = None,
    title_hint: Optional[str] = None,
    thumbnail_hint: Optional[str] = None,
    create_if_missing: bool = True,
    now: Optional[float] = None,
) -> tuple[Path, dict[str, Any], bool]:
    """Load an existing non-stale recording checkpoint or prepare a fresh manifest.

    When ``create_if_missing`` is False, nothing is written to disk until the
    first 30-minute segment is actually flushed via ``append_recording_segment``.
    """
    current_time = now if now is not None else time.time()
    checkpoint_key = compute_recording_checkpoint_key(url)
    ckpt_dir = checkpoint_dir_for(temp_storage_dir, checkpoint_key)
    existing = read_manifest(ckpt_dir)

    if (
        existing
        and str(existing.get("kind") or "") == "recording"
        and not is_manifest_stale(existing, now=current_time, ttl_seconds=ttl_seconds)
    ):
        segs = valid_recording_segments(ckpt_dir, existing.get("segments"))
        if segs:
            recorded_s = round(sum(float(s.get("duration_s") or 0.0) for s in segs), 3)
            last_ct = max([float(s.get("end_s") or 0.0) for s in segs], default=0.0)
            existing["job_id"] = job_id
            existing["status"] = "in_progress"
            existing["error"] = None
            existing["segments"] = segs
            existing["recorded_seconds"] = recorded_s
            existing["last_media_time_s"] = last_ct
            existing["updated_at"] = current_time
            existing["expires_at"] = current_time + ttl_seconds
            write_manifest_atomic(ckpt_dir, existing)
            (ckpt_dir / "segments").mkdir(parents=True, exist_ok=True)
            return ckpt_dir, existing, True

    remove_checkpoint(ckpt_dir)
    manifest: dict[str, Any] = {
        "kind": "recording",
        "checkpoint_key": checkpoint_key,
        "job_id": job_id,
        "url": url,
        "category": category,
        "referer": referer,
        "title_hint": title_hint,
        "thumbnail_hint": thumbnail_hint,
        "status": "in_progress",
        "error": None,
        "duration_s": None,
        "recorded_seconds": 0.0,
        "last_media_time_s": 0.0,
        "segments": [],
        "created_at": current_time,
        "updated_at": current_time,
        "expires_at": current_time + ttl_seconds,
    }
    if create_if_missing:
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        (ckpt_dir / "segments").mkdir(parents=True, exist_ok=True)
        write_manifest_atomic(ckpt_dir, manifest)
    return ckpt_dir, manifest, False


def append_recording_segment(
    ckpt_dir: Path,
    manifest: dict[str, Any],
    *,
    segment_path: Path,
    start_s: float,
    end_s: float,
    duration_s: float,
    ttl_seconds: int,
    duration_hint_s: float | None = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Validate and append a finished MP4 segment into the recording checkpoint manifest."""
    if not segment_path.is_file() or segment_path.stat().st_size <= 1_024:
        raise ValueError(f"Segment file missing or too small: {segment_path}")

    segments = list(manifest.get("segments") or [])
    seg_dur = round(max(0.1, float(duration_s)), 3)
    segments.append({
        "file": segment_path.name,
        "start_s": round(max(0.0, float(start_s)), 3),
        "end_s": round(max(0.0, float(end_s)), 3),
        "duration_s": seg_dur,
    })
    recorded_total = round(sum(float(s.get("duration_s") or 0.0) for s in segments), 3)
    last_ct = max(float(end_s), float(manifest.get("last_media_time_s") or 0.0))
    updates: dict[str, Any] = {
        "segments": segments,
        "recorded_seconds": recorded_total,
        "last_media_time_s": round(last_ct, 3),
    }
    if duration_hint_s and duration_hint_s > 0:
        updates["duration_s"] = round(float(duration_hint_s), 3)
    return update_checkpoint_manifest(
        ckpt_dir, manifest, ttl_seconds=ttl_seconds, now=now, **updates
    )


def finalize_recording_segments(
    ckpt_dir: Path,
    manifest: dict[str, Any],
    storage_dir: str,
) -> str | None:
    """Assemble checkpointed MP4 segments into the final temp_storage serving URL."""
    settings = get_settings()
    segs = valid_recording_segments(ckpt_dir, manifest.get("segments"))
    if not segs:
        return None

    seg_paths = [ckpt_dir / "segments" / s["file"] for s in segs]
    os.makedirs(storage_dir, exist_ok=True)
    out_path = os.path.join(storage_dir, f"{uuid.uuid4().hex}.mp4")

    if len(seg_paths) == 1:
        shutil.copy2(seg_paths[0], out_path)
    else:
        list_path = ckpt_dir / "segments" / "concat.txt"
        lines = []
        for p in seg_paths:
            safe_p = str(p).replace("'", "'\\''")
            lines.append(f"file '{safe_p}'")
        list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        copy_cmd = [
            ffmpeg_exe, "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(list_path),
            "-c", "copy",
            "-movflags", "+faststart",
            out_path,
        ]
        res = subprocess.run(copy_cmd, capture_output=True, text=True, timeout=600)
        if res.returncode != 0 or not _validate_mp4(out_path):
            logger.warning("[Checkpoint] Stream-copy concat failed; re-encoding segments cleanly.")
            reencode_cmd = [
                ffmpeg_exe, "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(list_path),
                "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                out_path,
            ]
            res = subprocess.run(reencode_cmd, capture_output=True, text=True, timeout=1800)
            if res.returncode != 0:
                logger.error(f"[Checkpoint] Segment concat failed: {res.stderr[-300:]}")
                return None

    final_path = ensure_min_quality(out_path)
    if not _validate_mp4(final_path):
        logger.warning(f"[Checkpoint] Combined MP4 failed validation: {os.path.basename(final_path)}")
        return None
    sec = scan_file_for_threats(final_path, expected_kind="media")
    if not sec.safe:
        remove_unsafe_file(final_path, sec)
        return None
    return f"{settings.base_url}/temp_storage/{os.path.basename(final_path)}"


async def seek_video_to_checkpoint(
    target_frame: Any,
    main_selector: str,
    resume_from_s: float,
) -> float | None:
    """Seek active player cleanly to `resume_from_s`; returns achieved timestamp or None if seek failed."""
    if resume_from_s <= 2.0:
        return None
    try:
        achieved = await target_frame.evaluate(f'''async () => {{
            const v = document.querySelector({repr(main_selector)}) || document.querySelector('video');
            if (!v) return null;
            const target = {float(resume_from_s)};
            if (typeof window.jwplayer === 'function') {{
                try {{ window.jwplayer().seek(target); }} catch (_) {{}}
            }}
            try {{ v.currentTime = target; }} catch (_) {{}}
            if (v.paused) {{
                try {{ await v.play(); }} catch (_) {{}}
            }}
            const deadline = Date.now() + 6000;
            while (Date.now() < deadline) {{
                if (!v.seeking && v.readyState >= 3 && Math.abs(v.currentTime - target) <= 25) break;
                await new Promise(r => setTimeout(r, 200));
            }}
            return Number.isFinite(v.currentTime) ? v.currentTime : null;
        }}''')
        if achieved is not None:
            achieved_f = float(achieved)
            if abs(achieved_f - resume_from_s) > 30.0:
                logger.warning(
                    f"[Checkpoint] Player rejected seek to {resume_from_s:.1f}s (stayed at {achieved_f:.1f}s); "
                    "re-recording from start to avoid duplicate footage."
                )
                return None
            logger.info(
                f"[Checkpoint] Resumed player playback at ct={achieved_f:.2f}s "
                f"(checkpoint target={resume_from_s:.2f}s)."
            )
            return achieved_f
    except Exception as exc:
        logger.warning(f"[Checkpoint] Seek to {resume_from_s:.1f}s failed: {exc}")
    return None
