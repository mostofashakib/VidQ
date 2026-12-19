import asyncio
import base64
import logging
import math
import os
import random
import re
import threading
import uuid
from collections.abc import Callable
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from app.config import get_settings
from app.services.checkpoint_store import (
    remove_checkpoint,
    update_checkpoint_manifest,
    valid_recording_segments,
)
from app.services.scraper.html import player_html
from app.services.scraper.media import (
    _is_ad_video_url,
    is_ad_frame_url,
    _is_forbidden,
    _get_main_playing_video_url,
    _detect_direct_video_embed,
    _try_ytdlp_on_page,
    _download_embed_video,
    _download_video_direct,
    _ffmpeg_cookies,
    probe_remote_duration,
    browser_referer,
    _probe_file_duration,
)
from app.services.scraper.playback import (
    HEADLESS_OPTIONS,
    activate_player_facades,
    _has_non_ad_video,
    _safe_goto,
    _interruptible_sleep,
    _get_main_video_selector,
    _agentic_interact,
    _is_playing,
    _wait_for_playback_started,
    _set_quality,
    _force_play_js,
    _try_click,
    _wait_for_media_ready,
    _inject_stealth,
    _is_cloudflare_challenge,
    _bypass_cloudflare,
    _human_mouse_wander,
    _human_scroll,
)
from app.services.scraper.computer_use import ComputerUse
from app.services.scraper.candidates import (
    MIN_FULL_VIDEO_SECONDS,
    VIDEO_ELEMENTS_JS,
    Candidate,
    PageVideoFacts,
    VideoElement,
    Vetting,
    _parse_duration_seconds,
    choose_candidates,
    extract_page_facts,
    is_acceptable_download,
    main_element,
    parse_video_elements,
    rank_candidates,
    vet_candidates,
)
from app.services.scraper.browser_adapter import launch_browser
from app.services.scraper.player_config import api_media_urls, find_player_streams, is_api_answer
from app.services.scraper.media_sources import MediaSources
from app.services.scraper.cdp_recorder import record_with_cdp_screencast
from app.services.scraper.recorder_watch import (
    download_mediarecorder_to_mp4,
    pick_recording_target_frame,
    wait_through_preroll_ad,
    watch_mediarecorder,
)
from app.services.scraper.recording_checkpoint import (
    DEFAULT_RECORD_SEGMENT_SECONDS,
    compute_recording_checkpoint_key,
    finalize_recording_segments,
    prepare_recording_checkpoint,
    resolve_recording_cap,
    seek_video_to_checkpoint,
    should_enable_recording_checkpoint,
)
from app.services.checkpoint_store import checkpoint_dir_for
from app.services.prompts import Prompts

logger = logging.getLogger("VideoScraper")

_settings = get_settings()

_RECORD_DURATION_PAD_SECONDS = 2
_MAX_PLAYER_STREAMS = 12  # player-config streams tried before the browser
_MAX_CANDIDATES = 8  # media URLs probed per page
_MAX_API_BODY_BYTES = 1_000_000  # player API answers are small; skip anything larger


def _document_url(request) -> str | None:
    """URL of the frame that made a request; None for requests without one (service workers)."""
    try:
        return request.frame.url
    except Exception:
        return None


async def _vet_media_urls(
    urls: list[str],
    elements: list[VideoElement],
    facts: PageVideoFacts,
    declared_s: float | None,
    probe: Callable[[str], float | None],
) -> tuple[list[tuple[str, str]], list[Candidate], Vetting]:
    """
    The ad, preview and trailer checks every stage applies to the media URLs
    it finds: rank them by page evidence (rejecting ads), probe their lengths
    with `probe`, let a length matching the page confirm trust, then vet.
    Returns (rejected ads, candidates considered, vetting).
    """
    ranked, rejected = rank_candidates(urls, elements, facts)
    for rejected_url, reason in rejected:
        logger.info(f"Skipping ad ({reason}): {rejected_url[:80]}")
    pool = ranked[:_MAX_CANDIDATES]
    # Lengths are probed whenever there is something to compare: a declared
    # length (which also confirms the real file) or rival files.
    probed: dict[str, float | None] = {}
    if declared_s or len(pool) > 1:
        lengths = await asyncio.gather(*(asyncio.to_thread(probe, c.url) for c in pool))
        probed = dict(zip((c.url for c in pool), lengths))
    # Once the page identifies its video, unrelated URLs are never a substitute.
    to_try = choose_candidates(pool, probed, declared_s)
    vetting = vet_candidates(to_try, probed, declared_s)
    for skipped_url, reason in vetting.skipped:
        logger.info(f"Skipping trailer or preview ({reason}): {skipped_url[:80]}")
    return rejected, to_try, vetting


def _guard_page_downloads(page) -> None:
    """Cancel and delete any drive-by download triggered automatically by a page or ad script."""
    async def _cancel_download(download) -> None:
        suggested = getattr(download, "suggested_filename", "unknown")
        dl_url = getattr(download, "url", "")
        logger.warning(f"[Security] Blocked unsolicited browser download: {suggested!r} ({str(dl_url)[:100]})")
        try:
            await download.cancel()
        except Exception:
            pass
        try:
            await download.delete()
        except Exception:
            pass

    if hasattr(page, "on"):
        page.on("download", lambda d: asyncio.ensure_future(_cancel_download(d)))


async def _open_context(browser, **kwargs):
    """
    Open a browser context dressed for the active provider. Spoofing providers
    get a fixed locale and the stealth patches; native-fingerprint providers
    pass through untouched, because both changes make Cloudflare reject them.
    """
    kwargs.setdefault("accept_downloads", False)
    if browser.native_fingerprint:
        context = await browser.new_context(**kwargs)
    else:
        context = await browser.new_context(locale="en-US", **kwargs)
        await _inject_stealth(context)
    if hasattr(context, "on"):
        context.on("page", _guard_page_downloads)
    return context


