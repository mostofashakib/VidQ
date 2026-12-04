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
    _try_direct_play,
    activate_player_facades,
)
from app.services.scraper.playback_graph import (
    PlaybackState,
    _collect_browser_state_summary,
    parse_vision_plan,
)
from app.services.scraper.computer_use import ComputerUse
from app.services.prompts import Prompts
from app.services.scraper.html import _clean_for_interaction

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


async def wait_through_preroll_ad(
    heavy_page: Any,
    target_frame: Any,
    main_selector: str,
    expected_duration_s: float | None,
    cancel_event: Any,
    max_wait_s: int = 45,
) -> tuple[Any, bool]:
    """Wait out or skip a pre-roll ad before recording starts so Heavy Pass captures the real video."""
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


async def _recover_paused_or_stalled(
    heavy_page: Any,
    target_frame: Any,
    selector: str,
    llm_manager: Any | None,
) -> None:
    """Wake paused/blocked playback: JS play (with muted fallback), then vision or click recovery."""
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
            return
    except Exception:
        pass

    if llm_manager:
        try:
            cu = ComputerUse(heavy_page)
            shot = await cu.screenshot(quality=75)
            import base64
            shot_b64 = base64.b64encode(shot).decode()
            aria = await cu.aria_snapshot()
            html = _clean_for_interaction(await heavy_page.content(), max_len=8000)
            vp = heavy_page.viewport_size or {"width": 1920, "height": 1080}
            state_summary = await _collect_browser_state_summary(
                heavy_page, PlaybackState(page=heavy_page, llm_manager=llm_manager, attempt=1)
            )
            raw_plan = await llm_manager.execute(
                Prompts.agentic_interact(
                    html,
                    attempt=1,
                    aria_snapshot=aria,
                    viewport_width=vp["width"],
                    viewport_height=vp["height"],
                    state_summary=state_summary,
                ),
                shot_b64,
            )
            plan = parse_vision_plan(raw_plan)
            action = plan.get("action_type")
            sel = plan.get("selector")
            px, py = plan.get("pixel_x"), plan.get("pixel_y")
            logger.info(
                f"[MediaRecorder] Vision recovery plan: state={plan['page_state']} "
                f"action={action} sel={sel!r} — {plan['reason']}"
            )
            if action == "scroll":
                await cu.scroll("down", 400)
            elif action in {"dom_click", "click"} and sel:
                await cu.click_by_selector(sel, prefer_dom=(action == "dom_click"))
            elif action == "click" and px is not None and py is not None:
                await cu.click_at_pixel(px, py)
            return
        except Exception as exc:
            logger.debug(f"[MediaRecorder] Vision recovery error: {exc}")

    await activate_player_facades(heavy_page, wait_timeout_s=2.0, max_hops=1)
    await _try_direct_play(heavy_page, max_click_retries=1, allow_pixel_fallback=True)


async def download_mediarecorder_to_mp4(
    heavy_page: Any,
    target_frame: Any,
    storage_dir: str,
    *,
    restart_after: bool = False,
) -> str | None:
    """Stop MediaRecorder, extract recorded WebM chunks cleanly, convert to MP4, and return path."""
    tmp_webm = os.path.join(storage_dir, f"rec_{uuid.uuid4().hex}.webm")
    try:
        async with heavy_page.expect_download(timeout=15000) as dl_info:
            await target_frame.evaluate(f'''async () => {{
                if (!window.mediaRecorder) return;
                const rec = window.mediaRecorder;
                await new Promise((resolve) => {{
                    const done = () => setTimeout(resolve, 200);
                    rec.addEventListener("stop", done, {{ once: true }});
                    try {{ if (rec.state === "recording") rec.requestData(); }} catch (_) {{}}
                    try {{
                        if (rec.state !== "inactive") rec.stop();
                        else done();
                    }} catch (_) {{ done(); }}
                }});
                const chunks = (window.recorderChunks || []).filter(c => c && c.size > 0);
                window.recorderChunks = [];
                if (!chunks.length) {{
                    const empty = new Blob(["empty"], {{ type: "text/plain" }});
                    const a = document.createElement("a");
                    a.href = URL.createObjectURL(empty);
                    a.download = "empty.txt";
                    document.body.appendChild(a);
                    a.click();
                    return;
                }}
                const blob = new Blob(chunks, {{ type: "video/webm" }});
                const a = document.createElement("a");
                a.href = URL.createObjectURL(blob);
                a.download = "segment.webm";
                document.body.appendChild(a);
                a.click();
                if ({str(restart_after).lower()}) {{
                    try {{
                        window.mediaRecorder.start(1000);
                        window.mediaRecorderStats.started = true;
                    }} catch (_) {{}}
                }}
            }}''')
        download = await dl_info.value
        if "segment.webm" not in download.suggested_filename:
            return None
        os.makedirs(storage_dir, exist_ok=True)
        await download.save_as(tmp_webm)
        return await asyncio.to_thread(_convert_to_mp4, tmp_webm)
    except Exception as exc:
        logger.debug(f"[MediaRecorder] WebM extract failed: {exc}")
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
                await _recover_paused_or_stalled(heavy_page, target_frame, main_selector, llm_manager)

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
        except Exception as exc:
            logger.debug(f"MediaRecorder health check error: {exc}")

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
