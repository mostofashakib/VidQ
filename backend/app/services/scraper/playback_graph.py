"""
PlaybackGraph — State Graph / Finite State Machine (FSM) for ComputerUse Playback.

Replaces the monolithic procedural retry loop with an explicit, typed state graph.
Encapsulates:
  - Event listener lifecycle (dialogs, popups, frame navigation)
  - Smart polling (zero-latency exits when playback starts vs fixed sleeps)
  - Explicit nodes: Unblock -> FastHeuristics -> Inspect -> LLMVision -> Execute -> PopupRecovery -> Fullscreen
  - Strategy caching & fault recovery
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from app.config import get_settings
from app.services.prompts import Prompts
from app.services.scraper.computer_use import ComputerUse
from app.services.scraper.html import _clean_for_interaction
from app.services.scraper.media import is_ad_frame_url, is_ad_video_entry

logger = logging.getLogger("VideoScraper.PlaybackGraph")
_settings = get_settings()

_VALID_ACTION_TYPES = frozenset({
    "dom_click", "click", "double_click", "hover",
    "key_press", "scroll", "back", "wait", "done", "abort",
})
_FACADE_STATES = frozenset({"facade_or_embed_gate", "mirror_selection"})
_UNBLOCKING_RE = re.compile(
    r"\b(?:cookie|consent|accept|banner|age|gdpr|overlay|modal|popup|close|dismiss|gate|skip|ad|ads|preroll|pre-roll|countdown)\b",
    re.I,
)


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def parse_vision_plan(result: dict[str, Any] | None) -> dict[str, Any]:
    """
    Normalize a vision model's JSON decision into a typed action plan.

    Preserves compatibility with callers or mocks that omit `page_state` or
    `action_type` by inferring a click action when a target is provided.
    """
    if not isinstance(result, dict):
        return {
            "page_state": "unknown", "action_type": None, "selector": None,
            "pixel_x": None, "pixel_y": None, "key": None, "direction": "down", "reason": "—",
        }
    raw_sel = result.get("action_selector")
    selector_str = str(raw_sel).strip() if raw_sel is not None else ""
    if (
        not selector_str
        or selector_str.lower() in {"null", "none", "n/a", "nil"}
        or "or null" in selector_str.lower()
        or selector_str.lower().startswith("css/text")
    ):
        selector = None
    else:
        selector = selector_str
    px = _safe_int(result.get("pixel_x"))
    py = _safe_int(result.get("pixel_y"))
    pixel_valid = px is not None and py is not None and not (px <= 2 and py <= 2)
    if not pixel_valid:
        px = py = None
    reason = str(result.get("reason") or "—")
    page_state = str(result.get("page_state") or "unknown").strip().lower() or "unknown"
    raw_action = str(result.get("action_type") or "").strip().lower()

    if raw_action in _VALID_ACTION_TYPES:
        action_type: str | None = raw_action
    elif selector:
        action_type = "dom_click" if page_state in _FACADE_STATES else "click"
    elif pixel_valid:
        action_type = "click"
    else:
        action_type = None

    raw_dir = str(result.get("direction") or selector or "down").strip().lower()
    direction = "up" if raw_dir == "up" else "down"
    raw_key = result.get("key") or (selector if action_type == "key_press" else None)
    key = str(raw_key).strip() if raw_key else None

    return {
        "page_state": page_state,
        "action_type": action_type,
        "selector": selector,
        "pixel_x": px,
        "pixel_y": py,
        "key": key,
        "direction": direction,
        "reason": reason,
    }


_VISIBLE_TARGETS_JS = """() => {
    const vw = window.innerWidth || 1920;
    const vh = window.innerHeight || 1080;
    const seen = new Set();
    const out = [];
    const nodes = Array.from(document.querySelectorAll(
        'button, [role="button"], input[type="button"], input[type="submit"], [onclick], a, div, span'
    ));
    for (const el of nodes) {
        const tag = el.tagName;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0' || style.pointerEvents === 'none') continue;
        const isSemantic = tag === 'BUTTON' || tag === 'INPUT' || tag === 'A'
            || el.hasAttribute('role') || el.hasAttribute('onclick');
        if (!isSemantic && style.cursor !== 'pointer') continue;
        // Skip bulky wrappers when smaller leaf clickable targets exist inside
        if ((tag === 'DIV' || tag === 'SPAN') && el.querySelector('button, a, input, [role="button"]')) continue;
        const b = el.getBoundingClientRect();
        if (b.width < 12 || b.height < 12 || b.width > 900 || b.height > 600) continue;
        if (b.right <= 0 || b.bottom <= 0 || b.left >= vw || b.top >= vh) continue;
        const cx = Math.round(b.left + b.width / 2);
        const cy = Math.round(b.top + b.height / 2);
        const key = `${Math.round(cx / 12)}:${Math.round(cy / 12)}`;
        if (seen.has(key)) continue;
        seen.add(key);
        const label = (
            el.getAttribute('aria-label') || el.getAttribute('title')
            || el.value || (el.innerText || '')
        ).replace(/\\s+/g, ' ').trim().slice(0, 45);
        const idHint = el.id ? `#${el.id}` : '';
        const clsHint = typeof el.className === 'string'
            ? el.className.trim().split(/\\s+/).slice(0, 2).map(c => '.' + c).join('')
            : '';
        if (!label && !idHint && !clsHint) continue;
        out.push({
            desc: `${tag.toLowerCase()}${idHint || clsHint}${label ? ' "' + label + '"' : ''} @ (${cx}, ${cy}) [${Math.round(b.width)}x${Math.round(b.height)}]`,
            cy,
            area: b.width * b.height,
        });
        if (out.length >= 40) break;
    }
    return out.slice(0, 25).map(i => i.desc);
}"""


async def _collect_browser_state_summary(page: Any, state: "PlaybackState") -> str:
    """Summarize live URL, frames, <video> readiness, visible coordinates, and prior attempt outcomes."""
    lines: list[str] = []
    page_url = getattr(page, "url", "")
    if isinstance(page_url, str) and page_url:
        lines.append(f"URL: {page_url[:140]}")

    frames = list(getattr(page, "frames", []) or [])
    if len(frames) > 1:
        child_urls = [getattr(f, "url", "")[:60] for f in frames[1:5] if isinstance(getattr(f, "url", ""), str)]
        lines.append(f"Child frames ({len(frames) - 1}): {child_urls}")
    else:
        lines.append("Child frames: 0")

    feature_total = 0
    feature_src = 0
    feature_playing = 0
    feature_errors = 0
    ad_playing = 0
    for target in frames or [page]:
        raw_url = getattr(target, "url", "")
        frame_url = raw_url if isinstance(raw_url, str) else ""
        if frame_url and is_ad_frame_url(frame_url):
            continue
        try:
            res = await target.evaluate(
                "() => Array.from(document.querySelectorAll('video')).map(v => { "
                "let cls = ''; "
                "for (let n = v, d = 0; n && d < 8; n = n.parentElement, d++) { "
                "cls += ' ' + (typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || ''); } "
                "return {src: v.currentSrc || v.src || '', muted: !!v.muted, paused: !!v.paused, "
                "rs: Number(v.readyState || 0), ns: Number(v.networkState || 0), "
                "err: v.error ? Number(v.error.code || 1) : 0, "
                "w: v.offsetWidth || 0, h: v.offsetHeight || 0, container: cls.trim()}; })"
            )
            if isinstance(res, list):
                for item in res:
                    if not isinstance(item, dict):
                        continue
                    src = str(item.get("src") or "")
                    w = int(item.get("w") or 0)
                    h = int(item.get("h") or 0)
                    is_ad = is_ad_video_entry(
                        frame_url, src,
                        muted=bool(item.get("muted", False)),
                        area=w * h, width=w, height=h,
                        container=str(item.get("container") or ""),
                    )
                    if is_ad:
                        if not item.get("paused"):
                            ad_playing += 1
                    else:
                        feature_total += 1
                        if src:
                            feature_src += 1
                        if not item.get("paused") and item.get("rs", 0) >= 2:
                            feature_playing += 1
                        if item.get("err", 0) > 0 or (src and item.get("ns") == 3):
                            feature_errors += 1
        except Exception:
            pass
    lines.append(
        f"Feature videos: {feature_total} (with_src={feature_src}, playing={feature_playing}); "
        f"ad videos playing: {ad_playing}"
    )
    if feature_errors > 0 and feature_playing == 0:
        lines.append(
            "PLAYER HEALTH WARNING: Active player reported a media/source error — "
            "look for and click another untried server/mirror tab (`page_state='mirror_selection'`)."
        )
    if ad_playing > 0 and feature_playing == 0:
        lines.append(
            "AD STATUS: Pre-roll ad is currently playing. If a countdown ('Ends in Xs' / 'Skip ad Xs') is shown, use action_type='wait'. Once 'Skip ad' / close is clickable, click it. Do NOT click Play/Pause while the ad is playing."
        )

    try:
        targets = await page.evaluate(_VISIBLE_TARGETS_JS)
        if isinstance(targets, list) and targets:
            lines.append("VISIBLE ON-SCREEN TARGETS (label @ (x, y) [WxH]):")
            for item in targets[:22]:
                lines.append(f"  - {item}")
    except Exception:
        pass

    try:
        scroll_info = await page.evaluate(
            "() => ({y: Math.round(window.scrollY || 0), "
            "h: Math.round(document.documentElement ? document.documentElement.scrollHeight : 0)})"
        )
        if isinstance(scroll_info, dict) and scroll_info.get("h"):
            lines.append(f"Scroll Y: {scroll_info.get('y', 0)} / {scroll_info['h']}px")
    except Exception:
        pass

    if state.tried_mirrors:
        lines.append("TRIED MIRRORS/SERVERS (do NOT pick these again): " + ", ".join(state.tried_mirrors[-8:]))
    if state.blocked_targets:
        blocked_fmt = [
            f"selector={s!r}" if s else f"pixel=({x}, {y})"
            for s, x, y in state.blocked_targets[-6:]
        ]
        lines.append("DO NOT PICK AGAIN (already clicked with 0 effect): " + ", ".join(blocked_fmt))
    if state.attempt_history:
        lines.append("PRIOR ATTEMPTS (do NOT repeat failed targets):")
        for entry in state.attempt_history[-4:]:
            lines.append(f"  - {entry}")
    return "\n".join(lines)


# ── Smart Polling Helpers ───────────────────────────────────────────────────

async def poll_until_playing(
    page: Any,
    is_playing_fn: Callable[[Any], Any],
    timeout_s: float = 1.5,
    interval_s: float = 0.15,
) -> bool:
    """
    Polls `is_playing_fn(page)` every `interval_s` up to `timeout_s`.
    Returns True immediately when playback is detected, eliminating
    wasteful fixed sleep delays.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        try:
            if await is_playing_fn(page):
                return True
        except Exception:
            pass
        await asyncio.sleep(interval_s)
    # Final check
    try:
        return bool(await is_playing_fn(page))
    except Exception:
        return False