async def _context_navigate_with_proxy_fallback(
    browser,
    url: str,
    proxy_pool: list[str],
    ctx_kwargs: dict,
    max_proxy_tries: int = 5,
) -> tuple:
    """
    Called only after a CF captcha fires on the initial direct (no-proxy) load.
    Tries up to `max_proxy_tries` random proxies, skipping any whose navigation
    fails.  Falls back to a direct connection on the final attempt so
    the job never hard-fails solely because of a bad proxy.
    Returns (context, page).
    """
    tried: set[str] = set()
    pool = list(proxy_pool)
    last_exc: Exception | None = None
    total = max(max_proxy_tries, 1)

    for attempt in range(total):
        is_last = attempt == total - 1
        untried = [p for p in pool if p not in tried]
        if not untried or is_last:
            proxy_cfg: dict | None = None
            is_last = True
        else:
            chosen = random.choice(untried)
            tried.add(chosen)
            proxy_cfg = {"server": chosen}

        label = proxy_cfg["server"][:60] if proxy_cfg else "direct (no proxy)"
        logger.info(f"CF bypass attempt {attempt + 1}/{total}: {label}")

        kwargs = dict(ctx_kwargs)
        if proxy_cfg:
            kwargs["proxy"] = proxy_cfg

        ctx = await _open_context(browser, **kwargs)
        pg = await ctx.new_page()

        try:
            await _safe_goto(pg, url)
            return ctx, pg
        except Exception as e:
            last_exc = e
            # goto only raises on network failures, so through a proxy any
            # error (refused, tunnel, ERR_TIMED_OUT from a dead proxy) means
            # this route is unusable — rotate instead of aborting the job.
            if not is_last and proxy_cfg:
                logger.warning(f"Proxy error, trying next ({str(e)[:80]})…")
                try:
                    await ctx.close()
                except Exception:
                    pass
                continue
            try:
                await ctx.close()
            except Exception:
                pass
            raise

    raise last_exc or RuntimeError(f"All proxy attempts exhausted for {url}")


