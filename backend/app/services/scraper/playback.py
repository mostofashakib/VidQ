import asyncio
import base64
import logging
import random
from urllib.parse import urlparse

from app.config import get_settings
from app.services.prompts import Prompts
from app.services.scraper.html import _clean_for_interaction
from app.services.scraper.computer_use import ComputerUse
from app.services.scraper.candidates import VIDEO_ELEMENTS_JS, main_element, parse_video_elements
from app.services.scraper.media import _is_ad_video_url, is_ad_frame_url, is_ad_video_entry
from app.services.scraper.playback_graph import (
    PlaybackGraph,
    PlaybackState,
    poll_until_playing,
)

logger = logging.getLogger("VideoScraper")

_settings = get_settings()

HEADLESS_OPTIONS = [
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--window-size=1920,1080",
    "--disable-search-engine-choice-screen",
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-extensions",
    "--disable-background-networking",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-default-apps",
    "--disable-hang-monitor",
    "--disable-prompt-on-repost",
    "--ignore-certificate-errors",
]

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
]

# Stealth script injected before every page navigation.
# Patches the most common bot-detection fingerprints so the browser appears
# to be a real Chrome install rather than headless Playwright.
STEALTH_JS = r"""
(function() {
    // 1. navigator.webdriver → undefined (the most-checked bot signal)
    try {
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined, configurable: true});
    } catch(e) {}

    // 2. window.chrome — real Chrome exposes this object
    if (!window.chrome) {
        window.chrome = {
            app: {
                isInstalled: false,
                InstallState: {DISABLED:'disabled', INSTALLED:'installed', NOT_INSTALLED:'not_installed'},
                RunningState: {CANNOT_RUN:'cannot_run', READY_TO_RUN:'ready_to_run', RUNNING:'running'}
            },
            runtime: {
                OnInstalledReason: {INSTALL:'install', UPDATE:'update', CHROME_UPDATE:'chrome_update', SHARED_MODULE_UPDATE:'shared_module_update'},
                OnRestartRequiredReason: {APP_UPDATE:'app_update', OS_UPDATE:'os_update', PERIODIC:'periodic'},
                PlatformArch: {ARM:'arm', X86_32:'x86-32', X86_64:'x86-64'},
                PlatformOs: {ANDROID:'android', CROS:'cros', LINUX:'linux', MAC:'mac', WIN:'win'},
                RequestUpdateCheckStatus: {NO_UPDATE:'no_update', THROTTLED:'throttled', UPDATE_AVAILABLE:'update_available'}
            }
        };
    }

    // 3. navigator.permissions — headless breaks notification permission queries
    try {
        const origQuery = window.navigator.permissions.query.bind(navigator.permissions);
        window.navigator.permissions.query = (params) =>
            params.name === 'notifications'
                ? Promise.resolve({state: Notification.permission, onchange: null})
                : origQuery(params);
    } catch(e) {}

    // 4. navigator.plugins — empty in headless, non-empty in real Chrome
    try {
        const fakePdf = {
            name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer',
            description: 'Portable Document Format', length: 0,
        };
        const fakePdfV = {
            name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai',
            description: '', length: 0,
        };
        const fakeNacl = {
            name: 'Native Client', filename: 'internal-nacl-plugin',
            description: '', length: 0,
        };
        Object.defineProperty(navigator, 'plugins', {
            get: () => {
                const arr = [fakePdf, fakePdfV, fakeNacl];
                Object.setPrototypeOf(arr, PluginArray.prototype);
                return arr;
            }, configurable: true
        });
    } catch(e) {}

    // 5. navigator.languages
    try {
        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en'], configurable: true});
    } catch(e) {}

    // 6. navigator.hardwareConcurrency — headless typically returns 2; real machines return 4–16
    try {
        Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => 8, configurable: true});
    } catch(e) {}

    // 7. WebGL vendor / renderer — headless shows "Google SwiftShader" which is a bot signal
    try {
        const proto = WebGLRenderingContext.prototype;
        const origGet = proto.getParameter;
        proto.getParameter = function(p) {
            if (p === 37445) return 'Intel Inc.';      // UNMASKED_VENDOR_WEBGL
            if (p === 37446) return 'Intel Iris OpenGL Engine';  // UNMASKED_RENDERER_WEBGL
            return origGet.call(this, p);
        };
    } catch(e) {}

    // 8. Mime-type detection — bots often have no MIME types registered
    try {
        Object.defineProperty(navigator, 'mimeTypes', {
            get: () => {
                const arr = [
                    {type:'application/pdf', suffixes:'pdf', description:'Portable Document Format', enabledPlugin: null},
                ];
                Object.setPrototypeOf(arr, MimeTypeArray.prototype);
                return arr;
            }, configurable: true
        });
    } catch(e) {}
})();
"""


