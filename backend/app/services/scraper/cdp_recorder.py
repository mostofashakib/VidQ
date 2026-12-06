"""
CDP Screencast fallback recorder for cross-origin / CORS-tainted videos.

When `HTMLMediaElement.captureStream()` fails in Chromium with `SecurityError`
on cross-origin `<video>` streams, CDP `Page.startScreencast` captures rendered
compositor frames directly to disk, monitors playback health with
`RecorderWatchTracker`, and encodes a validated MP4 via ffmpeg.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import math
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import imageio_ffmpeg

from app.config import get_settings
from app.services.checkpoint_store import remove_checkpoint
from app.services.scraper.media import _validate_mp4
from app.services.scraper.playback_graph import PlaybackListenerScope, PlaybackState
from app.services.scraper.recorder_watch import (
    CHECK_INTERVAL_S,
    RecorderSnapshot,
    RecorderWatchTracker,
    _probe_frame_health,
    _recover_paused_or_stalled,
    handle_unexpected_recording_events,
    pick_recording_target_frame,
)
from app.services.scraper.recording_checkpoint import (
    DEFAULT_RECORD_SEGMENT_SECONDS,
    append_recording_segment,
    compute_recording_progress,
    finalize_recording_segments,
    resolve_recording_cap,
    should_enable_recording_checkpoint,
)
from app.services.video_utils import ensure_min_quality

logger = logging.getLogger("VideoScraper")
_settings = get_settings()


def build_crop_filter(
    box: dict[str, Any] | None,
    viewport_w: int = 1920,
    viewport_h: int = 1080,
) -> str:
    """Build an ffmpeg `-vf` filter cropping to the player rect and aligning even pixels."""
    even_scale = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    if not isinstance(box, dict):
        return even_scale
    try:
        raw_x = max(0, int(box.get("x", 0)))
        raw_y = max(0, int(box.get("y", 0)))
        raw_w = int(box.get("width", 0))
        raw_h = int(box.get("height", 0))
    except (TypeError, ValueError):
        return even_scale

    w = min(raw_w, max(0, viewport_w - raw_x))
    h = min(raw_h, max(0, viewport_h - raw_y))
    w -= w % 2
    h -= h % 2
    if w < 160 or h < 120:
        return even_scale
    if raw_x == 0 and raw_y == 0 and w >= viewport_w - 4 and h >= viewport_h - 4:
        return even_scale
    return f"crop={w}:{h}:{raw_x}:{raw_y},{even_scale}"


def write_concat_manifest(frames: list[tuple[str, float]], out_dir: str) -> str:
    """Write an ffmpeg ffconcat manifest using measured inter-frame timestamps."""
    manifest_path = os.path.join(out_dir, "frames.txt")
    lines = ["ffconcat version 1.0"]
    for idx, (frame_path, ts) in enumerate(frames):
        safe_path = frame_path.replace("'", "'\\''")
        lines.append(f"file '{safe_path}'")
        if idx + 1 < len(frames):
            dur = max(0.02, min(1.0, frames[idx + 1][1] - ts))
        else:
            dur = 0.04
        lines.append(f"duration {dur:.4f}")
    with open(manifest_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return manifest_path


async def _resolve_player_crop_box(heavy_page: Any, target_frame: Any) -> dict[str, Any] | None:
    """Compute the viewport bounding rect of the active video player (unless fullscreen)."""
    try:
        is_fs = await heavy_page.evaluate("() => !!document.fullscreenElement")
        if is_fs:
            return None
        if target_frame is heavy_page:
            return await heavy_page.evaluate("""() => {
                const vids = Array.from(document.querySelectorAll('video'));
                if (!vids.length) return null;
                const v = vids.reduce((b, c) => (c.offsetWidth * c.offsetHeight) > (b.offsetWidth * b.offsetHeight) ? c : b, vids[0]);
                const r = v.getBoundingClientRect();
                return r.width > 0 ? {x: r.left, y: r.top, width: r.width, height: r.height} : null;
            }""")
        frame_url = getattr(target_frame, "url", "") or ""
        return await heavy_page.evaluate("""(targetUrl) => {
            const iframes = Array.from(document.querySelectorAll('iframe'));
            let match = iframes.find(f => f.src && targetUrl && f.src.split('?')[0] === targetUrl.split('?')[0]);
            if (!match) {
                match = iframes
                    .filter(f => { const r = f.getBoundingClientRect(); return r.width >= 320 && r.height >= 180; })
                    .sort((a, b) => (b.offsetWidth * b.offsetHeight) - (a.offsetWidth * a.offsetHeight))[0];
            }
            if (!match) return null;
            const r = match.getBoundingClientRect();
            return r.width > 0 ? {x: r.left, y: r.top, width: r.width, height: r.height} : null;
        }""", frame_url)
    except Exception:
        return None


def _encode_frames_to_mp4(manifest_path: str, crop_filter: str, mp4_path: str) -> str | None:
    """Encode captured screencast frames into a validated MP4 file."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe, "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", manifest_path,
        "-vf", crop_filter,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-fps_mode", "vfr",
        "-movflags", "+faststart",
        mp4_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if result.returncode != 0:
        logger.error(f"[Screencast] ffmpeg encode failed: {result.stderr[-400:]}")
        return None
    final_path = ensure_min_quality(mp4_path)
    if not _validate_mp4(final_path):
        logger.warning(f"[Screencast] Encoded MP4 failed validation: {os.path.basename(final_path)}")
        return None
    return final_path