# ── State Definition ────────────────────────────────────────────────────────

@dataclass
class PlaybackState:
    """Typed execution context passed across nodes in the playback state graph."""
    page: Any
    llm_manager: Any | None
    max_attempts: int = 6
    attempt: int = 0

    # Runtime flags
    is_playing: bool = False
    action_triggered: bool = False
    popup_seen: bool = False
    nav_after_action: bool = False
    ad_redirect_detected: bool = False
    origin_host: str = ""
    playing_started: bool = False

    # Cached successful strategy
    preferred_strategy: str | None = None
    preferred_payload: dict[str, Any] = field(default_factory=dict)
    preferred_reason: str = ""
    preferred_failures: int = 0

    # Last executed action
    last_page_state: str = "unknown"
    last_action_type: str | None = None
    last_selector: str | None = None
    last_pixel: tuple[int, int] | None = None
    last_action_reason: str = ""
    is_unblocking_action: bool = False
    prev_step_unblocked: bool = False
    attempt_history: list[str] = field(default_factory=list)
    blocked_targets: list[tuple[str | None, int | None, int | None]] = field(default_factory=list)
    popup_target_hits: dict[str, int] = field(default_factory=dict)
    tried_mirrors: list[str] = field(default_factory=list)

    def record_popup_hit(self, selector: str | None, px: int | None, py: int | None) -> int:
        """Track popup triggers per target; block repeated pointer-hijacked targets."""
        key = selector or (f"{px // 16}:{py // 16}" if px is not None and py is not None else "unknown")
        hits = self.popup_target_hits.get(key, 0) + 1
        self.popup_target_hits[key] = hits
        if hits >= 2:
            self.blocked_targets.append((selector, px, py))
        return hits

    def record_mirror_switch(self, selector: str | None, px: int | None, py: int | None, reason: str = "") -> None:
        """Record a tried mirror and clear viewport pixel blocks so the newly loaded player can be operated."""
        label = selector or (f"({px}, {py})" if px is not None and py is not None else reason[:40] or "mirror")
        if label not in self.tried_mirrors:
            self.tried_mirrors.append(label)
        # Keep previously failed mirror selectors blocked, but clear center-player pixel blocks
        # because the new mirror mounts its own player in the same viewport region.
        self.blocked_targets = [(s, bx, by) for s, bx, by in self.blocked_targets if s]
        if selector:
            self.blocked_targets.append((selector, px, py))
        self.popup_target_hits.clear()

    def is_target_blocked(self, selector: str | None, px: int | None, py: int | None) -> bool:
        """True if this selector or nearby pixel (<=16px) already failed with zero effect."""
        for b_sel, bx, by in self.blocked_targets:
            if selector and b_sel and selector == b_sel:
                return True
            if px is not None and py is not None and bx is not None and by is not None:
                if abs(px - bx) <= 16 and abs(py - by) <= 16:
                    return True
        return False

    # Diagnostics
    history: list[str] = field(default_factory=list)

    def record_transition(self, node_name: str, message: str = "") -> None:
        entry = f"[{node_name}] {message}".strip()
        self.history.append(entry)
        logger.info(f"[PlaybackGraph] {entry}")

    def remember_strategy(self, name: str, reason: str, payload: dict | None = None) -> None:
        self.preferred_strategy = name
        self.preferred_reason = reason
        self.preferred_payload = payload or {}
        self.preferred_failures = 0
        logger.info(f"[PlaybackGraph] Cached successful playback strategy: {name} ({reason})")

    def invalidate_strategy(self) -> None:
        if self.preferred_strategy:
            logger.info(
                f"[PlaybackGraph] Clearing stale cached strategy {self.preferred_strategy}; "
                "falling back to full strategy stack."
            )
        self.preferred_strategy = None
        self.preferred_payload = {}
        self.preferred_reason = ""
        self.preferred_failures = 0