async def _inject_stealth(context) -> None:
    """
    Register STEALTH_JS as an init script on a Playwright browser context.
    It fires on every page/frame before any site JS runs, so fingerprint patches
    are in place before the site's bot-detection code can read them.
    """
    try:
        await context.add_init_script(STEALTH_JS)
    except Exception as e:
        logger.debug(f"Stealth script injection failed: {e}")


# ── Human behaviour helpers ───────────────────────────────────────────────────

async def _human_mouse_wander(page, n: int = 5) -> None:
    """Move the mouse to random positions to simulate natural human behaviour."""
    try:
        for _ in range(n):
            x = random.randint(160, 1760)
            y = random.randint(80, 920)
            await page.mouse.move(x, y)
            await asyncio.sleep(random.uniform(0.15, 0.55))
    except Exception:
        pass


async def _human_scroll(page, n: int = 2) -> None:
    """Scroll down briefly then return to top — mimics a human scanning the page."""
    try:
        for _ in range(n):
            await page.evaluate(f"window.scrollBy(0, {random.randint(150, 500)})")
            await asyncio.sleep(random.uniform(0.4, 1.0))
        await asyncio.sleep(random.uniform(0.2, 0.5))
        await page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass


# ── Cloudflare challenge detection + bypass ───────────────────────────────────

# Page title substrings that indicate a Cloudflare interstitial
_CF_TITLE_TRIGGERS = (
    "just a moment",
    "security check",
    "attention required",
    "performing security verification",
    "checking your browser",
    "verifying you are human",
    "one more step",
    "please wait",
    "access denied",
    "ddos-guard",
)

# DOM selectors that confirm a CF challenge is present
_CF_DOM_CHECK_JS = """() => {
    const sel = [
        '#challenge-running',
        '#challenge-form',
        '#cf-challenge-running',
        '.cf-turnstile',
        '[data-sitekey]',
        'iframe[src*="challenges.cloudflare.com"]',
        'iframe[src*="turnstile"]',
        'iframe[src*="recaptcha"]',
    ];
    for (const s of sel) {
        if (document.querySelector(s)) return true;
    }
    const bodyText = (document.body && document.body.innerText) || '';
    return (
        bodyText.includes('Performing security verification') ||
        bodyText.includes('Verifying you are human') ||
        bodyText.includes('Checking your browser') ||
        bodyText.includes('Please wait while we check')
    );
}"""


async def _is_cloudflare_challenge(page) -> bool:
    """Return True if the page is showing a Cloudflare / bot-verification challenge."""
    try:
        title = (await page.title()).lower()
        if any(t in title for t in _CF_TITLE_TRIGGERS):
            return True
        return bool(await page.evaluate(_CF_DOM_CHECK_JS))
    except Exception:
        return False


