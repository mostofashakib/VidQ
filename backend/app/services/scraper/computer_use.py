"""
ComputerUse — centralized interface for all browser interaction activities.

Screenshots, button clicks, scrolling, and keyboard input all flow through
this class.  Element selection uses the DOM accessibility tree (Playwright
ARIA APIs: aria_snapshot + get_by_role) as the primary strategy, with CSS
selector fallback for non-standard players that don't expose proper ARIA.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.services.scraper.media import is_ad_frame_url

logger = logging.getLogger("ComputerUse")


class ComputerUse:
    """
    Wraps a Playwright Page and provides reliable browser interactions
    via the DOM accessibility tree, with CSS selector fallback.

    Usage:
        cu = ComputerUse(page)
        screenshot_bytes = await cu.screenshot()
        tree = await cu.aria_snapshot()
        await cu.click_by_role("button", name="Play")
        await cu.scroll("down", 300)
    """

    def __init__(self, page):
        self._page = page

    def _non_ad_targets(self) -> list[Any]:
        """Return the main page followed by non-ad, non-blank child frames."""
        children = [
            f for f in self._page.frames[1:]
            if not (getattr(f, "url", "") or "").startswith("about:")
            and not is_ad_frame_url(getattr(f, "url", "") or "")
        ]
        return [self._page, *children]

    # ── Read operations ──────────────────────────────────────────────────────

    async def screenshot(self, quality: int = 80, full_page: bool = False) -> bytes:
        """Capture the current viewport (or full page) as JPEG bytes."""
        return await self._page.screenshot(
            type="jpeg", quality=quality, full_page=full_page
        )

    async def aria_snapshot(self) -> str:
        """
        Capture the DOM accessibility tree as a compact YAML-like string.
        Covers the main frame only.  Returns empty string on failure.
        """
        try:
            snap = await self._page.aria_snapshot()
            return snap or ""
        except Exception as e:
            logger.debug(f"aria_snapshot failed: {e}")
            return ""

    async def aria_snapshot_for_frame(self, frame) -> str:
        """Capture the accessibility snapshot for a specific child frame."""
        try:
            snap = await frame.aria_snapshot()
            return snap or ""
        except Exception as e:
            logger.debug(f"aria_snapshot (frame) failed: {e}")
            return ""

    # ── Click operations ──────────────────────────────────────────────────────

    async def click_by_role(
        self,
        role: str,
        name: str | None = None,
        exact: bool = False,
    ) -> bool:
        """
        Click an element by ARIA role and optional accessible name.
        Checks the main frame, then each child frame, in order.
        This is the most reliable click method — it survives CSS/class renames.
        """
        for target in self._non_ad_targets():
            try:
                kwargs: dict = {}
                if name is not None:
                    kwargs["name"] = name
                    kwargs["exact"] = exact
                locator = target.get_by_role(role, **kwargs)
                count = await locator.count()
                if count > 0:
                    await locator.first.click(timeout=3000)
                    frame_label = "main" if target is self._page else target.url[:40]
                    logger.info(
                        f"ARIA click: role={role!r} name={name!r} ({frame_label})"
                    )
                    return True
            except Exception:
                pass
        return False

    async def _click_selector_on_target(
        self,
        target: Any,
        selector: str,
        is_main: bool,
        prefer_dom: bool,
    ) -> bool:
        """Attempt click inside a single page or child frame using native/DOM strategy order."""
        frame_label = "main" if is_main else (getattr(target, "url", "") or "")[:40]

        async def _dom_click() -> bool:
            try:
                hit = await target.evaluate(
                    "(sel) => { const el = document.querySelector(sel); "
                    "if (el) { el.click(); return true; } return false; }",
                    selector,
                )
                if hit:
                    logger.info(f"{'DOM' if is_main else 'Frame DOM'} click: {selector}" + ("" if is_main else f" ({frame_label})"))
                    return True
            except Exception:
                pass
            return False

        async def _native_click() -> bool:
            try:
                el = await target.query_selector(selector) if hasattr(target, "query_selector") else None
                if el and await el.is_visible():
                    box = await el.bounding_box()
                    if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                        cx = int(box["x"] + box["width"] / 2)
                        cy = int(box["y"] + box["height"] / 2)
                        if await self.click_at_pixel(cx, cy):
                            logger.info(
                                f"{'Hand' if is_main else 'Frame hand'} click: {selector} ({cx},{cy})"
                                + ("" if is_main else f" ({frame_label})")
                            )
                            return True
                    await el.click(timeout=2500, force=False)
                    logger.info(f"{'Native' if is_main else 'Frame native'} click: {selector}" + ("" if is_main else f" ({frame_label})"))
                    return True
                if is_main:
                    await target.click(selector, timeout=2500, force=False)
                    logger.info(f"Native click: {selector}")
                    return True
                return False
            except Exception:
                return False

        steps = (_dom_click, _native_click) if prefer_dom else (_native_click, _dom_click)
        for step in steps:
            if await step():
                return True
        return False

    async def click_by_selector(self, selector: str, prefer_dom: bool = False) -> bool:
        """
        Click by CSS or `text:` selector across the main page and child frames.

        When `prefer_dom=True` (e.g. JS click-facade overlays with pointer
        click-hijacks), invokes DOM `.click()` before Playwright pointer clicks.
        """
        sel_stripped = selector.strip()
        if sel_stripped.lower().startswith("text:"):
            label = sel_stripped.split(":", 1)[1].strip().strip("\"'")
            if label and await self._click_by_visible_text(label):
                return True
            return False

        for target in self._non_ad_targets():
            if await self._click_selector_on_target(target, selector, is_main=(target is self._page), prefer_dom=prefer_dom):
                return True

        # If vision supplied a plain button label (e.g. "Close & Play") without `text:`, click it via visible text.
        if not prefer_dom and not any(ch in sel_stripped for ch in ".#[]>:()"):
            return await self._click_by_visible_text(sel_stripped)
        return False

    async def _click_by_visible_text(self, label: str) -> bool:
        """Locate visible button/text across non-ad frames and move Hand cursor to click its box."""
        if not label:
            return False
        for target in self._non_ad_targets():
            try:
                loc = target.get_by_text(label, exact=False).first
                if await loc.is_visible():
                    box = await loc.bounding_box()
                    if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                        cx = int(box["x"] + box["width"] / 2)
                        cy = int(box["y"] + box["height"] / 2)
                        if await self.click_at_pixel(cx, cy):
                            logger.info(f"Hand text click: {label!r} ({cx},{cy})")
                            return True
                    await loc.click(timeout=2500)
                    logger.info(f"Text click: {label!r}")
                    return True
            except Exception:
                continue
        return False

    async def click(
        self,
        selector: str | None = None,
        role: str | None = None,
        name: str | None = None,
        prefer_dom: bool = False,
    ) -> bool:
        """
        Smart click: tries ARIA role first (when role/name are provided),
        then falls back to CSS selector.
        """
        if role:
            if await self.click_by_role(role, name=name):
                return True
        if selector:
            return await self.click_by_selector(selector, prefer_dom=prefer_dom)
        return False

    async def find_and_click_play(self, allow_pixel_fallback: bool = True) -> bool:
        """
        Locate and click a play button using the accessibility tree.
        Tries exact ARIA names, non-exact variants, and optionally pixel coordinates.
        """
        exact_names = [
            "Play", "play",
            "Play video", "Play Video",
            "Play/Pause", "play/pause",
            "Start", "start",
            "Resume", "resume",
        ]
        for name in exact_names:
            if await self.click_by_role("button", name=name, exact=True):
                return True

        # Non-exact: catches "Play movie", "Play episode", "Play S01E01", etc.
        if await self.click_by_role("button", name="Play", exact=False):
            return True

        if allow_pixel_fallback and await self.find_play_by_pixel():
            return True

        return False

    async def find_and_click_consent(self) -> int:
        """
        Find and click consent / cookie-acceptance buttons using the
        accessibility tree.  Returns the number of elements clicked.

        Complements the JS-based _pre_pass_unblock; catches buttons that
        the DOM text scan misses (e.g. labelled via aria-label only).
        """
        accept_phrases = {
            "accept all", "accept cookies", "accept", "i accept",
            "agree to all", "agree", "got it", "ok", "allow all",
            "allow cookies", "consent", "i understand", "continue",
            "i am 18", "18+", "enter site",
        }
        clicked = 0
        for target in self._non_ad_targets():
            for sel in (
                "button, input[type='button'], input[type='submit'], [role='button']",
                "a",
            ):
                try:
                    buttons = target.locator(sel)
                    count = await buttons.count()
                    for i in range(min(count, 80)):
                        btn = buttons.nth(i)
                        try:
                            if not await btn.is_visible():
                                continue
                            aria_label = (await btn.get_attribute("aria-label") or "").strip().lower()
                            val_text = (await btn.get_attribute("value") or "").strip().lower()
                            text = (await btn.inner_text() or "").strip().lower() or val_text
                            if any(phrase == text or phrase == aria_label for phrase in accept_phrases):
                                await btn.click(timeout=2000)
                                logger.info(f"ARIA consent click: '{text or aria_label}'")
                                clicked += 1
                        except Exception:
                            continue
                except Exception:
                    pass
        return clicked

    def _clamp_coords(self, x: int, y: int) -> tuple[int, int]:
        """Clamp viewport coordinates cleanly inside the active viewport bounds."""
        vp = getattr(self._page, "viewport_size", None) or {"width": 1920, "height": 1080}
        max_x = max(2, int(vp.get("width", 1920)) - 2)
        max_y = max(2, int(vp.get("height", 1080)) - 2)
        return max(1, min(int(x), max_x)), max(1, min(int(y), max_y))

    async def move_to_pixel(self, x: int, y: int, steps: int = 8) -> bool:
        """Move the mouse cursor smoothly to viewport coordinates like a human hand."""
        cx, cy = self._clamp_coords(x, y)
        try:
            await self._page.mouse.move(cx, cy, steps=steps)
            return True
        except Exception as e:
            logger.debug(f"move_to_pixel ({cx}, {cy}) failed: {e}")
            return False

    async def hover_at_pixel(self, x: int, y: int) -> bool:
        """Move the cursor over (x, y) and pause briefly to wake hover controls."""
        cx, cy = self._clamp_coords(x, y)
        if not await self.move_to_pixel(cx, cy, steps=8):
            return False
        await asyncio.sleep(0.15)
        logger.info(f"Hovered at ({cx}, {cy})")
        return True

    async def hover_by_selector(self, selector: str) -> bool:
        """Move the mouse cursor over an element's visual center across non-ad frames."""
        for target in self._non_ad_targets():
            try:
                el = await target.query_selector(selector)
                if not el or not await el.is_visible():
                    continue
                box = await el.bounding_box()
                if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                    cx = int(box["x"] + box["width"] / 2)
                    cy = int(box["y"] + box["height"] / 2)
                    return await self.hover_at_pixel(cx, cy)
                await el.hover(timeout=2000)
                logger.info(f"Hovered selector: {selector}")
                return True
            except Exception:
                continue
        return False

    async def click_at_pixel(self, x: int, y: int) -> bool:
        """
        Move the mouse cursor smoothly to (x, y) and click like a human.
        Triggers real hover + mousemove + pointer events and works inside
        cross-origin/sandboxed iframes or canvas players.
        """
        cx, cy = self._clamp_coords(x, y)
        try:
            await self._page.mouse.move(cx, cy, steps=8)
            await asyncio.sleep(0.06)
            await self._page.mouse.click(cx, cy, delay=40)
            logger.info(f"Hand click at ({cx}, {cy})")
            return True
        except Exception as e:
            logger.debug(f"click_at_pixel ({cx}, {cy}) failed: {e}")
            return False

    async def double_click_at_pixel(self, x: int, y: int) -> bool:
        """Move the mouse cursor smoothly to (x, y) and double-click."""
        cx, cy = self._clamp_coords(x, y)
        try:
            await self._page.mouse.move(cx, cy, steps=8)
            await asyncio.sleep(0.06)
            await self._page.mouse.dblclick(cx, cy, delay=40)
            logger.info(f"Hand double-click at ({cx}, {cy})")
            return True
        except Exception as e:
            logger.debug(f"double_click_at_pixel ({cx}, {cy}) failed: {e}")
            return False

    async def find_play_by_pixel(
        self,
        viewport_width: int = 1920,
        viewport_height: int = 1080,
    ) -> bool:
        """
        Click at the visual centre of the video player using pixel coordinates.

        Strategy (in order):
        1. Find the largest <video> element in the main frame and click at the
           centre of its bounding rect (getBoundingClientRect → viewport coords).
        2. Fall back to the largest visible <iframe> — the parent page can read
           its bounding rect even when the iframe body is cross-origin locked.
        3. Fall back to pre-defined heuristic positions in a 1920×1080 viewport
           (centre, slightly-above-centre, control-bar row, lower-third).
        """
        try:
            rect = await self._page.evaluate("""() => {
                // Largest visible on-screen video element in main frame
                const vw = window.innerWidth || 1920;
                const vh = window.innerHeight || 1080;
                const isOnScreen = (b) => (
                    b.width >= 120 && b.height >= 90 &&
                    b.left >= 0 && b.top >= 0 &&
                    b.right <= vw + 20 && b.bottom <= vh + 20
                );
                const videos = Array.from(document.querySelectorAll('video')).filter(v => {
                    if (v.muted && v.offsetWidth > 0 && (v.offsetWidth * v.offsetHeight) < 120000) return false;
                    return isOnScreen(v.getBoundingClientRect());
                });
                if (videos.length) {
                    const v = videos.reduce((best, cur) => {
                        return (cur.offsetWidth * cur.offsetHeight) > (best.offsetWidth * best.offsetHeight)
                            ? cur : best;
                    }, videos[0]);
                    const b = v.getBoundingClientRect();
                    return { x: b.left + b.width / 2, y: b.top + b.height / 2, src: 'video' };
                }
                // Largest visible iframe (proxy for embedded player)
                const iframes = Array.from(document.querySelectorAll('iframe'))
                    .filter(f => isOnScreen(f.getBoundingClientRect()));
                if (iframes.length) {
                    const f = iframes.reduce((best, cur) => {
                        const ba = best.getBoundingClientRect(), ca = cur.getBoundingClientRect();
                        return (ca.width * ca.height) > (ba.width * ba.height) ? cur : best;
                    }, iframes[0]);
                    const b = f.getBoundingClientRect();
                    return { x: b.left + b.width / 2, y: b.top + b.height / 2, src: 'iframe' };
                }
                return null;
            }""")
            if rect and rect.get("x") and rect.get("y"):
                cx, cy = int(rect["x"]), int(rect["y"])
                logger.info(f"Pixel play: found {rect.get('src', '?')} centre at ({cx}, {cy})")
                return await self.click_at_pixel(cx, cy)
        except Exception as e:
            logger.debug(f"find_play_by_pixel JS lookup failed: {e}")

        # Heuristic fallback for when no element bounding rect is available
        heuristic_positions = [
            (viewport_width // 2, viewport_height // 2),
            (viewport_width // 2, viewport_height // 2 - 60),
            (viewport_width // 2, int(viewport_height * 0.88)),
            (viewport_width // 2, int(viewport_height * 0.75)),
        ]
        for x, y in heuristic_positions:
            if await self.click_at_pixel(x, y):
                return True
        return False

    # ── Input operations ──────────────────────────────────────────────────────

    async def scroll(self, direction: str = "down", pixels: int = 300) -> None:
        """Scroll the page in the given direction by `pixels` pixels."""
        delta = pixels if direction == "down" else -pixels
        try:
            await self._page.evaluate(f"window.scrollBy(0, {delta})")
        except Exception as e:
            logger.debug(f"scroll failed: {e}")

    async def press_key(self, key: str) -> None:
        """Send a keyboard key press (e.g. 'Escape', 'Space', 'Tab', 'Enter')."""
        try:
            await self._page.keyboard.press(key)
        except Exception as e:
            logger.debug(f"key press '{key}' failed: {e}")

    async def go_back(self) -> bool:
        """Navigate back in browser history when a click redirected to an ad page."""
        try:
            await self._page.go_back(wait_until="domcontentloaded", timeout=10000)
            logger.info("Navigated browser Back.")
            return True
        except Exception as e:
            logger.debug(f"go_back failed: {e}")
            return False

    async def mouse_move(self, x: int, y: int) -> None:
        """Move the mouse cursor to the given page coordinates."""
        try:
            await self._page.mouse.move(x, y)
        except Exception as e:
            logger.debug(f"mouse_move ({x}, {y}) failed: {e}")