async def run_extraction(
    url: str,
    user_agent: str,
    llm_manager=None,
    max_record_seconds: int | None = None,
    cancel_event: threading.Event | None = None,
    phase_callback=None,
    progress_callback=None,
    referer: str | None = None,
    job_id: str | None = None,
    category: str = "",
    title_hint: str | None = None,
    thumbnail_hint: str | None = None,
    checkpoint_callback=None,
    segment_seconds: int = DEFAULT_RECORD_SEGMENT_SECONDS,
) -> tuple[str, str, list[str], str, str]:
    """
    Async Playwright scraping pipeline.
    `referer` is the page a direct video file came from (an album page);
    its media host refuses requests without it.
    Returns: (html, screenshot_b64, network_video_urls, thumbnail_url, temp_video_url)
    """
    html = ""
    soup = None
    screenshot_b64 = ""
    network_video_urls: list[str] = []
    temp_video_url: str | None = None
    dom_video_duration: float | None = None
    declared_video_duration: float | None = None
    _heavy_persist_fn: Callable[[str, str | None], None] | None = None

    storage = _settings.temp_storage_dir
    os.makedirs(storage, exist_ok=True)

    logger.debug(f"Starting extraction pipeline for: {url}")

    # ── Embedded-video fast-path (no Playwright, no LLM) ──
    embed_result = await _detect_direct_video_embed(url, user_agent)
    if embed_result:
        if phase_callback:
            phase_callback("fast_pass")
        embedded_src, embed_html = embed_result
        dl_url = await _download_embed_video(
            embedded_src,
            referer=browser_referer(referer or url, embedded_src),
            progress_callback=progress_callback,
        )
        if dl_url:
            logger.info("Embedded fast-path succeeded — skipping Playwright and LLM.")
            embed_soup = BeautifulSoup(embed_html, "html.parser")
            embed_thumbnail = None
            og_img = embed_soup.find("meta", property="og:image", content=True)
            if og_img:
                embed_thumbnail = og_img["content"]
            if not embed_thumbnail:
                vt = embed_soup.find("video", poster=True)
                if vt:
                    embed_thumbnail = vt.get("poster")
            return embed_html, "", [embedded_src], embed_thumbnail or "", dl_url
        logger.warning("Embedded fast-path: download failed, falling through to Playwright.")

    # ── yt-dlp page fast-path ──────────────────────────────────────────────────
    # Many video hosting platforms have yt-dlp
    # extractors that know how to decode obfuscated player JS, refresh HLS tokens,
    # and handle cookie-based auth.  For unsupported sites yt-dlp fails within a
    # few seconds with "Unsupported URL", so this adds minimal latency.
    ytdlp_pre = await _try_ytdlp_on_page(
        url, user_agent, timeout_s=90, progress_callback=progress_callback
    )
    if ytdlp_pre:
        logger.info("yt-dlp page fast-path succeeded — skipping Playwright.")
        return "", "", [url], "", ytdlp_pre
    logger.debug("yt-dlp page fast-path: no result, proceeding to Playwright.")

    # ── Player-config fast path (no browser) ──────────────────────────────────
    # Video hosts write the stream into their player's script, often packed,
    # and article pages embed those players in iframes.
    # Players list previews and ads next to the video, so their streams go
    # through the same checks as everything the browser finds.
    player = await find_player_streams(url, user_agent)
    player_pages = {s.url: s.player_page for s in player.streams}

    def player_referer(media_url: str) -> str:
        return browser_referer(player_pages[media_url], media_url)

    if player_pages:
        if phase_callback:
            phase_callback("fast_pass")
        _, _, vetting = await _vet_media_urls(
            list(player_pages), [], player.facts, player.facts.duration,
            lambda u: probe_remote_duration(u, player_referer(u), user_agent),
        )
        for candidate in vetting.kept[:_MAX_PLAYER_STREAMS]:
            logger.info(f"Player config stream from {player_pages[candidate.url][:80]}: {candidate.url[:100]}")
            if progress_callback:
                progress_callback(0)
            dl_url = await _download_embed_video(
                candidate.url,
                referer=player_referer(candidate.url),
                user_agent=user_agent,
                progress_callback=progress_callback,
            )
            if not dl_url:
                continue
            local_path = os.path.join(storage, dl_url.rstrip("/").split("/")[-1])
            accepted, reason = is_acceptable_download(
                candidate.trusted, _probe_file_duration(local_path), player.facts.duration
            )
            if accepted:
                logger.info("Player-config fast path succeeded — skipping Playwright.")
                return "", "", [candidate.url], "", dl_url
            logger.info(f"Discarding player config stream: {reason}")
            try:
                os.remove(local_path)
            except OSError:
                pass

    # Resolve persistent cookie storage path
    profile_dir = _settings.browser_profile_dir
    os.makedirs(profile_dir, exist_ok=True)
    state_file = os.path.join(profile_dir, "storage_state.json")

    proxy_pool = _settings.proxy_urls  # may be empty list

    try:
        if cancel_event and cancel_event.is_set():
            raise asyncio.CancelledError("Job cancelled")
        async with async_playwright() as p:
            logger.debug(
                "Launching browser through the configured adapter (%s)",
                _settings.browser_provider,
            )
            browser = await launch_browser(
                p,
                _settings,
                user_agent,
                HEADLESS_OPTIONS,
            )
            # From here on, every browser context and media download must claim
            # the engine's real user agent; a mismatched one fails bot checks and
            # invalidates clearance cookies, which are bound to the user agent.
            user_agent = await browser.native_user_agent()
            logger.debug(f"Browser user agent: {user_agent}")

            # ─────────────────────────────────────────
            # FAST PASS  (metadata + network sniff)
            # ─────────────────────────────────────────
            logger.debug("--- FAST PASS ---")
            if phase_callback:
                phase_callback("fast_pass")

            # Load persistent storage state (cookies/localStorage) so the browser
            # looks like a returning human visitor that has already accepted consent
            # banners, passed bot checks, and has a browsing history.
            _storage_state = state_file if os.path.exists(state_file) else None
            context = await _open_context(
                browser,
                user_agent=user_agent,
                timezone_id="America/New_York",
                viewport={"width": 1920, "height": 1080},
                storage_state=_storage_state,
            )
            page = await context.new_page()

            # Each media URL with the document that requested it, for its Referer.
            seen_media = MediaSources(url)

            def handle_request(request):
                r_url = request.url
                doc_url = _document_url(request)
                if doc_url and is_ad_frame_url(doc_url):
                    return
                # Use path-only matching so query-string tokens don't break extension checks
                # e.g. https://cdn.example.com/video.m3u8?token=abc  →  path ends in .m3u8
                r_path = urlparse(r_url).path.lower()
                if any(r_path.endswith(ext) for ext in [".mp4", ".m3u8", ".webm", ".mov", ".flv", ".avi"]):
                    if _is_ad_video_url(r_url):
                        logger.debug(f"Ad URL filtered: {r_url[:80]}")
                        return
                    lower_url = r_url.lower()
                    is_fragment = any(x in lower_url for x in ["_init_", "fragment", "chunk", "seg-", "/init"])
                    if not is_fragment and re.search(r'[_\-\/]\d{3,}[_\-\.]', lower_url):
                        is_fragment = True
                    if not is_fragment:
                        logger.debug(f"Network intercept: {r_url}")
                        seen_media.add(r_url, doc_url)

            def handle_response(response):
                # Catch video URLs by content-type — covers HLS manifests and direct
                # video files that don't have a standard extension in their path.
                try:
                    r_url = response.url
                    doc_url = _document_url(response.request)
                    if _is_ad_video_url(r_url) or r_url.startswith("blob:") or (doc_url and is_ad_frame_url(doc_url)):
                        return
                    ct = (response.headers.get("content-type") or "").lower().split(";")[0].strip()
                    if ct in ("application/x-mpegurl", "application/vnd.apple.mpegurl",
                              "application/dash+xml"):
                        logger.debug(f"Manifest (content-type={ct}): {r_url[:80]}")
                        seen_media.add(r_url, doc_url)
                    elif ct.startswith("video/"):
                        cl = int(response.headers.get("content-length") or 0)
                        if cl > 100_000:
                            logger.debug(f"Video response ({ct}, {cl // 1024}KB): {r_url[:80]}")
                            seen_media.add(r_url, doc_url)
                except Exception:
                    pass

            async def handle_api_response(response):
                # Players that fetch their source from an API name the stream in
                # the answer, whether or not playback ever starts.
                try:
                    doc_url = _document_url(response.request)
                    if doc_url and is_ad_frame_url(doc_url):
                        return
                    content_type = (response.headers.get("content-type") or "").split(";")[0].strip()
                    if not is_api_answer(response.request.resource_type, content_type):
                        return
                    if int(response.headers.get("content-length") or 0) > _MAX_API_BODY_BYTES:
                        return
                    body = await response.text()
                except Exception as exc:
                    logger.debug(f"API response unreadable: {exc}")
                    return
                if len(body) > _MAX_API_BODY_BYTES:
                    return
                for api_url in api_media_urls(response.request.resource_type, content_type, body, response.url):
                    if _is_ad_video_url(api_url) or is_ad_frame_url(response.url):
                        continue
                    logger.info(f"Player API named a stream: {api_url[:100]}")
                    seen_media.add(api_url, doc_url)

            def _attach_listeners(target_page):
                target_page.on("request", handle_request)
                target_page.on("response", handle_response)
                target_page.on("response", handle_api_response)

            _attach_listeners(page)

            logger.debug("Navigating (Fast Pass)…")
            await _safe_goto(page, url)
            await asyncio.sleep(random.uniform(1.5, 2.5))

            # ── Cloudflare challenge: clear session + rotate proxy + retry ──────
            if await _is_cloudflare_challenge(page):
                logger.info("Fast Pass: CF challenge detected — clearing cookies, rotating proxy, retrying…")

                # 1. Discard the challenged context and any cached state
                try:
                    await context.close()
                except Exception:
                    pass
                try:
                    if os.path.exists(state_file):
                        os.remove(state_file)
                        logger.debug("Storage state cleared (fresh session for retry).")
                except Exception:
                    pass

                # 2. New context: one proxy attempt (triggered by the CF captcha above),
                #    falls back to direct if the proxy itself is broken
                context, page = await _context_navigate_with_proxy_fallback(
                    browser,
                    url,
                    proxy_pool,
                    {
                        "user_agent": user_agent,
                        "timezone_id": "America/New_York",
                        "viewport": {"width": 1920, "height": 1080},
                    },
                )
                _attach_listeners(page)
                await asyncio.sleep(random.uniform(1.5, 2.5))

                # 3. Run click-based bypass steps (auto-wait → DOM click → LLM → heuristics)
                cf_ok = await _bypass_cloudflare(page, llm_manager)
                if not cf_ok:
                    logger.warning("Fast Pass: CF challenge persists after rotate + bypass — continuing anyway.")
                await asyncio.sleep(random.uniform(1.0, 2.0))
            else:
                await _human_mouse_wander(page)
                await _human_scroll(page, n=1)
                await asyncio.sleep(random.uniform(0.8, 1.8))

            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            page_facts = extract_page_facts(soup, url)
            if page_facts.duration:
                dom_video_duration = declared_video_duration = page_facts.duration
                logger.info(f"HTML video duration metadata: {dom_video_duration:.1f}s")
            if page_facts.content_urls or page_facts.video_id:
                logger.info(
                    f"Page video facts: id={page_facts.video_id} "
                    f"contentUrl={[u[:80] for u in page_facts.content_urls]}"
                )

            # ── Stage 1: LLM vision navigation analysis ──
            play_selector: str | None = None
            fullscreen_selector: str | None = None
            settings_selector: str | None = None
            quality_selector: str | None = None
            main_video_selector: str | None = None
            direct_video_url_llm: str | None = None

            if llm_manager:
                logger.debug("Capturing screenshot for navigation vision analysis…")
                nav_bytes = await ComputerUse(page).screenshot(quality=80)
                nav_b64 = base64.b64encode(nav_bytes).decode()
                try:
                    with open(os.path.join(storage, "debug_nav.jpg"), "wb") as f:
                        f.write(nav_bytes)
                except Exception:
                    pass

                player_context = player_html(await page.content())
                try:
                    logger.info(f"Invoking LLM for navigation selectors ({len(player_context)} chars of player HTML)…")
                    nav_map = await llm_manager.execute(Prompts.navigation_selectors_vision(player_context), nav_b64)
                    play_selector = nav_map.get("play_selector")
                    fullscreen_selector = nav_map.get("fullscreen_selector")
                    settings_selector = nav_map.get("settings_selector")
                    quality_selector = nav_map.get("quality_selector")
                    main_video_selector = nav_map.get("main_video_selector")
                    direct_video_url_llm = nav_map.get("direct_video_url")
                    llm_duration = _parse_duration_seconds(nav_map.get("duration"))
                    if llm_duration:
                        dom_video_duration = llm_duration
                        declared_video_duration = declared_video_duration or llm_duration
                        logger.info(f"LLM navigation duration: {dom_video_duration:.1f}s")
                    logger.info(f"Nav map: play=[{play_selector}], main=[{main_video_selector}], direct=[{direct_video_url_llm}]")
                    await _set_quality(page, settings_selector, quality_selector)
                except Exception as e:
                    logger.warning(f"LLM navigation mapper failed: {e}")

            if direct_video_url_llm:
                seen_media.add(direct_video_url_llm)

            # ── Vision-guided (Eyes & Hands) mount/playback when LLM is present; legacy heuristics only otherwise ──
            playback_started = False
            if llm_manager:
                if await _is_playing(page) or await _has_non_ad_video(page):
                    logger.info("Fast Pass: media already active — skipping agentic interact.")
                    playback_started = True
                else:
                    playback_started = bool(
                        await _agentic_interact(
                            page, llm_manager, max_attempts=6, extract_only=True
                        )
                    )
                # Give the player time to request the video stream after clicking play.
                # HLS/DASH manifests triggered by the click will appear in network_urls
                # only if we wait for the XHR to complete before reading seen_media.
                await asyncio.sleep(3.0)
            else:
                await activate_player_facades(page)
                if not await _is_playing(page):
                    for sel in [play_selector, 'button[aria-label*="play" i]', '.vjs-big-play-button', 'video']:
                        if sel and await _try_click(page, sel):
                            break
                await asyncio.sleep(3.0)
                playback_started = await _is_playing(page) or await _has_non_ad_video(page)

            # ── Read every DOM <video> with the evidence used to spot ads ──
            dom_elements: list[VideoElement] = []
            main_dom_url: str | None = None
            try:
                dom_elements = parse_video_elements(await page.evaluate(VIDEO_ELEMENTS_JS), url)
                for el in dom_elements:
                    if el.src.startswith("http"):
                        seen_media.add(el.src)
                main = main_element(dom_elements)
                if main:
                    if main.src.startswith("http"):
                        main_dom_url = main.src
                        logger.info(f"Main video DOM src (largest non-ad): {main_dom_url[:100]}")
                    if main.duration and main.duration >= MIN_FULL_VIDEO_SECONDS and (
                        not declared_video_duration or main.duration >= declared_video_duration * 0.5
                    ):
                        dom_video_duration = float(main.duration)
                        logger.info(f"DOM video duration: {dom_video_duration:.1f}s")
            except Exception as e:
                logger.debug(f"DOM video query failed: {e}")
            # Also check iframes (some players embed inside iframes)
            if not main_dom_url:
                playing = await _get_main_playing_video_url(page)
                if playing:
                    main_dom_url, player_document = playing
                    seen_media.add(main_dom_url, player_document)
                    if main_element(dom_elements) is None:
                        # No player in the top frame, so the iframe's is the main one.
                        dom_elements.append(VideoElement(
                            src=main_dom_url, area=0, duration=None,
                            muted=False, loop=False, controls=True, container="",
                        ))

            cu = ComputerUse(page)
            await cu.mouse_move(random.randint(100, 500), random.randint(100, 500))
            await asyncio.sleep(1.5)

            logger.debug("Capturing main screenshot…")
            screenshot_bytes = await cu.screenshot(quality=85, full_page=True)
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode()
            try:
                with open(os.path.join(storage, "debug_main.jpg"), "wb") as f:
                    f.write(screenshot_bytes)
            except Exception:
                pass

            # ── Identify main video URL and try direct download ──
            # Media often sits behind the same Cloudflare clearance as the page,
            # so probes and downloads reuse the browser session's cookies.
            session_cookies = _ffmpeg_cookies(await context.cookies())
            # The page's declared video is a candidate even when the player
            # never requested it (an ad was playing, or playback never began).
            # If the real one is blocked, the agent pass records it.
            rejected, to_try, vetting = await _vet_media_urls(
                seen_media.urls() + list(page_facts.content_urls), dom_elements, page_facts,
                declared_video_duration,
                lambda u: probe_remote_duration(u, seen_media.referer(u), user_agent, session_cookies),
            )
            logger.info(
                f"Video URLs: {len(seen_media)} seen, {len(page_facts.content_urls)} declared, "
                f"{len(rejected)} ads; trying {len(to_try)}"
                f"{' trusted' if to_try and to_try[0].trusted else ''}"
            )
            if vetting.only_trailers:
                if playback_started:
                    raise RuntimeError(
                        "Only a trailer is available on this page: every video file is far "
                        f"shorter than the stated ~{declared_video_duration:.0f}s."
                    )
                logger.warning(
                    "Saw only short preview/trailer URLs without confirmed playback; "
                    "continuing to yt-dlp / Heavy Pass."
                )
            for candidate in vetting.kept:
                cand_url = candidate.url
                if await _is_forbidden(cand_url, context.request, seen_media.referer(cand_url)):
                    logger.warning(f"Forbidden URL (skipped): {cand_url[:80]}")
                    continue

                evidence = ", ".join(candidate.reasons) or "no page evidence"
                logger.info(f"Trying candidate (score {candidate.score}: {evidence}): {cand_url[:100]}")
                # The page's stated length beats the player's, which may be an ad.
                expected_length = declared_video_duration or dom_video_duration
                if progress_callback:
                    progress_callback(0)
                dl_url = await _download_video_direct(
                    cand_url, seen_media.referer(cand_url), user_agent,
                    total_duration_s=expected_length,
                    progress_callback=progress_callback,
                    cookies=session_cookies,
                )
                if not dl_url:
                    logger.info("ffmpeg failed for candidate, trying next.")
                    continue

                # Length guard: pre-rolls and sliders download fine but are short.
                local_path = os.path.join(storage, dl_url.rstrip("/").split("/")[-1])
                accepted, reason = is_acceptable_download(
                    candidate.trusted, _probe_file_duration(local_path), expected_length
                )
                if not accepted:
                    logger.warning(f"Discarding download, likely an ad: {reason}")
                    try:
                        os.remove(local_path)
                    except Exception:
                        pass
                    continue

                temp_video_url = dl_url
                network_video_urls = [cand_url]
                logger.info(f"Fast Pass: download accepted — {dl_url.split('/')[-1]}")
                break

            if not network_video_urls:
                logger.info("Fast Pass: no valid video URL found via network intercept.")
                # yt-dlp fallback: the network interceptor captured a URL but the
                # direct download failed (tokenised URL, auth headers, etc.).  yt-dlp
                # re-fetches the page and gets fresh tokens — try it on the original
                # page URL before committing to the slow MediaRecorder heavy pass.
                logger.info("Fast Pass: trying yt-dlp on original page URL as fallback…")
                ytdlp_fallback = await _try_ytdlp_on_page(
                    url,
                    user_agent,
                    timeout_s=90,
                    total_duration_s=declared_video_duration or dom_video_duration,
                    progress_callback=progress_callback,
                )
                if ytdlp_fallback:
                    logger.info("yt-dlp fallback succeeded — skipping Heavy Pass.")
                    temp_video_url = ytdlp_fallback
                    network_video_urls = [url]
                else:
                    logger.info("yt-dlp fallback: no result — proceeding to Heavy Pass.")

            if temp_video_url:
                try:
                    remove_checkpoint(checkpoint_dir_for(storage, compute_recording_checkpoint_key(url)))
                except Exception:
                    pass

            # Persist cookies/localStorage for future sessions
            try:
                await context.storage_state(path=state_file)
                logger.debug("Browser storage state saved.")
            except Exception as _e:
                logger.debug(f"Could not save storage state: {_e}")

            await context.close()

            # ── Compute initial recording cap (None = unlimited unless duration or override set) ──
            actual_record_seconds = resolve_recording_cap(
                dom_video_duration, max_record_seconds, pad_s=_RECORD_DURATION_PAD_SECONDS
            )
            cap_desc = f"{actual_record_seconds}s" if actual_record_seconds is not None else "unlimited"
            logger.info(f"Recording cap: {cap_desc}")

            # ─────────────────────────────────────────
            # HEAVY PASS  (MediaRecorder / Screencast fallback with checkpoints)
            # ─────────────────────────────────────────
            if not network_video_urls:
                if cancel_event and cancel_event.is_set():
                    logger.info("Job cancelled before Heavy Pass.")
                    await browser.close()
                    raise asyncio.CancelledError("Job cancelled")

                ttl_seconds = _settings.enhance_checkpoint_ttl_seconds
                use_checkpoint = should_enable_recording_checkpoint(dom_video_duration, segment_seconds)
                if use_checkpoint:
                    ckpt_dir, ckpt_manifest, resumed_ckpt = prepare_recording_checkpoint(
                        temp_storage_dir=storage,
                        url=url,
                        job_id=job_id or uuid.uuid4().hex,
                        ttl_seconds=ttl_seconds,
                        category=category,
                        referer=referer,
                        title_hint=title_hint,
                        thumbnail_hint=thumbnail_hint,
                        create_if_missing=False,
                    )
                else:
                    ckpt_dir, ckpt_manifest, resumed_ckpt = None, None, False
                    try:
                        remove_checkpoint(checkpoint_dir_for(storage, compute_recording_checkpoint_key(url)))
                    except Exception:
                        pass
                    logger.info(
                        f"[Checkpoint] Video duration {dom_video_duration:.0f}s <= {segment_seconds}s — skipping checkpoints."
                    )

                resume_offset_s = float(ckpt_manifest.get("last_media_time_s") or 0.0) if (resumed_ckpt and ckpt_manifest) else 0.0
                base_recorded_s = float(ckpt_manifest.get("recorded_seconds") or 0.0) if (resumed_ckpt and ckpt_manifest) else 0.0
                if resumed_ckpt and ckpt_manifest:
                    if not dom_video_duration and ckpt_manifest.get("duration_s"):
                        dom_video_duration = float(ckpt_manifest["duration_s"])
                    logger.info(
                        f"[Checkpoint] Resuming {url} from ct={resume_offset_s:.1f}s "
                        f"({len(ckpt_manifest.get('segments') or [])} saved segments, "
                        f"{base_recorded_s:.1f}s recorded)."
                    )
                    if checkpoint_callback:
                        checkpoint_callback(ckpt_manifest)

                def _persist_incomplete_checkpoint(status_label: str, err_msg: str | None = None) -> None:
                    if ckpt_dir is None or ckpt_manifest is None:
                        return
                    saved = valid_recording_segments(ckpt_dir, ckpt_manifest.get("segments"))
                    if saved:
                        ckpt_manifest["segments"] = saved
                        update_checkpoint_manifest(
                            ckpt_dir,
                            ckpt_manifest,
                            ttl_seconds=ttl_seconds,
                            status=status_label,
                            error=err_msg,
                        )
                        if checkpoint_callback:
                            checkpoint_callback(ckpt_manifest)
                    else:
                        remove_checkpoint(ckpt_dir)

                _heavy_persist_fn = _persist_incomplete_checkpoint
                logger.warning(f"Starting MediaRecorder Heavy Pass ({cap_desc})…")
                _storage_state_heavy = state_file if os.path.exists(state_file) else None
                heavy_context = await _open_context(
                    browser,
                    accept_downloads=False,
                    user_agent=user_agent,
                    timezone_id="America/New_York",
                    viewport={"width": 1920, "height": 1080},
                    storage_state=_storage_state_heavy,
                )
                heavy_page = await heavy_context.new_page()

                await _safe_goto(heavy_page, url)
                await asyncio.sleep(random.uniform(1.2, 2.2))

                # ── Cloudflare challenge: clear session + rotate proxy + retry ──
                if await _is_cloudflare_challenge(heavy_page):
                    logger.info("Heavy Pass: CF challenge detected — clearing cookies, rotating proxy, retrying…")

                    # 1. Discard challenged context and cached state
                    try:
                        await heavy_context.close()
                    except Exception:
                        pass
                    try:
                        if os.path.exists(state_file):
                            os.remove(state_file)
                            logger.debug("Storage state cleared (fresh session for heavy pass retry).")
                    except Exception:
                        pass

                    # 2. New context: one proxy attempt (triggered by the CF captcha above),
                    #    falls back to direct if the proxy itself is broken
                    heavy_context, heavy_page = await _context_navigate_with_proxy_fallback(
                        browser,
                        url,
                        proxy_pool,
                        {
                            "accept_downloads": False,
                            "user_agent": user_agent,
                            "timezone_id": "America/New_York",
                            "viewport": {"width": 1920, "height": 1080},
                        },
                    )
                    await asyncio.sleep(random.uniform(1.5, 2.5))

                    # 3. Click-based bypass (auto-wait → DOM click → LLM → heuristics)
                    cf_ok = await _bypass_cloudflare(heavy_page, llm_manager)
                    if not cf_ok:
                        logger.warning("Heavy Pass: CF challenge persists after rotate + bypass — continuing anyway.")
                    await asyncio.sleep(random.uniform(1.0, 2.0))
                else:
                    await _human_mouse_wander(heavy_page)

                if not llm_manager:
                    await activate_player_facades(heavy_page)

                if phase_callback:
                    phase_callback("heavy_pass_waiting")
                logger.info("Heavy Pass: polling for media readiness (up to 15s)…")
                media_ready = await _wait_for_media_ready(heavy_page, timeout_s=15)
                if media_ready:
                    logger.info("Heavy Pass: media ready (play button / video visible).")
                else:
                    logger.info("Heavy Pass: media readiness timeout — proceeding anyway.")

                main_selector = await _get_main_video_selector(heavy_page, main_video_selector)
                logger.debug(f"Targeting main video: {main_selector}")

                # The fast pass already mapped this page's player; ask again
                # only when it found nothing.
                if llm_manager and not (main_video_selector or play_selector):
                    try:
                        logger.info("Heavy Pass: capturing HTML for LLM navigation analysis…")
                        player_context = player_html(await heavy_page.content())
                        heavy_nav_bytes = await ComputerUse(heavy_page).screenshot(quality=80)
                        heavy_nav_b64 = base64.b64encode(heavy_nav_bytes).decode()
                        heavy_nav_map = await llm_manager.execute(
                            Prompts.navigation_selectors_vision(player_context), heavy_nav_b64
                        )
                        if heavy_nav_map.get("play_selector"):
                            play_selector = heavy_nav_map["play_selector"]
                            logger.info(f"Heavy Pass: updated play_selector=[{play_selector}]")
                        if heavy_nav_map.get("main_video_selector"):
                            main_video_selector = heavy_nav_map["main_video_selector"]
                            main_selector = await _get_main_video_selector(heavy_page, main_video_selector)
                            logger.info(f"Heavy Pass: updated main_selector=[{main_selector}]")
                        llm_duration = _parse_duration_seconds(heavy_nav_map.get("duration"))
                        if llm_duration:
                            dom_video_duration = llm_duration
                            duration_cap = resolve_recording_cap(
                                dom_video_duration, max_record_seconds, pad_s=_RECORD_DURATION_PAD_SECONDS
                            )
                            if duration_cap is not None and (actual_record_seconds is None or duration_cap < actual_record_seconds):
                                logger.info(
                                    f"Heavy Pass: LLM navigation duration={dom_video_duration:.1f}s; "
                                    f"updating recording cap to {duration_cap}s."
                                )
                                actual_record_seconds = duration_cap
                            else:
                                logger.info(f"Heavy Pass: LLM navigation duration={dom_video_duration:.1f}s")
                    except Exception as e:
                        logger.warning(f"Heavy Pass LLM navigation analysis failed: {e}")

                if await _is_playing(heavy_page):
                    logger.info("Heavy Pass: video already playing (autoplay) — skipping agentic interact.")
                    playing = True
                else:
                    playing = await _agentic_interact(heavy_page, llm_manager, max_attempts=7)
                    if not playing:
                        playing = await _force_play_js(heavy_page)
                        if not playing and not llm_manager:
                            await activate_player_facades(heavy_page)
                            playing = await _force_play_js(heavy_page)
                        if not playing:
                            logger.error("Could not confirm playback — aborting recording to avoid blank capture.")
                            await heavy_context.close()
                            await browser.close()
                            raise RuntimeError("Playback could not be confirmed; recording aborted.")

                if settings_selector or quality_selector:
                    await _set_quality(heavy_page, settings_selector, quality_selector)

                if fullscreen_selector:
                    try:
                        logger.info(f"[Agent] Clicking provided fullscreen selector: {fullscreen_selector!r}")
                        await heavy_page.click(fullscreen_selector, timeout=2000)
                    except Exception:
                        logger.info(f"[Agent] Provided fullscreen selector click failed: {fullscreen_selector!r}")

                if not await _wait_for_playback_started(heavy_page, timeout_s=5):
                    logger.error("Playback-start detector failed before MediaRecorder injection.")
                    await heavy_context.close()
                    await browser.close()
                    raise RuntimeError("Playback could not be confirmed before recording.")

                # Find the frame that actually holds the video element.
                # Streaming platforms embed their player
                # inside an <iframe>; calling captureStream() must happen inside
                # that frame's execution context, not the parent page.
                target_frame = await pick_recording_target_frame(heavy_page)
                if target_frame is not heavy_page:
                    logger.info(f"Heavy Pass: video located in iframe — {target_frame.url[:60]}")
                main_selector = await _get_main_video_selector(target_frame, main_video_selector)
                prev_target_frame = target_frame
                target_frame, _ = await wait_through_preroll_ad(
                    heavy_page, target_frame, main_selector, dom_video_duration, cancel_event,
                    llm_manager=llm_manager,
                )
                if target_frame is not prev_target_frame:
                    main_selector = await _get_main_video_selector(target_frame, main_video_selector)
                effective_resume_s = 0.0
                if resume_offset_s > 2.0:
                    achieved_ct = await seek_video_to_checkpoint(target_frame, main_selector, resume_offset_s)
                    if achieved_ct is None:
                        if ckpt_dir is not None:
                            remove_checkpoint(ckpt_dir)
                        ckpt_dir, ckpt_manifest, _ = prepare_recording_checkpoint(
                            temp_storage_dir=storage,
                            url=url,
                            job_id=job_id or uuid.uuid4().hex,
                            ttl_seconds=ttl_seconds,
                            category=category,
                            referer=referer,
                            title_hint=title_hint,
                            thumbnail_hint=thumbnail_hint,
                            create_if_missing=False,
                        )
                        base_recorded_s = 0.0
                    else:
                        effective_resume_s = achieved_ct
                logger.debug(f"MediaRecorder target: {'iframe' if target_frame is not heavy_page else 'main'} / {main_selector}")

                try:
                    target_duration = await target_frame.evaluate(f'''() => {{
                        const video = document.querySelector({repr(main_selector)});
                        if (!video || !Number.isFinite(video.duration) || video.duration <= 0) return null;
                        return video.duration;
                    }}''')
                    if target_duration and isinstance(target_duration, (int, float)):
                        target_duration = float(target_duration)
                        is_full_length = (
                            target_duration >= dom_video_duration * 0.5
                            if dom_video_duration
                            else target_duration >= MIN_FULL_VIDEO_SECONDS or not dom_video_duration
                        )
                        if is_full_length:
                            if not dom_video_duration or target_duration > dom_video_duration:
                                dom_video_duration = target_duration
                            remaining_target = max(1.0, dom_video_duration - effective_resume_s) if effective_resume_s > 0 else target_duration
                            duration_cap = resolve_recording_cap(
                                remaining_target, max_record_seconds, pad_s=_RECORD_DURATION_PAD_SECONDS
                            )
                            if duration_cap is not None and (actual_record_seconds is None or duration_cap < actual_record_seconds):
                                logger.info(
                                    f"[MediaRecorder] Updating recording cap to {duration_cap}s "
                                    f"based on remaining player duration ({remaining_target:.1f}s / total {dom_video_duration:.1f}s)."
                                )
                                actual_record_seconds = duration_cap
                            else:
                                logger.info(
                                    f"[MediaRecorder] Active player duration detected: "
                                    f"{target_duration:.1f}s (recording cap remains {actual_record_seconds or 'unlimited'})."
                                )
                        else:
                            logger.info(
                                f"[MediaRecorder] Ignoring short player duration ({target_duration:.1f}s) "
                                f"because page metadata expects ~{dom_video_duration:.0f}s."
                            )
                except Exception as duration_err:
                    logger.debug(f"[MediaRecorder] Active player duration check failed: {duration_err}")

                if (
                    ckpt_dir is not None
                    and dom_video_duration is not None
                    and not should_enable_recording_checkpoint(dom_video_duration, segment_seconds)
                ):
                    logger.info(
                        f"[Checkpoint] Player duration {dom_video_duration:.0f}s <= {segment_seconds}s — disabling checkpoints."
                    )
                    remove_checkpoint(ckpt_dir)
                    ckpt_dir, ckpt_manifest = None, None
                    effective_resume_s = 0.0
                    base_recorded_s = 0.0

                if effective_resume_s > 0 and dom_video_duration:
                    actual_record_seconds = resolve_recording_cap(
                        max(1.0, dom_video_duration - effective_resume_s),
                        max_record_seconds,
                        pad_s=_RECORD_DURATION_PAD_SECONDS,
                    )

                progress_record_seconds = (
                    max(1, math.ceil(dom_video_duration))
                    if dom_video_duration
                    else actual_record_seconds
                )
                if dom_video_duration:
                    logger.info(
                        f"[MediaRecorder] Frontend progress duration: "
                        f"{progress_record_seconds}s from detected video duration "
                        f"({dom_video_duration:.1f}s); recording cap is {actual_record_seconds or 'unlimited'}."
                    )
                if phase_callback:
                    phase_callback("heavy_pass_recording", recording_duration=progress_record_seconds)

                # Log video state just before injecting so we know what we're recording
                try:
                    pre_state = await target_frame.evaluate(f'''() => {{
                        const v = document.querySelector({repr(main_selector)});
                        if (!v) return {{ found: false }};
                        return {{
                            found: true, paused: v.paused,
                            currentTime: v.currentTime,
                            readyState: v.readyState,
                            src: (v.currentSrc || '').slice(0, 80),
                        }};
                    }}''')
                    if pre_state.get('found'):
                        logger.info(
                            f"[MediaRecorder] Pre-injection video state: "
                            f"paused={pre_state.get('paused')}, "
                            f"currentTime={pre_state.get('currentTime', 0):.2f}s, "
                            f"readyState={pre_state.get('readyState')}, "
                            f"src={pre_state.get('src')!r}"
                        )
                    else:
                        logger.warning(
                            f"[MediaRecorder] Video element NOT found with selector {main_selector!r} "
                            f"in {'iframe' if target_frame is not heavy_page else 'main frame'}"
                        )
                except Exception as _pre_err:
                    logger.debug(f"[MediaRecorder] Pre-injection state check failed: {_pre_err}")

                logger.info(
                    f"[MediaRecorder] Injecting recorder — "
                    f"frame: {'iframe (' + target_frame.url[:50] + ')' if target_frame is not heavy_page else 'main frame'}, "
                    f"selector: {main_selector!r}"
                )
                await target_frame.evaluate(f'''async () => {{
                    window.recorderChunks = [];
                    window.mediaRecorderError = null;
                    window.mediaRecorderStats = {{ started: false, mimeType: null, trackCount: 0, videoTrackCount: 0 }};
                    const video = document.querySelector({repr(main_selector)});
                    if (!video) {{
                        window.mediaRecorderError = "video-element-not-found";
                    }} else {{
                        try {{
                            const waitOrTimeout = (p, ms = 1500) => Promise.race([
                                Promise.resolve(p).catch(() => {{}}),
                                new Promise(r => setTimeout(r, ms)),
                            ]);
                            if (video.paused && (video.currentSrc || video.src)) {{
                                await waitOrTimeout(video.play());
                                await new Promise(r => setTimeout(r, 300));
                            }}
                            if (video.requestFullscreen) {{
                                await waitOrTimeout(video.requestFullscreen(), 1000);
                            }} else if (video.webkitRequestFullscreen) {{
                                await waitOrTimeout(video.webkitRequestFullscreen(), 1000);
                            }}
                            const stream = video.captureStream ? video.captureStream() : video.mozCaptureStream();
                            const tracks = stream ? stream.getTracks() : [];
                            const videoTracks = stream ? stream.getVideoTracks() : [];
                            window.mediaRecorderStats.trackCount = tracks.length;
                            window.mediaRecorderStats.videoTrackCount = videoTracks.length;
                            if (!stream || !videoTracks.length) {{
                                throw new Error("captureStream returned no video tracks");
                            }}
                            const mimeTypes = [
                                "video/webm;codecs=vp8,opus",
                                "video/webm;codecs=vp8",
                                "video/webm;codecs=vp9",
                                "video/webm",
                            ];
                            const mimeType = mimeTypes.find(type =>
                                !window.MediaRecorder ||
                                !MediaRecorder.isTypeSupported ||
                                MediaRecorder.isTypeSupported(type)
                            );
                            const options = mimeType ? {{ mimeType }} : undefined;
                            window.mediaRecorderStats.mimeType = mimeType || "browser-default";
                            window.mediaRecorder = new MediaRecorder(stream, options);
                            window.mediaRecorder.ondataavailable = e => {{
                                if (e.data && e.data.size > 0) window.recorderChunks.push(e.data);
                            }};
                            window.mediaRecorder.onerror = e => {{
                                window.mediaRecorderError = e && e.error ? e.error.message : "mediarecorder-error";
                            }};
                            window.mediaRecorder.start(1000);
                            window.mediaRecorderStats.started = true;
                        }} catch (err) {{
                            window.mediaRecorderError = err && err.message ? err.message : String(err);
                            console.error("Capture stream blocked", err);
                        }}
                    }}
                }}''')

                rec_status = await target_frame.evaluate(
                    "() => ({started: !!(window.mediaRecorderStats && window.mediaRecorderStats.started), "
                    "error: window.mediaRecorderError || null})"
                )
                cdp_url: str | None = None
                if not rec_status.get("started"):
                    logger.warning(
                        f"[MediaRecorder] captureStream unavailable ({rec_status.get('error')}); "
                        "switching to CDP Screencast recorder."
                    )
                    was_cancelled, was_stuck, cdp_url = await record_with_cdp_screencast(
                        heavy_context=heavy_context,
                        heavy_page=heavy_page,
                        target_frame=target_frame,
                        main_selector=main_selector,
                        actual_record_seconds=actual_record_seconds,
                        max_record_seconds=max_record_seconds,
                        dom_video_duration=dom_video_duration,
                        cancel_event=cancel_event,
                        progress_callback=progress_callback,
                        phase_callback=phase_callback,
                        llm_manager=llm_manager,
                        duration_pad_s=_RECORD_DURATION_PAD_SECONDS,
                        checkpoint_dir=ckpt_dir,
                        checkpoint_manifest=ckpt_manifest,
                        base_recorded_s=base_recorded_s,
                        resume_offset_s=effective_resume_s,
                        segment_seconds=segment_seconds,
                        ttl_seconds=ttl_seconds,
                        checkpoint_callback=checkpoint_callback,
                    )
                else:
                    logger.debug(f"Recording ({actual_record_seconds or 'unlimited'}s) with human-like watchdog…")
                    was_cancelled, was_stuck = await watch_mediarecorder(
                        heavy_page=heavy_page,
                        target_frame=target_frame,
                        main_selector=main_selector,
                        actual_record_seconds=actual_record_seconds,
                        max_record_seconds=max_record_seconds,
                        dom_video_duration=dom_video_duration,
                        cancel_event=cancel_event,
                        progress_callback=progress_callback,
                        phase_callback=phase_callback,
                        llm_manager=llm_manager,
                        duration_pad_s=_RECORD_DURATION_PAD_SECONDS,
                        checkpoint_dir=ckpt_dir,
                        checkpoint_manifest=ckpt_manifest,
                        base_recorded_s=base_recorded_s,
                        resume_offset_s=effective_resume_s,
                        segment_seconds=segment_seconds,
                        ttl_seconds=ttl_seconds,
                        checkpoint_callback=checkpoint_callback,
                    )

                if was_cancelled:
                    logger.info("Recording cancelled by user request.")
                    if ckpt_dir is not None:
                        remove_checkpoint(ckpt_dir)
                    await heavy_context.close()
                    await browser.close()
                    raise asyncio.CancelledError("Job cancelled during recording")

                if was_stuck:
                    logger.warning(
                        "MediaRecorder aborted — recording was stuck or blank; failing download."
                    )
                    err_text = "Video failed to download: MediaRecorder output was stuck or blank."
                    _persist_incomplete_checkpoint("failed", err_text)
                    await heavy_context.close()
                    await browser.close()
                    raise RuntimeError(err_text)
                elif cdp_url:
                    temp_video_url = cdp_url
                    if ckpt_dir is not None:
                        remove_checkpoint(ckpt_dir)
                    logger.info(f"[Screencast] Recording saved — {cdp_url.split('/')[-1]}")
                else:
                    saved_segs = (
                        valid_recording_segments(ckpt_dir, ckpt_manifest.get("segments"))
                        if (ckpt_dir is not None and ckpt_manifest is not None)
                        else []
                    )
                    if saved_segs and ckpt_dir is not None and ckpt_manifest is not None:
                        ckpt_manifest["segments"] = saved_segs
                        merged_url = await asyncio.to_thread(
                            finalize_recording_segments, ckpt_dir, ckpt_manifest, storage
                        )
                        if not merged_url:
                            err_text = "MediaRecorder checkpoint segments could not be assembled."
                            _persist_incomplete_checkpoint("failed", err_text)
                            raise RuntimeError(err_text)
                        temp_video_url = merged_url
                        remove_checkpoint(ckpt_dir)
                        if progress_callback:
                            progress_callback(100)
                        logger.info(f"[Checkpoint] Assembled MediaRecorder recording — {merged_url.split('/')[-1]}")
                    else:
                        if ckpt_dir is not None:
                            remove_checkpoint(ckpt_dir)
                        mp4_path = await download_mediarecorder_to_mp4(
                            heavy_page, target_frame, storage, restart_after=False
                        )
                        if not mp4_path:
                            raise RuntimeError("MediaRecorder output was empty or corrupt; recording failed.")
                        temp_video_url = f"{_settings.base_url}/temp_storage/{os.path.basename(mp4_path)}"
                        if progress_callback:
                            progress_callback(100)
                        logger.info(f"Final recording URL: {temp_video_url}")

                await heavy_context.close()
                _heavy_persist_fn = None

            await browser.close()

    except asyncio.CancelledError:
        raise
    except Exception as e:
        if _heavy_persist_fn:
            _heavy_persist_fn("failed", str(e))
        raise Exception(f"Playwright pipeline failed: {e}")

    # Extract thumbnail from page HTML
    thumbnail_url = None
    if soup:
        og_img = soup.find("meta", property="og:image", content=True)
        if og_img:
            thumbnail_url = og_img["content"]
        if not thumbnail_url:
            video_tag = soup.find("video", poster=True)
            if video_tag:
                thumbnail_url = video_tag.get("poster")
    if not thumbnail_url:
        thumbnail_url = f"data:image/png;base64,{screenshot_b64[:100000]}"

    return html, screenshot_b64, network_video_urls, thumbnail_url, temp_video_url or ""