async def _bypass_cloudflare(page, llm_manager=None, max_wait: int = 30) -> bool:
    """
    Attempt to pass a Cloudflare Turnstile or interstitial challenge.

    Strategy (in order):
    1. Wait a few seconds — good fingerprint/cookies often auto-clear the challenge.
    2. Human mouse wander before interaction.
    3. DOM bounding-rect of the CF iframe → click at the checkbox position
       (Turnstile checkbox sits ~24 px from the left edge, vertically centred).
    4. LLM screenshot → pixel coordinates (when llm_manager is available).
    5. Heuristic fallback clicks at common Turnstile positions.
    6. Poll for up to `max_wait` seconds for the challenge to clear.

    Returns True when the challenge page is no longer detected.
    """
    logger.info("Cloudflare challenge detected — attempting bypass…")
    cu = ComputerUse(page)

    # Step 1 — wait and see if real-Chrome fingerprint auto-clears it
    await asyncio.sleep(random.uniform(2.5, 4.5))
    if not await _is_cloudflare_challenge(page):
        logger.info("CF bypass: auto-cleared (fingerprint / cached cookies).")
        return True

    # Step 2 — natural mouse wander before touching anything
    await _human_mouse_wander(page, n=4)
    await asyncio.sleep(random.uniform(0.5, 1.2))

    clicked = False

    # Step 3 — DOM bounding rect: find the CF iframe and click at its checkbox
    try:
        rect = await page.evaluate("""() => {
            const candidates = [
                'iframe[src*="challenges.cloudflare.com"]',
                'iframe[src*="turnstile"]',
                '.cf-turnstile iframe',
                '#challenge-form iframe',
                '#cf-challenge-running iframe',
            ];
            for (const s of candidates) {
                const el = document.querySelector(s);
                if (el) {
                    const b = el.getBoundingClientRect();
                    if (b.width > 0 && b.height > 0)
                        return { x: b.left, y: b.top, w: b.width, h: b.height };
                }
            }
            // Fallback to container when iframe isn't directly accessible
            const container = document.querySelector('.cf-turnstile')
                || document.querySelector('#challenge-form')
                || document.querySelector('.challenge-container');
            if (container) {
                const b = container.getBoundingClientRect();
                if (b.width > 0 && b.height > 0)
                    return { x: b.left, y: b.top, w: b.width, h: b.height };
            }
            return null;
        }""")
        if rect:
            # Turnstile checkbox is ~24 px from the left edge, vertically centred
            cx = int(rect["x"]) + 24 + random.randint(-4, 4)
            cy = int(rect["y"]) + int(rect["h"] / 2) + random.randint(-3, 3)
            await asyncio.sleep(random.uniform(0.6, 1.4))
            await cu.click_at_pixel(cx, cy)
            clicked = True
            logger.info(f"CF bypass: Turnstile checkbox click at ({cx}, {cy})")
    except Exception as e:
        logger.debug(f"CF bypass DOM strategy failed: {e}")

    # Step 4 — LLM vision: take screenshot and ask LLM where to click
    if not clicked and llm_manager:
        try:
            shot_bytes = await cu.screenshot(quality=85)
            shot_b64 = base64.b64encode(shot_bytes).decode()
            result = await llm_manager.execute(Prompts.cloudflare_bypass(), shot_b64)
            px, py = result.get("pixel_x"), result.get("pixel_y")
            if px and py:
                await asyncio.sleep(random.uniform(0.6, 1.4))
                await cu.click_at_pixel(int(px), int(py))
                clicked = True
                logger.info(f"CF bypass: LLM-directed click at ({px}, {py})")
        except Exception as e:
            logger.debug(f"CF bypass LLM strategy failed: {e}")

    # Step 5 — heuristic positions (1920×1080 viewport)
    if not clicked:
        logger.debug("CF bypass: falling back to heuristic pixel positions.")
        heuristic = [
            (960, 540),   # page centre (compact centred widget)
            (960, 480),   # slightly above centre
            (747, 540),   # left-third (widget often left-aligned on wider pages)
            (80, 540),    # far-left (fully left-aligned compact widget)
        ]
        for hx, hy in heuristic:
            await asyncio.sleep(random.uniform(0.4, 0.9))
            await cu.click_at_pixel(
                hx + random.randint(-5, 5),
                hy + random.randint(-5, 5),
            )

    # Step 6 — poll for the challenge to clear
    logger.info("CF bypass: waiting for challenge page to clear…")
    for _ in range(max_wait // 2):
        await asyncio.sleep(2)
        if not await _is_cloudflare_challenge(page):
            logger.info("CF bypass: challenge cleared!")
            await asyncio.sleep(random.uniform(1.0, 2.0))  # let the real page settle
            return True

    logger.warning(f"CF bypass: challenge did not clear within {max_wait}s.")
    return False


_PLAYING_JS = '''() => Array.from(document.querySelectorAll('video')).map(v => {
    const names = [];
    for (let n = v; n && names.length < 10; n = n.parentElement) {
        names.push(typeof n.className === 'string' ? n.className : '', n.id || '');
    }
    return {
        src: v.currentSrc || v.getAttribute('src') || '',
        playing: !!(v.currentSrc || v.src) && v.readyState >= 2 && (!v.paused || v.currentTime > 0.5) && !v.ended,
        muted: !!v.muted,
        w: v.offsetWidth || 0,
        h: v.offsetHeight || 0,
        area: Math.round((v.offsetWidth || 0) * (v.offsetHeight || 0)),
        container: names.join(' '),
    };
})'''

_IS_MEDIA_READY_JS = '''() => {
    function isLikelyMediaReady(container) {
        const video = container.querySelector("video");
        const playButton = container.querySelector(
            'button[aria-label*="Play"], button[title*="Play"], [role="button"][aria-label*="Play"]'
        );
        const loader = container.querySelector(
            '[class*="loading"], [class*="spinner"], [aria-busy="true"]'
        );
        const visiblePlay =
            playButton &&
            playButton.offsetParent !== null &&
            !playButton.disabled;
        const videoReady =
            video &&
            video.readyState >= 2 &&
            video.videoWidth > 0 &&
            video.videoHeight > 0;
        const noLoader = !loader || loader.offsetParent === null;
        return noLoader && (visiblePlay || videoReady);
    }
    return isLikelyMediaReady(document.body);
}'''


async def _frame_is_playing(target) -> bool:
    """True when `target` holds a non-ad <video> actively playing (not ended)."""
    frame_url = getattr(target, "url", "") or ""
    if is_ad_frame_url(frame_url):
        return False
    try:
        res = await target.evaluate(_PLAYING_JS)
    except Exception:
        return False
    if isinstance(res, bool):
        return res
    for item in res or ():
        if not isinstance(item, dict) or not item.get("playing"):
            continue
        if is_ad_video_entry(
            frame_url,
            item.get("src") or "",
            muted=bool(item.get("muted", False)),
            area=int(item.get("area") or 0),
            width=int(item.get("w") or 0),
            height=int(item.get("h") or 0),
            container=str(item.get("container") or ""),
        ):
            continue
        return True
    return False


async def _wait_for_media_ready(page, timeout_s: int = 15) -> bool:
    """
    Poll the page AND all child frames up to `timeout_s` seconds.
    Returns True as soon as a real video is playing or its player UI is ready.
    """
    for _ in range(timeout_s):
        try:
            if await _frame_is_playing(page):
                logger.info("Media already playing (autoplay detected).")
                return True
            if await page.evaluate(_IS_MEDIA_READY_JS):
                return True
            for frame in page.frames[1:]:
                if is_ad_frame_url(getattr(frame, "url", "") or ""):
                    continue
                try:
                    if await _frame_is_playing(frame):
                        logger.info("Media playing in iframe (autoplay detected).")
                        return True
                    if await frame.evaluate(_IS_MEDIA_READY_JS):
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(1)
    return False


async def _safe_goto(page, target_url: str, timeout: int = 30000) -> None:
    """Navigate with one retry on ERR_SOCKET connection errors."""
    for attempt in range(2):
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout)
            return
        except Exception as e:
            if attempt == 0 and "ERR_SOCKET" in str(e):
                logger.warning(f"Navigation socket error, retrying in 2s… ({e})")
                await asyncio.sleep(2)
            else:
                raise


