"""
Watchdog for MediaRecorder Heavy Pass playback monitoring and human-like recovery.

Splits decision logic into a pure state tracker (`RecorderWatchTracker`) that can be
unit-tested without a browser, and an effectful runner (`watch_mediarecorder`) that
probes the active <video>, falls back to Playwright visual hashes when cross-origin
<canvas> capture is blocked, wakes paused playback at any timestamp (including 0.00s),
and invokes the vision model to dismiss overlays or re-trigger play when stalled.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import math
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.config import get_settings
from app.services.checkpoint_store import remove_checkpoint
from app.services.scraper.media import _convert_to_mp4, _is_ad_video_url, is_ad_video_entry
from app.services.scraper.recording_checkpoint import (
    DEFAULT_RECORD_SEGMENT_SECONDS,
    append_recording_segment,
    compute_recording_progress,
    resolve_recording_cap,
    should_enable_recording_checkpoint,
)
from app.services.scraper.playback import (
    _agentic_interact,
    _force_play_js,
    _is_playing,
    _media_session_play_and_fullscreen,
    _request_fullscreen_main_video,
    _try_direct_play,
    activate_player_facades,
)
from app.services.scraper.playback_graph import (
    PlaybackGraph,
    PlaybackListenerScope,
    PlaybackState,
)
from app.services.scraper.computer_use import ComputerUse

logger = logging.getLogger("VideoScraper")

CHECK_INTERVAL_S = 10
GRACE_PERIOD_S = 20
MIN_SIZE_GROWTH_BYTES = 30_000
MAX_STRIKES = 4
MIN_VALID_DURATION_S = 60.0


@dataclass(frozen=True)
class RecorderSnapshot:
    """One 10s sample from the recording frame and Playwright viewport."""
    elapsed_s: float
    chunk_count: int
    total_size: int
    current_time: float
    duration: float | None
    paused: bool
    ended: bool
    frame_hash: int | None
    visual_hash: str | None = None


@dataclass
class RecorderWatchTracker:
    """
    Pure state machine deciding whether MediaRecorder should continue,
    recover from a pause/overlay, stop cleanly (duration/ended/loop), or abort.
    """
    expected_duration_s: float | None = None
    strikes: int = 0
    recovery_attempts: int = 0
    prev_video_time: float | None = None
    prev_frame_hash: int | None = None
    prev_visual_hash: str | None = None
    prev_total_size: int | None = None
    updated_duration_s: float | None = None

    def evaluate(self, snap: RecorderSnapshot) -> str:
        """Return one of: 'continue', 'recover', 'complete_duration', 'complete_ended', 'complete_loop', 'abort_stuck'."""
        # Update expected duration dynamically if a real feature length loads after ad/buffer
        if (
            snap.duration is not None
            and snap.duration >= MIN_VALID_DURATION_S
            and (self.expected_duration_s is None or snap.duration > self.expected_duration_s * 1.1)
        ):
            self.expected_duration_s = snap.duration
            self.updated_duration_s = snap.duration

        if (
            self.expected_duration_s
            and snap.elapsed_s >= max(1, self.expected_duration_s)
            and snap.total_size > 0
        ):
            return "complete_duration"

        # Ended check: avoid stopping early on a short pre-roll when a real movie duration is known
        if snap.ended and (snap.current_time >= 10.0 or snap.total_size >= 200_000):
            if not (self.expected_duration_s and snap.current_time < self.expected_duration_s * 0.5):
                return "complete_ended"

        # Loop detection (works both when duration is known and when a >=15s clip restarts near 0)
        loop_floor = max(15.0, (self.expected_duration_s or 0.0) * 0.75)
        if (
            self.prev_video_time is not None
            and self.prev_video_time >= loop_floor
            and 0.0 <= snap.current_time + 5.0 < self.prev_video_time
        ):
            return "complete_loop"

        ct_advanced = (
            snap.current_time >= 0
            and self.prev_video_time is not None
            and snap.current_time > self.prev_video_time + 0.3
        )
        frame_changed = (
            snap.frame_hash is not None
            and self.prev_frame_hash is not None
            and snap.frame_hash != self.prev_frame_hash
        )
        visual_changed = (
            snap.visual_hash is not None
            and self.prev_visual_hash is not None
            and snap.visual_hash != self.prev_visual_hash
        )
        size_growth = (
            snap.total_size - self.prev_total_size
            if self.prev_total_size is not None
            else 0
        )
        bytes_growing = self.prev_total_size is not None and size_growth >= MIN_SIZE_GROWTH_BYTES

        alive = (not snap.paused) and (
            ct_advanced
            or frame_changed
            or (visual_changed and (bytes_growing or snap.frame_hash is None))
            or (snap.frame_hash is None and snap.visual_hash is None and bytes_growing)
        )

        # Record baselines for next tick
        if snap.frame_hash is not None:
            self.prev_frame_hash = snap.frame_hash
        if snap.visual_hash is not None:
            self.prev_visual_hash = snap.visual_hash
        self.prev_total_size = snap.total_size
        if snap.current_time >= 0:
            self.prev_video_time = snap.current_time

        if alive:
            if self.strikes > 0:
                logger.info(f"[MediaRecorder] Playback recovered — resetting strikes (was {self.strikes})")
            self.strikes = 0
            self.recovery_attempts = 0
            return "continue"

        if snap.elapsed_s < GRACE_PERIOD_S and not snap.paused:
            return "continue"

        # Paused (even at ct=0.00s) or stalled: attempt active recovery, count strike after grace period
        self.recovery_attempts += 1
        if snap.elapsed_s >= GRACE_PERIOD_S:
            self.strikes += 1
            logger.warning(
                f"[MediaRecorder] Stall detected (t={snap.elapsed_s:.0f}s, ct={snap.current_time:.2f}s, "
                f"paused={snap.paused}, growth={size_growth // 1024}KB, strike {self.strikes}/{MAX_STRIKES})."
            )
            if self.strikes >= MAX_STRIKES:
                return "abort_stuck"
        else:
            logger.warning(
                f"[MediaRecorder] Video paused/idle early (t={snap.elapsed_s:.0f}s, "
                f"ct={snap.current_time:.2f}s, paused={snap.paused}) — attempting wake-up."
            )
        return "recover"


def is_preroll_ad_state(
    src: str,
    duration: float | None,
    expected_duration_s: float | None,
    ad_flag_in_dom: bool = False,
) -> bool:
    """Return True while the player is showing a VAST/pre-roll ad instead of the main video."""
    if ad_flag_in_dom:
        return True
    if src and _is_ad_video_url(src):
        return True
    if (
        duration is not None
        and 0 < duration <= 90
        and expected_duration_s is not None
        and expected_duration_s >= 180
        and duration < expected_duration_s * 0.25
    ):
        return True
    return False


async def _try_skip_preroll_ad(target_frame: Any, heavy_page: Any) -> bool:
    """Click visible skip-ad buttons in target_frame or parent page when clickable."""
    skip_js = r'''() => {
        const candidates = Array.from(document.querySelectorAll(
            '.jw-skip, .jw-skippable, .videoAdUiSkipButton, .ytp-ad-skip-button, ' +
            '[class*="skip-ad"], [class*="skipAd"], button, a, [role="button"]'
        ));
        for (const el of candidates) {
            const cls = (typeof el.className === 'string' ? el.className : '') || '';
            const txt = (el.innerText || el.textContent || '').trim();
            const isSkipCls = /skip[-_]?ad|jw-skip|videoAdUiSkip/i.test(cls);
            const isSkipTxt = /^skip(\s+(ad|ads|video))?$/i.test(txt);
            if (!isSkipCls && !isSkipTxt) continue;
            const r = el.getBoundingClientRect();
            const st = getComputedStyle(el);
            if (r.width >= 20 && r.height >= 14 && st.display !== 'none' && st.visibility !== 'hidden') {
                el.click();
                return txt || cls.slice(0, 40) || 'skip-button';
            }
        }
        return null;
    }'''
    for ctx in (target_frame, heavy_page):
        try:
            clicked = await ctx.evaluate(skip_js)
            if clicked:
                logger.info(f"[MediaRecorder] Clicked skip-ad button ({clicked!r}).")
                return True
        except Exception:
            continue
    return False


async def _vision_preroll_step(heavy_page: Any, llm_manager: Any) -> None:
    """Use one Eyes+Hands cycle to dismiss overlays or click visible Skip Ad buttons."""
    try:
        graph = PlaybackGraph(
            is_playing_fn=_is_playing,
            pre_pass_fn=None,
            force_play_js_fn=_force_play_js,
            try_direct_play_fn=None,
            media_session_fn=_media_session_play_and_fullscreen,
            request_fullscreen_fn=_request_fullscreen_main_video,
            skip_fullscreen=True,
        )
        state = PlaybackState(page=heavy_page, llm_manager=llm_manager, max_attempts=1, attempt=1)
        async with PlaybackListenerScope(state):
            inspection = await graph.node_inspect_page(state)
            if not inspection:
                return
            plan = await graph.node_llm_action(state, inspection)
            if not plan or plan.get("action_type") in {None, "done", "abort"}:
                return
            await graph.node_execute_action(state, plan)
            if state.ad_redirect_detected:
                await ComputerUse(heavy_page).go_back()
    except Exception as exc:
        logger.debug(f"[MediaRecorder] Vision pre-roll step failed: {exc}")


async def wait_through_preroll_ad(
    heavy_page: Any,
    target_frame: Any,
    main_selector: str,
    expected_duration_s: float | None,
    cancel_event: Any,
    max_wait_s: int = 45,
    llm_manager: Any | None = None,
) -> tuple[Any, bool]:
    """Wait out or skip a pre-roll ad before recording starts using Eyes+Hands when available."""
    probe_js = f'''() => {{
        const v = document.querySelector({repr(main_selector)}) || document.querySelector('video');
        const adDom = Boolean(document.querySelector('.jw-flag-ads, .vjs-ad-playing, .plyr--ads, [class*="ima-ad"]'));
        if (!v) return {{ found: false, adDom }};
        return {{
            found: true,
            src: v.currentSrc || v.src || '',
            duration: (Number.isFinite(v.duration) && v.duration > 0) ? v.duration : null,
            currentTime: v.currentTime || 0,
            paused: !!v.paused,
            ended: !!v.ended,
            adDom,
        }};
    }}'''
    logged_src: str | None = None
    for sec in range(max_wait_s):
        if cancel_event and cancel_event.is_set():
            break
        try:
            state = await target_frame.evaluate(probe_js)
        except Exception:
            state = {"found": False, "adDom": False}
        if not state.get("found"):
            target_frame = await pick_recording_target_frame(heavy_page)
            try:
                state = await target_frame.evaluate(probe_js)
            except Exception:
                state = {"found": False, "adDom": False}
        src = state.get("src") or ""
        duration = state.get("duration")
        ad_dom = bool(state.get("adDom"))
        if state.get("found") and not is_preroll_ad_state(src, duration, expected_duration_s, ad_dom):
            if logged_src is not None:
                logger.info(
                    f"[MediaRecorder] Pre-roll finished — feature video active "
                    f"(dur={duration or 0:.1f}s, src={src[:80]!r})."
                )
            return target_frame, True
        if src != logged_src:
            logged_src = src
            logger.info(
                f"[MediaRecorder] Pre-roll ad active (dur={duration or 0:.1f}s, "
                f"adDom={ad_dom}, src={src[:80]!r}) — waiting/skipping before recording."
            )
        if llm_manager:
            if sec % 4 == 1:
                await _vision_preroll_step(heavy_page, llm_manager)
        else:
            await _try_skip_preroll_ad(target_frame, heavy_page)
        if state.get("paused"):
            try:
                await target_frame.evaluate(f'''() => {{
                    if (typeof window.jwplayer === 'function') try {{ window.jwplayer().play(true); }} catch (_) {{}}
                    const v = document.querySelector({repr(main_selector)}) || document.querySelector('video');
                    if (v) v.play().catch(() => {{}});
                }}''')
            except Exception:
                pass
        await asyncio.sleep(1.0)
    return target_frame, False


async def pick_recording_target_frame(heavy_page: Any) -> Any:
    """Choose the frame holding the real player, skipping ad/widget frames."""
    best_frame = heavy_page
    best_rank = (-1, -1)
    for frame in [heavy_page, *getattr(heavy_page, "frames", [])[1:]]:
        frame_url = getattr(frame, "url", "") or ""
        try:
            items = await frame.evaluate("""() => Array.from(document.querySelectorAll('video')).map(v => ({
                src: v.currentSrc || v.src || '',
                playing: !v.paused && !v.ended,
                muted: !!v.muted,
                w: v.offsetWidth || 0,
                h: v.offsetHeight || 0,
                area: Math.round((v.offsetWidth || 0) * (v.offsetHeight || 0)),
            }))""")
        except Exception:
            continue
        for item in items or ():
            src = item.get("src") or ""
            area = int(item.get("area") or 0)
            if is_ad_video_entry(
                frame_url,
                src,
                muted=bool(item.get("muted", False)),
                area=area,
                width=int(item.get("w") or 0),
                height=int(item.get("h") or 0),
            ):
                continue
            rank = (1 if item.get("playing") else 0, area)
            if rank > best_rank:
                best_rank = rank
                best_frame = frame
    return best_frame


async def _probe_frame_health(target_frame: Any, selector: str) -> dict[str, Any]:
    """Read chunk stats, playback position, and same-origin pixel hash from target_frame."""
    return await target_frame.evaluate(f'''() => {{
        const chunks = window.recorderChunks || [];
        const totalSize = chunks.reduce((s, b) => s + b.size, 0);
        const v = document.querySelector({repr(selector)});
        const info = {{
            chunkCount: chunks.length,
            totalSize,
            currentTime: v ? v.currentTime : -1,
            duration: (v && Number.isFinite(v.duration) && v.duration > 0) ? v.duration : null,
            paused: v ? v.paused : true,
            ended: v ? !!v.ended : false,
            frameHash: null,
            frameHashOk: false,
        }};
        if (!v || !v.videoWidth || !v.videoHeight) return info;
        try {{
            const canvas = document.createElement('canvas');
            canvas.width = 32; canvas.height = 32;
            const ctx = canvas.getContext('2d');
            ctx.drawImage(v, 0, 0, 32, 32);
            const d = ctx.getImageData(0, 0, 32, 32).data;
            let hash = 2166136261;
            for (let i = 0; i < d.length; i += 4) {{
                hash ^= d[i]; hash = Math.imul(hash, 16777619);
                hash ^= d[i + 1]; hash = Math.imul(hash, 16777619);
                hash ^= d[i + 2]; hash = Math.imul(hash, 16777619);
            }}
            info.frameHash = hash >>> 0;
            info.frameHashOk = true;
        }} catch (_) {{}}
        return info;
    }}''')


async def _capture_visual_hash(heavy_page: Any) -> str | None:
    """Playwright screenshot hash used when `<canvas>` pixel reads hit CORS SecurityError."""
    try:
        shot = await heavy_page.screenshot(type="jpeg", quality=25)
        return hashlib.md5(shot).hexdigest()
    except Exception:
        return None


async def handle_unexpected_recording_events(
    heavy_page: Any,
    listener_state: PlaybackState,
    target_frame: Any,
    main_selector: str,
    llm_manager: Any | None,
) -> Any:
    """Recover cleanly from unexpected popups or ad redirects that happen mid-recording."""
    if listener_state.ad_redirect_detected:
        logger.warning("[Recorder] Unexpected cross-origin redirect during recording — navigating back.")
        listener_state.ad_redirect_detected = False
        listener_state.nav_after_action = False
        await ComputerUse(heavy_page).go_back()
        await asyncio.sleep(0.8)
        target_frame = await pick_recording_target_frame(heavy_page)
        await _recover_paused_or_stalled(heavy_page, target_frame, main_selector, llm_manager)
    elif listener_state.popup_seen:
        logger.info("[Recorder] Unexpected popup closed during recording — checking playback state.")
        listener_state.popup_seen = False
        await asyncio.sleep(0.3)
    listener_state.action_triggered = True
    return target_frame


async def _recover_paused_or_stalled(
    heavy_page: Any,
    target_frame: Any,
    selector: str,
    llm_manager: Any | None,
) -> Any:
    """Wake paused/blocked playback via non-UI video.play(), then Eyes+Hands agent."""
    try:
        unpaused = await target_frame.evaluate(f'''async () => {{
            if (typeof window.jwplayer === 'function') {{
                try {{ window.jwplayer().play(true); }} catch (_) {{}}
            }}
            const v = document.querySelector({repr(selector)}) || document.querySelector('video');
            if (!v) return false;
            try {{ await v.play(); return !v.paused; }} catch (_) {{}}
            try {{ v.muted = true; await v.play(); return !v.paused; }} catch (_) {{}}
            return false;
        }}''')
        if unpaused:
            logger.info("[MediaRecorder] Playback resumed via JS wake-up.")
            return target_frame
    except Exception:
        pass

    if llm_manager:
        try:
            recovered = await _agentic_interact(
                heavy_page,
                llm_manager,
                max_attempts=5,
                initial_history=[
                    "Previous player stalled or failed to advance frames — "
                    "if another server/mirror link exists on the page, switch to the next untried one."
                ],
            )
            logger.info(f"[MediaRecorder] Eyes+Hands stall recovery finished (resumed={recovered}).")
            return await pick_recording_target_frame(heavy_page)
        except Exception as exc:
            logger.warning(f"[MediaRecorder] Eyes+Hands recovery error: {exc}")

    await activate_player_facades(heavy_page, wait_timeout_s=2.0, max_hops=1)
    await _try_direct_play(heavy_page, max_click_retries=1, allow_pixel_fallback=True)
    return await pick_recording_target_frame(heavy_page)


_WEBM_EXTRACT_SLICE_BYTES = 1_048_576

_STAGE_WEBM_JS = """async (restartAfter) => {
    if (!window.mediaRecorder) return { size: 0, reason: "no_recorder" };
    const rec = window.mediaRecorder;
    await new Promise((resolve) => {
        const done = () => setTimeout(resolve, 250);
        rec.addEventListener("stop", done, { once: true });
        try { if (rec.state === "recording") rec.requestData(); } catch (_) {}
        try {
            if (rec.state !== "inactive") rec.stop();
            else done();
        } catch (_) { done(); }
    });
    const chunks = (window.recorderChunks || []).filter(c => c && c.size > 0);
    window.recorderChunks = [];
    if (restartAfter) {
        try {
            window.mediaRecorder.start(1000);
            if (window.mediaRecorderStats) window.mediaRecorderStats.started = true;
        } catch (_) {}
    }
    if (!chunks.length) return { size: 0, reason: "no_chunks" };
    const blob = new Blob(chunks, { type: "video/webm" });
    window.__vidqStagedWebm = blob;
    return { size: blob.size, reason: "ok" };
}"""

_READ_SLICE_JS = """async ({ offset, length }) => {
    const blob = window.__vidqStagedWebm;
    if (!blob) return null;
    const buf = await blob.slice(offset, offset + length).arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    const step = 0x8000;
    for (let i = 0; i < bytes.length; i += step) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    return btoa(binary);
}"""


async def _write_staged_webm_slices(target_frame: Any, tmp_webm: str, blob_size: int) -> int:
    """Stream staged WebM Blob slices from target_frame to disk via base64 without browser downloads."""
    written = 0
    try:
        with open(tmp_webm, "wb") as out_file:
            offset = 0
            while offset < blob_size:
                b64_chunk = await target_frame.evaluate(
                    _READ_SLICE_JS,
                    {"offset": offset, "length": _WEBM_EXTRACT_SLICE_BYTES},
                )
                if not b64_chunk:
                    raise RuntimeError(f"Empty WebM slice returned at offset {offset}/{blob_size}")
                raw = base64.b64decode(b64_chunk)
                out_file.write(raw)
                written += len(raw)
                offset += _WEBM_EXTRACT_SLICE_BYTES
    finally:
        try:
            await target_frame.evaluate("() => { delete window.__vidqStagedWebm; }")
        except Exception:
            pass
    return written


async def download_mediarecorder_to_mp4(
    heavy_page: Any,
    target_frame: Any,
    storage_dir: str,
    *,
    restart_after: bool = False,
) -> str | None:
    """Stop MediaRecorder, extract recorded WebM chunks cleanly, convert to MP4, and return path."""
    del heavy_page  # Slice transfer works directly against target_frame without <a download>.
    tmp_webm = os.path.join(storage_dir, f"rec_{uuid.uuid4().hex}.webm")
    try:
        stage_info = await target_frame.evaluate(_STAGE_WEBM_JS, bool(restart_after))
        blob_size = int((stage_info or {}).get("size") or 0)
        reason = (stage_info or {}).get("reason") or "unknown"
        if blob_size <= 0:
            logger.warning(f"[MediaRecorder] No recorded WebM bytes to extract (reason={reason}).")
            return None
        os.makedirs(storage_dir, exist_ok=True)
        written = await _write_staged_webm_slices(target_frame, tmp_webm, blob_size)
        logger.info(
            f"[MediaRecorder] Extracted {written // 1024}KB WebM directly from target frame."
        )
        return await asyncio.to_thread(_convert_to_mp4, tmp_webm)
    except Exception as exc:
        logger.warning(f"[MediaRecorder] WebM extract failed: {exc}")
        return None
    finally:
        if os.path.exists(tmp_webm):
            try:
                os.remove(tmp_webm)
            except OSError:
                pass


async def flush_mediarecorder_segment(
    heavy_page: Any,
    target_frame: Any,
    storage_dir: str,
    *,
    checkpoint_dir: Path,
    checkpoint_manifest: dict[str, Any],
    start_s: float,
    end_s: float,
    duration_s: float,
    ttl_seconds: int,
    duration_hint_s: float | None = None,
    restart_after: bool = True,
) -> bool:
    """Stop MediaRecorder, save chunks to a checkpoint MP4 segment, and optionally restart."""
    seg_idx = len(checkpoint_manifest.get("segments") or [])
    mp4_out = await download_mediarecorder_to_mp4(
        heavy_page, target_frame, storage_dir, restart_after=restart_after
    )
    if not mp4_out:
        return False
    seg_dest = checkpoint_dir / "segments" / f"seg_{seg_idx:04d}.mp4"
    seg_dest.parent.mkdir(parents=True, exist_ok=True)
    os.replace(mp4_out, seg_dest)
    append_recording_segment(
        checkpoint_dir,
        checkpoint_manifest,
        segment_path=seg_dest,
        start_s=start_s,
        end_s=end_s,
        duration_s=duration_s,
        ttl_seconds=ttl_seconds,
        duration_hint_s=duration_hint_s,
    )
    logger.info(
        f"[Checkpoint] Flushed MediaRecorder segment {seg_dest.name} "
        f"(ct={end_s:.1f}s, saved={checkpoint_manifest.get('recorded_seconds', 0):.1f}s)."
    )
    return True


async def watch_mediarecorder(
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
) -> tuple[bool, bool]:
    """
    Monitor active MediaRecorder recording until finished, cancelled, or stuck.
    Flushes periodic checkpoint segments when `checkpoint_dir` is provided.
    Returns `(was_cancelled, was_stuck)`.
    """
    tracker = RecorderWatchTracker(expected_duration_s=dom_video_duration)
    elapsed = 0
    was_cancelled = False
    was_stuck = False
    seg_start_s = resume_offset_s
    last_good_ct = resume_offset_s
    last_flush_elapsed = 0
    effective_ttl = ttl_seconds or get_settings().enhance_checkpoint_ttl_seconds
    listener_state = PlaybackState(page=heavy_page, llm_manager=llm_manager, action_triggered=True)
    listener_scope = PlaybackListenerScope(listener_state)
    await listener_scope.__aenter__()

    try:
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
                refreshed_frame = await pick_recording_target_frame(heavy_page)
                if refreshed_frame is not target_frame:
                    target_frame = refreshed_frame
                if main_selector != "video":
                    main_selector = "video"
                health = await _probe_frame_health(target_frame, main_selector)
            frame_hash_ok = bool(health.get("frameHashOk", False))
            visual_hash = None if frame_hash_ok else await _capture_visual_hash(heavy_page)

            snap = RecorderSnapshot(
                elapsed_s=elapsed,
                chunk_count=int(health.get("chunkCount", 0)),
                total_size=int(health.get("totalSize", 0)),
                current_time=float(health.get("currentTime", -1)),
                duration=health.get("duration"),
                paused=bool(health.get("paused", False)),
                ended=bool(health.get("ended", False)),
                frame_hash=health.get("frameHash") if frame_hash_ok else None,
                visual_hash=visual_hash,
            )
            if snap.current_time >= 0 and not snap.paused:
                last_good_ct = max(last_good_ct, snap.current_time)

            logger.info(
                f"[MediaRecorder] t={elapsed}s: chunks={snap.chunk_count}, "
                f"size={snap.total_size // 1024}KB, ct={snap.current_time:.2f}s, "
                f"paused={snap.paused}, ended={snap.ended}, "
                f"canvas={'ok' if frame_hash_ok else 'screenshot-fallback'}"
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
                logger.info(f"[MediaRecorder] Stopping cleanly ({decision}) at t={elapsed}s.")
                break
            if decision == "abort_stuck":
                was_stuck = True
                break
            if decision == "recover":
                target_frame = await _recover_paused_or_stalled(
                    heavy_page, target_frame, main_selector, llm_manager
                )

            if (
                checkpoint_dir is not None
                and checkpoint_manifest is not None
                and segment_seconds > 0
                and (elapsed - last_flush_elapsed) >= segment_seconds
                and snap.total_size > 10_000
                and (actual_record_seconds is None or (actual_record_seconds - elapsed) >= CHECK_INTERVAL_S)
            ):
                flushed = await flush_mediarecorder_segment(
                    heavy_page,
                    target_frame,
                    str(checkpoint_dir),
                    checkpoint_dir=checkpoint_dir,
                    checkpoint_manifest=checkpoint_manifest,
                    start_s=seg_start_s,
                    end_s=last_good_ct,
                    duration_s=max(1.0, elapsed - last_flush_elapsed),
                    ttl_seconds=effective_ttl,
                    duration_hint_s=dom_video_duration,
                    restart_after=True,
                )
                if flushed:
                    seg_start_s = last_good_ct
                    last_flush_elapsed = elapsed
                    if checkpoint_callback:
                        checkpoint_callback(checkpoint_manifest)
        except Exception as exc:
            logger.debug(f"MediaRecorder health check error: {exc}")
    finally:
        await listener_scope.__aexit__(None, None, None)

    if (
        not was_cancelled
        and not was_stuck
        and checkpoint_dir is not None
        and checkpoint_manifest is not None
        and checkpoint_manifest.get("segments")
        and elapsed > last_flush_elapsed
    ):
        await flush_mediarecorder_segment(
            heavy_page,
            target_frame,
            str(checkpoint_dir),
            checkpoint_dir=checkpoint_dir,
            checkpoint_manifest=checkpoint_manifest,
            start_s=seg_start_s,
            end_s=last_good_ct,
            duration_s=max(1.0, elapsed - last_flush_elapsed),
            ttl_seconds=effective_ttl,
            duration_hint_s=dom_video_duration,
            restart_after=False,
        )

    return was_cancelled, was_stuck