# ── Event Listener Scope (Context Manager) ──────────────────────────────────

class PlaybackListenerScope:
    """
    Context manager that safely binds browser dialog, popup, and navigation
    listeners to the PlaybackState and ensures 100% leak-free cleanup.
    """
    def __init__(self, state: PlaybackState):
        self.state = state
        self._on_dialog_handler: Any = None
        self._on_popup_handler: Any = None
        self._on_nav_handler: Any = None

    async def __aenter__(self) -> PlaybackListenerScope:
        page = self.state.page

        def _host_of(raw_url: Any) -> str:
            return (urlparse(raw_url).hostname or "").lower() if isinstance(raw_url, str) and raw_url else ""

        self.state.origin_host = _host_of(getattr(page, "url", ""))

        def _on_dialog(dialog: Any) -> None:
            logger.info(f"[PlaybackGraph] Auto-dismissing browser dialog: {dialog.type} — '{dialog.message[:60]}'")
            asyncio.ensure_future(dialog.dismiss())

        def _on_popup(new_page: Any) -> None:
            self.state.popup_seen = True
            popup_url = getattr(new_page, "url", "")
            popup_label = popup_url[:80] if isinstance(popup_url, str) else ""
            logger.info(f"[PlaybackGraph] Detected & closing popup window: {popup_label}")
            asyncio.ensure_future(new_page.close())

        def _on_nav(frame: Any) -> None:
            if frame == page.main_frame and self.state.action_triggered:
                new_url = getattr(frame, "url", "")
                new_host = _host_of(new_url)
                if self.state.origin_host and new_host and new_host != self.state.origin_host:
                    self.state.ad_redirect_detected = True
                self.state.nav_after_action = True
                nav_label = new_url[:80] if isinstance(new_url, str) else ""
                logger.info(f"[PlaybackGraph] Page navigation/refresh detected: {nav_label}")

        self._on_dialog_handler = _on_dialog
        self._on_popup_handler = _on_popup
        self._on_nav_handler = _on_nav

        if hasattr(page, "on"):
            page.on("dialog", _on_dialog)
            page.on("framenavigated", _on_nav)
        ctx = getattr(page, "context", None)
        if ctx is not None and hasattr(ctx, "on"):
            ctx.on("page", _on_popup)
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        page = self.state.page
        try:
            if self._on_dialog_handler:
                page.remove_listener("dialog", self._on_dialog_handler)
        except Exception:
            pass
        try:
            if self._on_popup_handler:
                page.context.remove_listener("page", self._on_popup_handler)
        except Exception:
            pass
        try:
            if self._on_nav_handler:
                page.remove_listener("framenavigated", self._on_nav_handler)
        except Exception:
            pass