async def _interruptible_sleep(seconds: float, cancel_event=None) -> bool:
    """
    Sleep for `seconds`. Returns True if a cancel_event was set before completion.
    Supports threading.Event and asyncio.Event.
    """
    end = asyncio.get_event_loop().time() + seconds
    while True:
        remaining = end - asyncio.get_event_loop().time()
        if remaining <= 0:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return True
        await asyncio.sleep(min(1.0, remaining))


async def _get_main_video_selector(page, llm_selector: str | None = None) -> str:
    """Return a CSS selector for the largest real (non-ad) video element."""
    page_url = getattr(page, "url", "") or ""
    if llm_selector:
        try:
            info = await page.evaluate(f'''() => {{
                const v = document.querySelector({repr(llm_selector)});
                if (!v || v.tagName !== 'VIDEO') return null;
                let cls = '';
                for (let n = v, d = 0; n && d < 6; n = n.parentElement, d++) {{
                    cls += ' ' + (typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || '');
                }}
                return {{
                    src: v.currentSrc || v.src || '',
                    readyState: v.readyState || 0,
                    muted: !!v.muted,
                    w: v.offsetWidth || 0,
                    h: v.offsetHeight || 0,
                    area: Math.round((v.offsetWidth || 0) * (v.offsetHeight || 0)),
                    container: cls.trim(),
                }};
            }}''')
            if (
                isinstance(info, dict)
                and (info.get("src") or info.get("readyState", 0) >= 1)
                and not is_ad_video_entry(
                    page_url,
                    info.get("src") or "",
                    muted=bool(info.get("muted", False)),
                    area=int(info.get("area") or 0),
                    width=int(info.get("w") or 0),
                    height=int(info.get("h") or 0),
                    container=str(info.get("container") or ""),
                )
            ):
                logger.debug(f"Using LLM-provided main video selector: {llm_selector}")
                return llm_selector
        except Exception:
            pass

    elements = parse_video_elements(await page.evaluate(VIDEO_ELEMENTS_JS), page_url)
    main = main_element(elements)
    if len(elements) <= 1 or not main:
        return 'video'
    return f'video[data-vidq-index="{main.index}"]'