async def record_with_cdp_screencast(
    heavy_context: Any,
    heavy_page: Any,
    target_frame: Any,
    main_selector: str,
    actual_record_seconds: int | None,
    max_record_seconds: int | None,
    dom_video_duration: float | None,
    cancel_event: Any,
    progress_callback: Callable[[int], None] | None = None,
    phase_callback: Callable[..., None] | None = None,
    llm_manager: Any | None = None,
    duration_pad_s: int = 2,
    checkpoint_dir: Path | None = None,
    checkpoint_manifest: dict[str, Any] | None = None,
    base_recorded_s: float = 0.0,
    resume_offset_s: float = 0.0,
    segment_seconds: int = DEFAULT_RECORD_SEGMENT_SECONDS,
    ttl_seconds: int | None = None,
    checkpoint_callback: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[bool, bool, str | None]:
    """
    Record a playing cross-origin player via CDP `Page.startScreencast`.
    Periodically flushes MP4 segments into `checkpoint_dir` when provided so
    long recordings stay disk-bounded and can resume from the last position.

    Returns `(was_cancelled, was_stuck, temp_video_url)`.
    """
    settings = _settings
    storage = settings.temp_storage_dir
    os.makedirs(storage, exist_ok=True)
    run_id = uuid.uuid4().hex
    frames_dir = os.path.join(storage, f"{run_id}_frames")
    os.makedirs(frames_dir, exist_ok=True)
    mp4_path = os.path.join(storage, f"{run_id}.mp4")

    frames: list[tuple[str, float]] = []
    state = {"bytes": 0, "visual_hash": None, "index": 0}
    cdp = await heavy_context.new_cdp_session(heavy_page)

    def _on_frame(event: dict[str, Any]) -> None:
        session_id = event.get("sessionId")
        data_b64 = event.get("data") or ""
        if data_b64:
            try:
                raw = base64.b64decode(data_b64)
                idx = state["index"]
                state["index"] = idx + 1
                frame_path = os.path.join(frames_dir, f"frame_{idx:06d}.jpg")
                with open(frame_path, "wb") as f:
                    f.write(raw)
                frames.append((frame_path, time.monotonic()))
                state["bytes"] += len(raw)
                state["visual_hash"] = hashlib.md5(raw).hexdigest()
            except Exception:
                pass
        if session_id is not None:
            asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": session_id}))

    cdp.on("Page.screencastFrame", _on_frame)
    tracker = RecorderWatchTracker(expected_duration_s=dom_video_duration)
    elapsed = 0
    was_cancelled = False
    was_stuck = False
    seg_start_s = resume_offset_s
    last_good_ct = resume_offset_s
    last_flush_elapsed = 0
    effective_ttl = ttl_seconds or settings.enhance_checkpoint_ttl_seconds
    vp = heavy_page.viewport_size or {"width": 1920, "height": 1080}

    async def _flush_segment() -> bool:
        nonlocal seg_start_s, last_flush_elapsed
        if checkpoint_dir is None or checkpoint_manifest is None or len(frames) < 5:
            return False
        seg_frames = list(frames)
        frames.clear()
        seg_idx = len(checkpoint_manifest.get("segments") or [])
        seg_out = checkpoint_dir / "segments" / f"seg_{seg_idx:04d}.mp4"
        seg_out.parent.mkdir(parents=True, exist_ok=True)
        crop_box = await _resolve_player_crop_box(heavy_page, target_frame)
        crop_filter = build_crop_filter(crop_box, vp["width"], vp["height"])
        manifest_path = write_concat_manifest(seg_frames, frames_dir)
        encoded = await asyncio.to_thread(_encode_frames_to_mp4, manifest_path, crop_filter, str(seg_out))
        for frame_file, _ in seg_frames:
            try:
                os.remove(frame_file)
            except OSError:
                pass
        if not encoded:
            return False
        seg_dur = max(0.5, float(elapsed - last_flush_elapsed))
        append_recording_segment(
            checkpoint_dir,
            checkpoint_manifest,
            segment_path=Path(encoded),
            start_s=seg_start_s,
            end_s=last_good_ct,
            duration_s=seg_dur,
            ttl_seconds=effective_ttl,
            duration_hint_s=dom_video_duration,
        )
        if checkpoint_callback:
            checkpoint_callback(checkpoint_manifest)
        logger.info(
            f"[Checkpoint] Saved screencast segment {Path(encoded).name} "
            f"(ct={last_good_ct:.1f}s, saved={checkpoint_manifest.get('recorded_seconds', 0):.1f}s)."
        )
        seg_start_s = last_good_ct
        last_flush_elapsed = elapsed
        return True

    listener_state = PlaybackState(page=heavy_page, llm_manager=llm_manager, action_triggered=True)
    listener_scope = PlaybackListenerScope(listener_state)
    await listener_scope.__aenter__()

    try:
        cap_label = f"{actual_record_seconds}s" if actual_record_seconds is not None else "unlimited"
        await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 85, "everyNthFrame": 1})
        logger.info(f"[Screencast] CDP screencast started (cap={cap_label}).")

        while actual_record_seconds is None or elapsed < actual_record_seconds:
            if cancel_event and cancel_event.is_set():
                was_cancelled = True
                break
            tick = (
                min(CHECK_INTERVAL_S, actual_record_seconds - elapsed)
                if actual_record_seconds is not None
                else CHECK_INTERVAL_S
            )
            await asyncio.sleep(tick)
            elapsed += tick
            if cancel_event and cancel_event.is_set():
                was_cancelled = True
                break

            try:
                target_frame = await handle_unexpected_recording_events(
                    heavy_page, listener_state, target_frame, main_selector, llm_manager
                )
                health = await _probe_frame_health(target_frame, main_selector)
                if health.get("currentTime", -1) < 0:
                    refreshed = await pick_recording_target_frame(heavy_page)
                    if refreshed is not target_frame:
                        target_frame = refreshed
                    if main_selector != "video":
                        main_selector = "video"
                    health = await _probe_frame_health(target_frame, main_selector)

                snap = RecorderSnapshot(
                    elapsed_s=elapsed,
                    chunk_count=len(frames),
                    total_size=state["bytes"],
                    current_time=float(health.get("currentTime", -1)),
                    duration=health.get("duration"),
                    paused=bool(health.get("paused", False)),
                    ended=bool(health.get("ended", False)),
                    frame_hash=None,
                    visual_hash=state["visual_hash"],
                )
                if snap.current_time >= 0 and not snap.paused:
                    last_good_ct = max(last_good_ct, snap.current_time)

                logger.info(
                    f"[Screencast] t={elapsed}s: frames={snap.chunk_count}, "
                    f"size={snap.total_size // 1024}KB, ct={snap.current_time:.2f}s, "
                    f"paused={snap.paused}, ended={snap.ended}"
                )

                decision = tracker.evaluate(snap)
                if tracker.updated_duration_s:
                    dom_video_duration = tracker.updated_duration_s
                    if (
                        checkpoint_dir is not None
                        and not should_enable_recording_checkpoint(dom_video_duration, segment_seconds)
                    ):
                        logger.info(
                            f"[Checkpoint] Video duration {dom_video_duration:.0f}s <= {segment_seconds}s — disabling checkpoints."
                        )
                        remove_checkpoint(checkpoint_dir)
                        checkpoint_dir = None
                        checkpoint_manifest = None
                    remaining_dur = max(1.0, dom_video_duration - resume_offset_s)
                    actual_record_seconds = resolve_recording_cap(
                        remaining_dur, max_record_seconds, pad_s=duration_pad_s
                    )
                    if phase_callback:
                        phase_callback(
                            "heavy_pass_recording",
                            recording_duration=max(1, math.ceil(tracker.updated_duration_s)),
                        )
                    tracker.updated_duration_s = None

                if progress_callback:
                    progress_callback(
                        compute_recording_progress(
                            base_recorded_s, elapsed, dom_video_duration, actual_record_seconds
                        )
                    )

                if decision in {"complete_duration", "complete_ended", "complete_loop"}:
                    logger.info(f"[Screencast] Stopping cleanly ({decision}) at t={elapsed}s.")
                    break
                if decision == "abort_stuck":
                    was_stuck = True
                    break
                if decision == "recover":
                    await _recover_paused_or_stalled(heavy_page, target_frame, main_selector, llm_manager)

                if (
                    checkpoint_dir is not None
                    and checkpoint_manifest is not None
                    and segment_seconds > 0
                    and (elapsed - last_flush_elapsed) >= segment_seconds
                ):
                    await _flush_segment()
            except Exception as exc:
                logger.debug(f"[Screencast] Health check error: {exc}")

        try:
            await cdp.send("Page.stopScreencast")
        except Exception:
            pass

        if was_cancelled or was_stuck:
            return was_cancelled, was_stuck, None

        if (
            checkpoint_dir is not None
            and checkpoint_manifest is not None
            and checkpoint_manifest.get("segments")
        ):
            if elapsed > last_flush_elapsed:
                await _flush_segment()
            final_url = await asyncio.to_thread(
                finalize_recording_segments, checkpoint_dir, checkpoint_manifest, storage
            )
            if not final_url:
                return False, True, None
            if progress_callback:
                progress_callback(100)
            return False, False, final_url

        if len(frames) < 5:
            return False, True, None

        crop_box = await _resolve_player_crop_box(heavy_page, target_frame)
        crop_filter = build_crop_filter(crop_box, vp["width"], vp["height"])
        manifest_path = write_concat_manifest(frames, frames_dir)
        final_path = await asyncio.to_thread(_encode_frames_to_mp4, manifest_path, crop_filter, mp4_path)
        if not final_path:
            return False, True, None

        if progress_callback:
            progress_callback(100)
        return False, False, f"{_settings.base_url}/temp_storage/{os.path.basename(final_path)}"
    finally:
        await listener_scope.__aexit__(None, None, None)
        try:
            await cdp.send("Page.stopScreencast")
        except Exception:
            pass
        try:
            await cdp.detach()
        except Exception:
            pass
        shutil.rmtree(frames_dir, ignore_errors=True)