# ── Playback Graph Implementation ───────────────────────────────────────────

class PlaybackGraph:
    """
    State Graph coordinating playback automation.
    Nodes:
      - node_detect_autoplay
      - node_cached_strategy
      - node_pre_pass_unblock
      - node_fast_heuristics
      - node_inspect_page
      - node_llm_action
      - node_execute_action
      - node_popup_recovery
      - node_post_click_recovery
      - node_confirm_fullscreen
    """

    def __init__(
        self,
        is_playing_fn: Callable[[Any], Any],
        pre_pass_fn: Callable[[Any], Any] | None,
        force_play_js_fn: Callable[[Any], Any],
        try_direct_play_fn: Callable[[Any, int], Any] | None,
        media_session_fn: Callable[[Any], Any],
        request_fullscreen_fn: Callable[[Any], Any],
        goal_reached_fn: Callable[[Any], Any] | None = None,
        skip_fullscreen: bool = False,
    ):
        self.is_playing_fn = is_playing_fn
        self.goal_reached_fn = goal_reached_fn or is_playing_fn
        self.skip_fullscreen = skip_fullscreen
        self.pre_pass_fn = pre_pass_fn
        self.force_play_js_fn = force_play_js_fn
        self.try_direct_play_fn = try_direct_play_fn
        self.media_session_fn = media_session_fn
        self.request_fullscreen_fn = request_fullscreen_fn

    async def _confirm_goal(self, state: PlaybackState, reason: str) -> bool:
        """Verify goal completion, skipping fullscreen enforcement when extract-only."""
        if self.skip_fullscreen:
            return bool(await self.goal_reached_fn(state.page))
        return await self.node_confirm_fullscreen(state, reason)

    async def run(self, state: PlaybackState) -> bool:
        """Executes the playback state graph until playback is confirmed or attempts exhausted."""
        if not state.llm_manager:
            return False

        async with PlaybackListenerScope(state):
            # Node 0: Initial Autoplay / Ready check
            if await self.node_detect_autoplay(state):
                return True

            # Node 0.5: MediaSession fast kick
            state.action_triggered = True
            if await self.media_session_fn(state.page):
                state.remember_strategy("media_session", "MediaSession pre-kick")
                if await self._confirm_goal(state, "MediaSession pre-kick"):
                    return True

            # Main Agentic Cycle Loop (Observe with Eyes -> Act with Hands -> Re-observe)
            total_cycles = state.max_attempts
            max_popup_bonus = 2
            max_mirror_bonus = 4
            attempt = 0
            while attempt < total_cycles:
                state.prev_step_unblocked = bool(
                    attempt > 0
                    and (
                        state.is_unblocking_action
                        or state.popup_seen
                        or state.ad_redirect_detected
                        or state.last_action_type in {"hover", "scroll", "back", "key_press", "wait"}
                    )
                )
                state.is_unblocking_action = False
                state.attempt = attempt + 1
                attempt += 1
                state.popup_seen = False
                state.nav_after_action = False
                state.playing_started = False
                state.action_triggered = False

                state.record_transition("AttemptStart", f"Cycle {state.attempt}/{total_cycles}")

                # Check if goal is already satisfied at attempt entry
                if await self.goal_reached_fn(state.page):
                    state.record_transition("AutoplayDetected", f"Playing at attempt {state.attempt} entry")
                    if await self._confirm_goal(state, f"attempt {state.attempt} entry"):
                        return True

                # Step 1: Cached Strategy Replay (if available)
                if state.preferred_strategy:
                    if await self.node_cached_strategy(state):
                        if await self._confirm_goal(state, f"cached {state.preferred_strategy} replay"):
                            return True
                    state.preferred_failures += 1
                    if state.preferred_failures >= 2:
                        state.invalidate_strategy()
                    else:
                        continue

                # Step 2: Unblock Layer (ARIA + JS consent/ad pre-pass)
                if await self.node_pre_pass_unblock(state):
                    if await self._confirm_goal(state, "pre-pass unblock"):
                        return True

                # Step 3: Fast Heuristics Layer (Force Play JS & Direct Play)
                if await self.node_fast_heuristics(state):
                    if await self._confirm_goal(state, "fast heuristics"):
                        return True

                # Step 4: Page Inspection (Screenshot + ARIA + State + Clean HTML)
                inspection_data = await self.node_inspect_page(state)
                if not inspection_data:
                    state.record_transition("InspectFailed", "Could not capture inspection data")
                    break

                # Step 5: Vision LLM State Diagnosis & Action Planning
                used_fast_lookup = not (state.attempt > 1 and not state.prev_step_unblocked)
                plan = await self.node_llm_action(state, inspection_data)
                if (
                    used_fast_lookup
                    and plan
                    and plan.get("action_type") in {"click", "double_click", "dom_click"}
                    and state.is_target_blocked(plan.get("selector"), plan.get("pixel_x"), plan.get("pixel_y"))
                ):
                    logger.info(
                        "[PlaybackGraph] Rejecting repeated blocked target %s — forcing fresh Vision reasoning.",
                        plan.get("selector") or (plan.get("pixel_x"), plan.get("pixel_y")),
                    )
                    state.prev_step_unblocked = False
                    plan = await self.node_llm_action(state, inspection_data, force_think=True)
                action_type = plan.get("action_type") if plan else None
                if not plan or not action_type:
                    state.record_transition("NoActionPlanned", "LLM returned no actionable plan")
                    break
                if action_type == "abort":
                    state.record_transition("VisionAbort", f"Vision aborted: {plan.get('reason', '')}")
                    break
                if action_type in {"click", "dom_click"} and not plan.get("selector") and plan.get("pixel_x") is None:
                    state.record_transition("NoActionPlanned", "LLM returned no selector or coordinates")
                    break
                if action_type == "done":
                    if await self._confirm_goal(state, "vision done"):
                        return True
                    state.attempt_history.append(f"Cycle {state.attempt}: done -> playback not confirmed yet")
                    continue

                # Step 6: Action Execution (Hands)
                state.popup_seen = False
                acted = await self.node_execute_action(state, plan)
                if action_type in {"wait", "scroll", "hover", "key_press", "back"}:
                    if await self._confirm_goal(state, f"vision {action_type}"):
                        return True
                    state.attempt_history.append(
                        f"Cycle {state.attempt}: {action_type} selector={state.last_selector!r} pixel={state.last_pixel} -> executed"
                    )
                    continue

                # Step 7: Unexpected Popup / Redirect Recovery (always re-inspect with Vision)
                if state.ad_redirect_detected:
                    logger.warning("[PlaybackGraph] Cross-origin ad redirect detected — navigating back.")
                    state.ad_redirect_detected = False
                    state.attempt_history.append(
                        f"Cycle {state.attempt}: {action_type} selector={state.last_selector!r} pixel={state.last_pixel} -> AD REDIRECT (navigated back)"
                    )
                    await ComputerUse(state.page).go_back()
                    await asyncio.sleep(0.8)
                    if max_popup_bonus > 0:
                        total_cycles += 1
                        max_popup_bonus -= 1
                    continue

                if acted:
                    await self.node_popup_recovery(state, plan)
                    if state.ad_redirect_detected:
                        logger.warning("[PlaybackGraph] Cross-origin ad redirect during settle — navigating back.")
                        state.ad_redirect_detected = False
                        state.attempt_history.append(
                            f"Cycle {state.attempt}: {action_type} selector={state.last_selector!r} pixel={state.last_pixel} -> AD REDIRECT (navigated back)"
                        )
                        await ComputerUse(state.page).go_back()
                        await asyncio.sleep(0.8)
                        continue
                    if state.popup_seen:
                        logger.info("[PlaybackGraph] Unexpected popup closed — re-inspecting page with Vision.")
                        bx, by = state.last_pixel if state.last_pixel else (None, None)
                        state.record_popup_hit(state.last_selector, bx, by)
                        hint = (
                            "pointer click hijacked — prefer dom_click on selector or another target"
                            if action_type == "click"
                            else "still paused"
                        )
                        state.attempt_history.append(
                            f"Cycle {state.attempt}: {action_type} selector={state.last_selector!r} pixel={state.last_pixel} -> POPUP OPENED & CLOSED ({hint})"
                        )
                        if max_popup_bonus > 0:
                            total_cycles += 1
                            max_popup_bonus -= 1
                        await asyncio.sleep(0.4)
                        continue
                    if await self._confirm_goal(state, f"attempt {state.attempt} action"):
                        return True
                    if plan.get("page_state") == "mirror_selection" and action_type in {"click", "dom_click"}:
                        bx, by = state.last_pixel if state.last_pixel else (None, None)
                        state.record_mirror_switch(state.last_selector, bx, by, reason=plan.get("reason", ""))
                        state.attempt_history.append(
                            f"Cycle {state.attempt}: switched mirror via {state.last_selector or state.last_pixel} -> inspect & play new player"
                        )
                        if max_mirror_bonus > 0:
                            total_cycles += 1
                            max_mirror_bonus -= 1
                        await asyncio.sleep(0.6)
                        continue

                if action_type in {"click", "double_click", "dom_click"}:
                    bx, by = state.last_pixel if state.last_pixel else (None, None)
                    state.blocked_targets.append((state.last_selector, bx, by))
                state.attempt_history.append(
                    f"Cycle {state.attempt}: {action_type} selector={state.last_selector!r} pixel={state.last_pixel} -> no playback yet"
                )
                # Step 8: Non-UI Web API kick only (video.play()) before re-observing with Eyes
                if await self.node_post_click_recovery(state):
                    return True

        logger.warning("[PlaybackGraph] All attempts exhausted without confirmed playback.")
        return False

    # ── Node Implementations ────────────────────────────────────────────────

    async def node_detect_autoplay(self, state: PlaybackState) -> bool:
        """Fast check: is the media element already active/autoplayed?"""
        if await self.goal_reached_fn(state.page):
            state.record_transition("DetectAutoplay", "Video already playing via autoplay")
            return await self._confirm_goal(state, "autoplay")
        return False

    async def node_cached_strategy(self, state: PlaybackState) -> bool:
        """Replay a previously successful strategy for this session."""
        strategy = state.preferred_strategy
        state.record_transition("ReplayStrategy", f"Replaying cached strategy: {strategy}")
        state.action_triggered = True

        if strategy == "media_session":
            return bool(await self.media_session_fn(state.page))
        if strategy == "pre_pass_unblock":
            dismissed = await self.pre_pass_fn(state.page)
            if dismissed:
                await poll_until_playing(state.page, self.is_playing_fn, timeout_s=1.5)
            return bool(await self.is_playing_fn(state.page))
        if strategy == "force_play_js":
            return bool(await self.force_play_js_fn(state.page))
        if strategy == "direct_play":
            return bool(await self.try_direct_play_fn(state.page, max_click_retries=3))

        if strategy in {"llm_selector", "llm_pixel", "heuristic_pixel"}:
            return await self._replay_click_payload(state, strategy)

        return False

    async def _replay_click_payload(self, state: PlaybackState, strategy: str) -> bool:
        cu = ComputerUse(state.page)
        payload = state.preferred_payload
        for retry_index in range(1, 4):
            clicked = False
            if strategy == "llm_selector" and payload.get("selector"):
                if payload.get("prefer_dom"):
                    clicked = await cu.click_by_selector(payload["selector"], prefer_dom=True)
                else:
                    clicked = await cu.click_by_selector(payload["selector"])
            elif strategy == "llm_pixel" and payload.get("pixel_x") is not None:
                clicked = await cu.click_at_pixel(int(payload["pixel_x"]), int(payload["pixel_y"]))
                if clicked:
                    await self.request_fullscreen_fn(state.page)
            elif strategy == "heuristic_pixel":
                clicked = await cu.find_play_by_pixel()
                if clicked:
                    await self.request_fullscreen_fn(state.page)

            if not clicked:
                return False

            if await poll_until_playing(state.page, self.is_playing_fn, timeout_s=1.5):
                state.record_transition("ReplaySuccess", f"Cached {strategy} succeeded on retry {retry_index}")
                return True

            dismissed = await self.pre_pass_fn(state.page) if self.pre_pass_fn else 0
            saw_popup = state.popup_seen
            state.popup_seen = False
            if dismissed or saw_popup:
                logger.info(f"[PlaybackGraph] Handled overlay during cached {strategy} replay ({retry_index}/3)")

        return False

    async def node_pre_pass_unblock(self, state: PlaybackState) -> bool:
        """Optional legacy pre-pass; skipped when vision handles overlays cleanly."""
        if not self.pre_pass_fn:
            return False
        state.record_transition("PrePassUnblock", "Running pre-pass unblock")
        state.action_triggered = True
        dismissed = await self.pre_pass_fn(state.page)
        if dismissed:
            if await poll_until_playing(state.page, self.is_playing_fn, timeout_s=1.5):
                state.remember_strategy("pre_pass_unblock", "pre-pass unblock")
                return True
        return False

    async def node_fast_heuristics(self, state: PlaybackState) -> bool:
        """Run Web API video.play() check; UI clicking stays in Eyes+Hands."""
        state.record_transition("FastHeuristics", "Checking force_play_js")
        state.action_triggered = True

        if await self.force_play_js_fn(state.page):
            state.remember_strategy("force_play_js", "force video.play()")
            return True

        if self.try_direct_play_fn and await self.try_direct_play_fn(state.page, max_click_retries=3):
            state.remember_strategy("direct_play", "accessibility/direct play")
            return True

        return False

    async def node_inspect_page(self, state: PlaybackState) -> dict[str, Any] | None:
        """Capture screenshot, ARIA snapshot, and interaction-safe HTML."""
        state.record_transition("InspectPage", "Capturing screenshot and ARIA tree")
        page = state.page
        cu = ComputerUse(page)

        vp = page.viewport_size or {"width": 1920, "height": 1080}
        vp_w, vp_h = vp["width"], vp["height"]

        try:
            screenshot_bytes = await cu.screenshot(quality=80)
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode()
        except Exception as e:
            logger.warning(f"[PlaybackGraph] Screenshot failed: {e}")
            return None

        # Capture compact ARIA tree (skipping ad / blank frames)
        aria_tree = await cu.aria_snapshot()
        for frame in page.frames[1:]:
            f_url = getattr(frame, "url", "") or ""
            if f_url.startswith("about:") or is_ad_frame_url(f_url):
                continue
            try:
                frame_snap = await cu.aria_snapshot_for_frame(frame)
                if frame_snap:
                    aria_tree += f"\n# iframe ({f_url[:60]})\n{frame_snap}"
            except Exception:
                pass

        # Capture HTML (lazy traversal limited to non-ad frames to prevent memory bloat)
        try:
            raw_html = await page.content()
            for frame in page.frames[1:]:
                f_url = getattr(frame, "url", "") or ""
                if f_url.startswith("about:") or is_ad_frame_url(f_url):
                    continue
                try:
                    f_html = await frame.content()
                    if f_html and len(f_html) > 500:
                        raw_html += f"\n<!-- IFRAME ({f_url[:80]}) -->\n" + f_html
                except Exception:
                    pass
            interact_html = _clean_for_interaction(raw_html, max_len=5000)
        except Exception as e:
            logger.warning(f"[PlaybackGraph] HTML capture error: {e}")
            interact_html = ""

        state_summary = await _collect_browser_state_summary(page, state)

        return {
            "screenshot_b64": screenshot_b64,
            "aria_tree": aria_tree,
            "interact_html": interact_html,
            "state_summary": state_summary,
            "vp_w": vp_w,
            "vp_h": vp_h,
        }

    async def node_llm_action(
        self,
        state: PlaybackState,
        inspection: dict[str, Any],
        *,
        force_think: bool = False,
    ) -> dict[str, Any] | None:
        """Query vision LLM for state diagnosis and the right next action."""
        state.record_transition("LLMActionPlan", f"Querying LLM (attempt {state.attempt})")
        try:
            result = await state.llm_manager.execute(
                Prompts.agentic_interact(
                    inspection["interact_html"],
                    state.attempt - 1,
                    aria_snapshot=inspection["aria_tree"],
                    viewport_width=inspection["vp_w"],
                    viewport_height=inspection["vp_h"],
                    state_summary=inspection.get("state_summary", ""),
                ),
                inspection["screenshot_b64"],
                # Keep modal/overlay transitions fast; reason deeply when playback stalls or a target repeats.
                think=force_think or (state.attempt > 1 and not state.prev_step_unblocked),
            )
            plan = parse_vision_plan(result)
            page_state = plan["page_state"]
            action_type = plan["action_type"]
            selector = plan["selector"]
            pixel_x, pixel_y = plan["pixel_x"], plan["pixel_y"]
            reason = plan["reason"]

            state.last_page_state = page_state
            state.last_action_type = action_type
            state.last_selector = selector
            state.last_pixel = (pixel_x, pixel_y) if (pixel_x is not None and pixel_y is not None) else None
            state.last_action_reason = reason

            reason_ctx = f"{page_state} {reason} {selector or ''}"
            state.is_unblocking_action = bool(_UNBLOCKING_RE.search(reason_ctx))

            logger.info(
                f"[PlaybackGraph] Vision plan: state={page_state} action={action_type} "
                f"selector={selector!r} pixel={state.last_pixel} "
                f"unblocking={state.is_unblocking_action} — {reason}"
            )
            return plan
        except Exception as e:
            logger.warning(f"[PlaybackGraph] LLM execution failed: {e}")
            return None

    async def node_execute_action(self, state: PlaybackState, plan: dict[str, Any]) -> bool:
        """Execute the vision-planned Hand action using mouse, keyboard, scroll, or DOM click."""
        cu = ComputerUse(state.page)
        action_type = plan.get("action_type") or "click"
        selector = plan.get("selector")
        pixel_x = plan.get("pixel_x")
        pixel_y = plan.get("pixel_y")
        reason = plan.get("reason", "")

        if action_type == "wait":
            state.record_transition("VisionWait", f"Waiting for page/player to settle — {reason}")
            await asyncio.sleep(2.0)
            return True

        if action_type == "scroll":
            direction = plan.get("direction") or "down"
            state.record_transition("VisionScroll", f"Scrolling {direction} — {reason}")
            await cu.scroll(direction, 450)
            await asyncio.sleep(0.6)
            return True

        if action_type == "key_press":
            key = plan.get("key") or selector or "Escape"
            state.record_transition("VisionKey", f"Pressing key {key!r} — {reason}")
            state.action_triggered = True
            await cu.press_key(key)
            await asyncio.sleep(0.5)
            return True

        if action_type == "back":
            state.record_transition("VisionBack", f"Navigating back — {reason}")
            state.action_triggered = True
            ok = await cu.go_back()
            await asyncio.sleep(1.0)
            return ok

        if action_type == "hover":
            state.record_transition("VisionHover", f"Hovering cursor — {reason}")
            hovered = False
            if pixel_x is not None and pixel_y is not None:
                hovered = await cu.hover_at_pixel(int(pixel_x), int(pixel_y))
            elif selector:
                hovered = await cu.hover_by_selector(selector)
            if hovered:
                await asyncio.sleep(0.5)
            return hovered

        prefer_dom = action_type == "dom_click"
        if action_type == "double_click":
            if pixel_x is not None and pixel_y is not None:
                ok = await cu.double_click_at_pixel(int(pixel_x), int(pixel_y))
                if ok:
                    state.action_triggered = True
                    logger.info(f"[PlaybackGraph] Hand double-click: ({pixel_x}, {pixel_y}) — {reason}")
                    return True
            if selector:
                ok = await cu.click_by_selector(selector)
                if ok:
                    state.action_triggered = True
                    return True
            return False

        clicked = False

        # Tier 1: Targeted DOM/Selector click (when prefer_dom=False, ComputerUse moves cursor to element center and clicks)
        if selector:
            clicked = (
                await cu.click_by_selector(selector, prefer_dom=True)
                if prefer_dom
                else await cu.click_by_selector(selector)
            )
            if clicked:
                state.action_triggered = True
                mode = "DOM selector" if prefer_dom else "Hand selector"
                logger.info(f"[PlaybackGraph] Clicked {mode}: {selector!r} — {reason}")
                if prefer_dom:
                    await asyncio.sleep(1.5)

        # Tier 2: Vision Pixel Coordinates (Hand cursor moves smoothly to visual target and clicks)
        is_unblocking = bool(plan.get("unblocking")) or state.is_unblocking_action
        if not clicked and pixel_x is not None and pixel_y is not None:
            try:
                clicked = await cu.click_at_pixel(int(pixel_x), int(pixel_y))
                if clicked:
                    state.action_triggered = True
                    logger.info(f"[PlaybackGraph] Hand clicked LLM pixel: ({pixel_x}, {pixel_y}) — {reason}")
                    if not self.skip_fullscreen and not is_unblocking:
                        await self.request_fullscreen_fn(state.page)
            except Exception as e:
                logger.debug(f"[PlaybackGraph] Hand pixel click error: {e}")

        return clicked

    async def node_popup_recovery(self, state: PlaybackState, plan: dict[str, Any]) -> None:
        """Poll briefly after a Hand action; never blind-loop clicks — let Vision re-observe."""
        selector = plan.get("selector")
        prefer_dom = plan.get("action_type") == "dom_click"
        px, py = plan.get("pixel_x"), plan.get("pixel_y")

        wait_s = 2.0 if state.is_unblocking_action else 1.5
        if not await poll_until_playing(state.page, self.goal_reached_fn, timeout_s=wait_s):
            return
        if state.popup_seen or state.ad_redirect_detected:
            return

        # Record strategy only when the action genuinely started playback cleanly
        if selector:
            state.remember_strategy(
                "llm_selector",
                f"LLM selector click on attempt {state.attempt}",
                {"selector": selector, "prefer_dom": prefer_dom},
            )
        elif px is not None and py is not None:
            state.remember_strategy(
                "llm_pixel",
                f"LLM pixel click on attempt {state.attempt}",
                {"pixel_x": px, "pixel_y": py},
            )

    async def node_post_click_recovery(self, state: PlaybackState) -> bool:
        """Try Web API video.play() only if ready; otherwise yield cleanly back to Vision."""
        if await self.force_play_js_fn(state.page):
            state.remember_strategy("force_play_js", "post-click force video.play()")
            if await self._confirm_goal(state, "post-click force video.play()"):
                return True
        return False

    async def node_confirm_fullscreen(self, state: PlaybackState, reason: str) -> bool:
        """Verifies playback is active and requests fullscreen with page-refresh recovery."""
        if not await self.is_playing_fn(state.page):
            state.record_transition("FullscreenRejected", f"Playback not active after {reason}")
            return False

        state.playing_started = True
        # Bounded fullscreen confirmation (up to 4 attempts instead of 10)
        for fs_attempt in range(1, 5):
            logger.info(
                f"[PlaybackGraph] Video confirmed active after {reason}; "
                f"requesting fullscreen ({fs_attempt}/4)"
            )
            state.action_triggered = True
            state.nav_after_action = False

            await self.request_fullscreen_fn(state.page)
            await asyncio.sleep(1.0)

            if state.nav_after_action:
                logger.warning(
                    f"[PlaybackGraph] Page refreshed after fullscreen ({fs_attempt}/4); recovering playback"
                )
                state.nav_after_action = False
                state.action_triggered = False
                state.playing_started = False
                await asyncio.sleep(0.8)
                if await self.force_play_js_fn(state.page):
                    continue
                return False

            if await self.is_playing_fn(state.page):
                state.record_transition("PlaybackReady", "Playback active & fullscreen confirmed")
                return True

            logger.warning(f"[PlaybackGraph] Playback stopped after fullscreen request ({fs_attempt}/4); retrying")
            if await self.force_play_js_fn(state.page):
                continue
            return False

        return False