async def _pre_pass_unblock(page) -> int:
    """
    Heuristic pre-pass: press Escape, then use the DOM accessibility tree to
    dismiss consent banners / age-gates, then fall back to pure JS for anything
    the ARIA pass missed (ad overlays, custom close buttons, countdown timers).

    Returns the number of elements successfully clicked.
    Runs at the start of every _agentic_interact attempt so the LLM always
    sees a cleaner page state.
    """
    cu = ComputerUse(page)
    await cu.press_key("Escape")
    await asyncio.sleep(0.1)

    # ARIA-first: catch consent buttons exposed via accessible names
    aria_clicked = await cu.find_and_click_consent()
    if aria_clicked:
        logger.info(f"Pre-pass ARIA: dismissed {aria_clicked} consent element(s).")
        await asyncio.sleep(0.3)

    clicked = await page.evaluate(r"""() => {
        let count = 0;

        // ── 1. Cookie / consent / age-confirmation banners ────────────────
        const consentPhrases = [
            'accept all', 'accept cookies', 'i accept', 'accept', 'agree to all',
            'agree', 'got it', 'ok', 'allow all', 'allow cookies',
            'consent', 'i understand', 'understood',
            'continue', 'enter', 'enter site', 'i am 18', 'yes, i am 18', '18+',
        ];
        const consentContainerRe = /cookie|consent|gdpr|privacy|notice|banner|popup|modal|overlay|age|confirm|verify/i;

        const allClickable = Array.from(document.querySelectorAll(
            'button, [role="button"], a, input[type="submit"], input[type="button"]'
        ));

        for (const el of allClickable) {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;

            const text = (
                el.textContent || el.value || el.getAttribute('aria-label') || ''
            ).trim().toLowerCase();

            let ctxNames = (el.id || '') + ' ' + ((el.className || '').toString());
            for (let p = el.parentElement, d = 0; p && d < 6; p = p.parentElement, d++) {
                ctxNames += ' ' + (p.id || '') + ' ' + ((typeof p.className === 'string' ? p.className : '') || '');
            }
            const isInsideConsent = consentContainerRe.test(ctxNames);

            if (isInsideConsent && consentPhrases.some(p => text === p || text.startsWith(p))) {
                el.click();
                count++;
            }
        }

        // ── 2. Ad overlay close / dismiss buttons ────────────────────────
        const adContainerRe = /\bad\b|advert|sponsor|promo|overlay|popup/i;

        const closeEls = Array.from(document.querySelectorAll(
            '[class*="close"], [class*="dismiss"], [class*="skip"],'
            + '[aria-label*="close" i], [aria-label*="dismiss" i], [aria-label*="skip" i]'
        ));

        for (const el of closeEls) {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;
            const parent = el.closest('[class]');
            if (parent && adContainerRe.test(parent.className)) {
                el.click();
                count++;
            }
        }

        // ── 3. Visible skip-ad / countdown skip buttons ──────────────────
        const skipEls = Array.from(document.querySelectorAll(
            '[class*="skip-ad"], [class*="skipAd"], [class*="skip_ad"],'
            + '[id*="skip-ad"], [id*="skipAd"]'
        ));
        for (const el of skipEls) {
            const rect = el.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) {
                el.click();
                count++;
            }
        }

        // ── 4. Age-gate / "Close & Play" player overlay buttons ─────────
        const adPlayPhraseRe = /^(?:close\s*(?:&|and)\s*play|close\s*ad(?:\s*(?:&|and)\s*play)?|skip\s*ad)$/i;
        const agePhrases = ['i am 18', '18+', 'enter site', 'continue', 'i confirm'];
        const ageContainerRe = /age.?gate|age.?verif|adult|18|mature/i;
        for (const el of allClickable) {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) continue;
            const text = (el.textContent || el.value || '').trim().toLowerCase();
            if (adPlayPhraseRe.test(text)) {
                el.click();
                count++;
                continue;
            }
            const ownClass = (el.className || '').toString();
            const parentClass = (el.closest('[class]') && el.closest('[class]').className) || '';
            if (ageContainerRe.test(ownClass + ' ' + parentClass)
                && agePhrases.some(p => text.includes(p))) {
                el.click();
                count++;
            }
        }

        return count;
    }""")

    total = aria_clicked + clicked
    if clicked:
        logger.info(f"Pre-pass JS: dismissed {clicked} overlay/banner element(s).")
        await asyncio.sleep(0.5)
    return total


async def _try_click(page, selector: str) -> bool:
    """
    Click `selector` via ComputerUse (native → JS → per-frame).
    Covers iframe-embedded players without the caller needing to know
    which frame holds the element.
    """
    return await ComputerUse(page).click_by_selector(selector)


async def _try_direct_play(
    page,
    max_click_retries: int = 3,
    allow_pixel_fallback: bool = True,
) -> bool:
    """
    Heuristic play-button trigger — no LLM.
    1. Accessibility tree: find_and_click_play() via ARIA roles (most reliable).
    2. CSS heuristics: common video-player selectors, main + child frames.
    3. <video> element direct click (last resort).
    """
    cu = ComputerUse(page)

    async def _check_after_click(label: str, retry_index: int) -> bool:
        if await poll_until_playing(page, _is_playing, timeout_s=1.2, interval_s=0.15):
            logger.info(
                f"[Agent] Playback confirmed after {label} click "
                f"(try {retry_index}/{max_click_retries})."
            )
            return True
        dismissed = await _pre_pass_unblock(page)
        if dismissed:
            logger.info(
                f"[Agent] Popup/overlay handled after {label} click "
                f"(try {retry_index}/{max_click_retries})."
            )
        else:
            logger.info(
                f"[Agent] {label} click did not start playback "
                f"(try {retry_index}/{max_click_retries})."
            )
        return False

    # ARIA-first: use the accessibility tree to locate the play button
    for retry_index in range(1, max_click_retries + 1):
        logger.info(f"[Agent] Trying accessibility play button click ({retry_index}/{max_click_retries}).")
        if await cu.find_and_click_play(allow_pixel_fallback=allow_pixel_fallback):
            if await _check_after_click("accessibility play", retry_index):
                return True
        else:
            logger.info("[Agent] Accessibility play button not found.")
            break

    # CSS heuristics fallback (covers players with missing ARIA labels)
    selectors = [
        '.vjs-big-play-button',
        '.jw-display-icon-container',
        '[data-plyr="play"]',
        '[aria-label*="Play" i]',
        '[title*="Play" i]',
        '[class*="big-play"]',
        '[class*="bigPlay"]',
        '[class*="play-btn"]',
        '[class*="PlayButton"]',
        '.player-play-btn',
        '#play-btn',
        '.fp-play',
        '.fp-ui',
        '[class*="close-and-play"]',
        'text=Close & Play',
        '.mejs__play',
        '.video-js .vjs-play-control',
    ]
    for target in [page, *page.frames[1:]]:
        t_url = getattr(target, "url", "") or ""
        if target is not page and (t_url.startswith("about:") or is_ad_frame_url(t_url)):
            continue
        for sel in selectors:
            try:
                el = await target.query_selector(sel)
                if el and await el.is_visible():
                    for retry_index in range(1, max_click_retries + 1):
                        logger.info(f"[Agent] Clicking heuristic play selector {sel!r} ({retry_index}/{max_click_retries}).")
                        await el.click(timeout=3000)
                        if await _check_after_click(f"selector {sel!r}", retry_index):
                            return True
                        el = await target.query_selector(sel)
                        if not el or not await el.is_visible():
                            logger.info(f"[Agent] Selector {sel!r} no longer visible after retry.")
                            break
            except Exception:
                pass
        try:
            main_sel = await _get_main_video_selector(target)
            el = await target.query_selector(main_sel)
            box = await el.bounding_box() if el else None
            if el and box and box.get("width", 0) >= 320 and box.get("height", 0) >= 180:
                for retry_index in range(1, max_click_retries + 1):
                    logger.info(f"[Agent] Clicking main <video> ({main_sel}) ({retry_index}/{max_click_retries}).")
                    await el.click(timeout=3000)
                    if await _check_after_click("<video>", retry_index):
                        return True
                    el = await target.query_selector(main_sel)
                    if not el:
                        logger.info("[Agent] <video> element disappeared after retry.")
                        break
        except Exception:
            pass
    return False


async def _is_playing(page) -> bool:
    """Check main frame AND all non-ad child frames for an active non-ad video."""
    if await _frame_is_playing(page):
        return True
    for frame in page.frames[1:]:
        if await _frame_is_playing(frame):
            return True
    return False


async def _wait_for_playback_started(page, timeout_s: float = 5.0, interval_s: float = 0.5) -> bool:
    """Poll playback state before recorder injection."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if await _is_playing(page):
            logger.info("[Event] Playback-start detector: video is playing.")
            return True
        await asyncio.sleep(interval_s)
    logger.warning(f"[Event] Playback-start detector: no playback after {timeout_s:.1f}s.")
    return False


async def _force_play_js(page) -> bool:
    """
    Start playback via JS on non-ad frames (ignoring tiny muted ad widgets).
    Tries native `video.play()`, muted `video.play()`, and JWPlayer API hooks.
    """
    _play_js = '''async () => {
        if (typeof window.jwplayer === 'function') {
            try { window.jwplayer().play(true); } catch (_) {}
        }
        if (window.player_obj && typeof window.player_obj.play === 'function') {
            try { window.player_obj.play(); } catch (_) {}
        }
        const vs = Array.from(document.querySelectorAll('video'))
            .filter(v => !(v.muted && v.offsetWidth > 0 && (v.offsetWidth * v.offsetHeight) < 120000));
        if (!vs.length) return false;
        let ok = false;
        for (const v of vs) {
            if (v.readyState < 1) continue;
            try { await v.play(); ok = true; continue; } catch (_) {}
            try { v.muted = true; await v.play(); ok = true; } catch (_) {}
        }
        return ok;
    }'''
    for target in [page, *page.frames[1:]]:
        if is_ad_frame_url(getattr(target, "url", "") or ""):
            continue
        try:
            started = await target.evaluate(_play_js)
            if started:
                await asyncio.sleep(1.5)
                if await _frame_is_playing(target):
                    logger.info("Force JS video.play() succeeded.")
                    return True
        except Exception:
            pass
    return False


async def _media_session_play_and_fullscreen(page) -> bool:
    """Try Media Session API + fullscreen on the main non-preview video element."""
    try:
        success = await page.evaluate('''async () => {
            const isIgnored = v => {
                const s = (v.currentSrc || v.getAttribute('src') || '').toLowerCase();
                if (s.includes('preview') || /\\.(?:png|jpe?g|webp|gif|svg)(?:$|[?#])/.test(s)) return true;
                const w = v.offsetWidth || 0;
                const h = v.offsetHeight || 0;
                if (v.muted && w > 0 && h > 0 && (w * h) < 120000 && (w <= 360 || h <= 280)) return true;
                for (let n = v, depth = 0; n && depth < 8; n = n.parentElement, depth++) {
                    const cls = ((typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || '')).toLowerCase();
                    if (/\\b(?:thumb|related|preview|teaser|promo|banner|ad|exo)\\b|root--/.test(cls)) return true;
                }
                return false;
            };
            const vids = Array.from(document.querySelectorAll('video')).filter(v => v.readyState >= 1 && !isIgnored(v));
            if (!vids.length) return false;
            const main = vids.sort((a, b) => (b.offsetWidth * b.offsetHeight) - (a.offsetWidth * a.offsetHeight))[0];
            try { await main.play(); } catch (e) {}
            let played = false;
            try { played = !main.paused; } catch (e) {}
            try {
                if (!document.fullscreenElement && (main.requestFullscreen || main.webkitRequestFullscreen)) {
                    (main.requestFullscreen || main.webkitRequestFullscreen).call(main);
                }
            } catch (e) {}
            if (navigator.mediaSession) {
                try { navigator.mediaSession.playbackState = 'playing'; } catch (_) {}
            }
            return played;
        }''')
        if success:
            logger.info("MediaSession/Fullscreen kick succeeded.")
            await asyncio.sleep(1.0)
        return bool(success)
    except Exception as e:
        logger.debug(f"MediaSession fullscreen attempt failed: {e}")
        return False


async def _request_fullscreen_main_video(page) -> None:
    logger.info("[Agent] Requesting fullscreen for main video element.")
    for frame in [page, *getattr(page, "frames", [])[1:]]:
        frame_url = getattr(frame, "url", "") or ""
        if frame is not page and (frame_url.startswith("about:") or is_ad_frame_url(frame_url)):
            continue
        try:
            result = await frame.evaluate('''() => {
                const vids = Array.from(document.querySelectorAll('video')).filter(v => v.readyState >= 1);
                if (!vids.length) return { ok: false, reason: 'no-video' };
                const main = vids.sort((a, b) => (b.offsetWidth * b.offsetHeight) - (a.offsetWidth * a.offsetHeight))[0];
                if (typeof window.jwplayer === 'function') {
                    try { window.jwplayer().setFullscreen(true); } catch (_) {}
                }
                const target = main.closest('.jwplayer, .video-js, .plyr, [class*="player"]') || main;
                if (!document.fullscreenElement && (target.requestFullscreen || target.webkitRequestFullscreen)) {
                    (target.requestFullscreen || target.webkitRequestFullscreen).call(target);
                    return { ok: true, reason: 'requested' };
                }
                return { ok: true, reason: document.fullscreenElement ? 'already-fullscreen' : 'unsupported' };
            }''')
            if result and result.get("ok"):
                logger.info(f"[Agent] Fullscreen request result: {result}")
                return
        except Exception:
            continue
    logger.info("[Agent] Fullscreen request result: {'ok': False, 'reason': 'no-video'}")


async def _agentic_interact(
    page,
    llm_manager,
    max_attempts: int = 7,
    extract_only: bool = False,
    initial_history: list[str] | None = None,
) -> bool:
    """
    Eyes-and-Hands playback loop backed by PlaybackGraph (FSM).
    Uses Vision LLM (`llm_manager`) to inspect the current browser screenshot and
    live DOM/frame state on every step and dispatches physical pointer/keyboard/
    scroll/back tools (`ComputerUse`) whenever any obstacle (age gate, popup,
    ad overlay, lazy facade, hidden hover bar, or paused player) appears.

    When `extract_only=True` (Fast Pass), mounting a non-ad <video src="http...">
    counts as success without forcing fullscreen playback.
    """
    if not llm_manager:
        return False

    async def _fast_pass_ready(target_page) -> bool:
        return await _is_playing(target_page) or await _has_non_ad_video(target_page)

    graph = PlaybackGraph(
        is_playing_fn=_is_playing,
        pre_pass_fn=None,
        force_play_js_fn=_force_play_js,
        try_direct_play_fn=None,
        media_session_fn=_media_session_play_and_fullscreen,
        request_fullscreen_fn=_request_fullscreen_main_video,
        goal_reached_fn=_fast_pass_ready if extract_only else None,
        skip_fullscreen=extract_only,
    )
    state = PlaybackState(
        page=page,
        llm_manager=llm_manager,
        max_attempts=max_attempts,
        attempt_history=list(initial_history or ()),
    )
    return await graph.run(state)


async def _set_quality(page, settings_selector: str | None, quality_selector: str | None) -> None:
    """Optional: attempt to set video quality via settings menu."""
    try:
        cog = settings_selector or '.ytp-settings-button'
        found_cog = await page.evaluate(f'''() => {{
            let el = document.querySelector({repr(cog)});
            if (!el) {{
                const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
                el = btns.find(b => {{
                    const txt = (b.ariaLabel || b.title || b.textContent || "").toLowerCase();
                    return txt.includes('settings') || txt.includes('gear') || txt.includes('options');
                }});
            }}
            if (el) {{ el.click(); return true; }}
            return false;
        }}''')
        if not found_cog:
            return
        await asyncio.sleep(0.8)

        await page.evaluate('''() => {
            const items = Array.from(document.querySelectorAll('.ytp-menuitem, [role="menuitem"]'));
            const qItem = items.find(i => {
                const txt = i.textContent.toLowerCase();
                return txt.includes('quality') || txt.includes('resolution') || txt.includes('1080p') || txt.includes('720p');
            });
            if (qItem) qItem.click();
        }''')
        await asyncio.sleep(0.6)

        await page.evaluate('''() => {
            const options = Array.from(document.querySelectorAll('.ytp-menuitem span, .vjs-menu-item, [role="menuitemradio"]'));
            const targets = ['720p', '1080p', '1440p', 'High'];
            for (const t of targets) {
                const found = options.find(o => o.textContent.includes(t));
                if (found) { found.click(); return true; }
            }
            if (options.length > 0) options[0].click();
        }''')
        logger.debug("Quality adjustment finished.")
    except Exception as e:
        logger.debug(f"Quality adjustment (optional) failed: {e}")


_FACADE_TRIGGER_SELECTORS = (
    "#player-wrapper .play-button",
    "#player-wrapper [class*='play-btn']",
    ".wp-btn-iframe__shortcode",
    "#overlay_layer",
    ".playbutton",
    ".play-button",
    ".box-server .srv[data-link]",
)

_VIDEO_SRCS_JS = """() => Array.from(document.querySelectorAll('video'))
    .filter(v => !!(v.currentSrc || v.src))
    .map(v => {
        let cls = '';
        for (let n = v, d = 0; n && d < 6; n = n.parentElement, d++) {
            cls += ' ' + (typeof n.className === 'string' ? n.className : '') + ' ' + (n.id || '');
        }
        const w = v.offsetWidth || 0;
        const h = v.offsetHeight || 0;
        return {
            src: v.currentSrc || v.src || '',
            muted: !!v.muted,
            w,
            h,
            area: Math.round(w * h),
            container: cls.trim(),
        };
    })"""

_DOM_CLICK_FACADE_JS = """({ selectors, skip }) => {
    const skipped = new Set(skip || []);
    for (const sel of selectors) {
        if (skipped.has(sel)) continue;
        const el = document.querySelector(sel);
        if (!el) continue;
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { width: 0, height: 0 };
        if (el.offsetParent === null && rect.width <= 0 && rect.height <= 0) continue;
        el.click();
        return sel;
    }
    return null;
}"""


def _iter_frames(page) -> list:
    """Newest child frames first, followed by the top-level page."""
    frames = list(getattr(page, "frames", []) or [])
    children = [f for f in frames if f is not page]
    return [*reversed(children), page]


async def _has_non_ad_video(page) -> bool:
    """True when any non-ad frame holds a real <video> with an active media source."""
    for target in _iter_frames(page):
        frame_url = getattr(target, "url", "") or ""
        if is_ad_frame_url(frame_url):
            continue
        try:
            srcs = await target.evaluate(_VIDEO_SRCS_JS)
        except Exception:
            continue
        for item in srcs or ():
            if isinstance(item, str):
                if not is_ad_video_entry(frame_url, item):
                    return True
            elif isinstance(item, dict):
                src = item.get("src") or ""
                if src and not is_ad_video_entry(
                    frame_url,
                    src,
                    muted=bool(item.get("muted", False)),
                    area=int(item.get("area") or 0),
                    width=int(item.get("w") or 0),
                    height=int(item.get("h") or 0),
                    container=str(item.get("container") or ""),
                ):
                    return True
    return False


async def _wait_for_frame_or_video(page, prev_frame_count: int, timeout_s: float) -> bool:
    """Poll until a DOM click spawns a child frame or activates a non-ad <video>."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if len(getattr(page, "frames", []) or []) > prev_frame_count or await _has_non_ad_video(page):
            return True
        await asyncio.sleep(0.25)
    return False


async def activate_player_facades(page, wait_timeout_s: float = 5.0, max_hops: int = 2) -> int:
    """
    Mount lazy JS click-facade players via direct DOM `.click()`.

    Sites such as WordPress tube themes and two-stage click gateways wrap overlays
    in pointer-level ad hijacks that navigate away on coordinate clicks. Direct DOM
    `.click()` runs the player mount callback cleanly without tripping hit-test ads,
    then waits for the newly injected iframe or nested frame's <video> to populate.
    """
    clicks = 0
    clicked_per_frame: dict[int, set[str]] = {}
    for _ in range(max_hops):
        if await _has_non_ad_video(page):
            break
        prev_frames = len(getattr(page, "frames", []) or [])
        matched_sel = None
        for target in _iter_frames(page):
            frame_key = id(target)
            skip = clicked_per_frame.setdefault(frame_key, set())
            try:
                matched_sel = await target.evaluate(
                    _DOM_CLICK_FACADE_JS,
                    {"selectors": list(_FACADE_TRIGGER_SELECTORS), "skip": sorted(skip)},
                )
            except Exception:
                matched_sel = None
            if matched_sel:
                skip.add(matched_sel)
                clicks += 1
                logger.info(f"Facade click triggered via DOM click: {matched_sel}")
                break
        if not matched_sel:
            break
        await _wait_for_frame_or_video(page, prev_frames, wait_timeout_s)
        await asyncio.sleep(1.0)
    return clicks
