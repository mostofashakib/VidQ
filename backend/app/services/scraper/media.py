import asyncio
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from urllib.parse import urlparse, urljoin

import httpx
import imageio_ffmpeg
from bs4 import BeautifulSoup

from app.config import get_settings
from app.services.file_security import (
    inspect_header_bytes,
    inspect_http_headers,
    remove_unsafe_file,
    scan_file_for_threats,
)
from app.services.scraper.hls_segments import DisguisedStream, download_segments, find_disguised_segments
from app.services.video_utils import ensure_min_quality

logger = logging.getLogger("VideoScraper")

_settings = get_settings()

# Pre-rolls and outstream ads run up to a minute.
AD_MAX_SECONDS = 60
# yt-dlp extractors that guess at a page's first <video> tag, which is often an ad.
_YTDLP_GENERIC_EXTRACTORS = frozenset({"Generic", "HTML5MediaEmbed"})

_AD_DOMAINS = frozenset([
    'tsyndicate.com', 'svacdn.tsyndicate.com', 'saawsedge.com', 'sacdnssedge.com', 'strpst.com', 'whitetrafsa.com',
    'mmcdn.com', 'bkcdn.net', 'bxcdn.net', 'justservingfiles.net', 'routr.link', 'tybacogytygogi.com', 'twinrdengine.com', 'adtng.com', 'setcache.com',
    'doubleclick.net', 'googlesyndication.com',
    'adnxs.com', 'advertising.com', 'adsrvr.org',
    'adcolony.com', 'inmobi.com', 'rubiconproject.com',
    'pubmatic.com', 'openx.net', 'triplelift.com',
    'moatads.com', 'scorecardresearch.com',
    'exosrv.com', 'exoclick.com', 'trafficjunky.net', 'juicyads.com',
])
# Matches ad-size dimension patterns in URL paths: 440x250, 320x240, 160x90, etc.
_AD_SIZE_RE = re.compile(r'\b\d{2,3}x\d{2,3}\b')
_AD_FRAME_RE = re.compile(
    r'(?:^|[/.])(?:creative|ad|ads|adserver|banner|popunder|exo|exoclick|trafficjunky|juicyads)\b|/widgets?/|/sa-ext-vid/|/roomad/|/su\.php\b|[?&]ss=[^&]*in-?player|/(?:preroll|midroll|vast|vpaid)\b|campaignId=',
    re.I,
)


def _is_ad_video_url(url: str) -> bool:
    """Return True if url looks like an ad, promo, or related-video thumbnail URL."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or '').lower()
        if any(host == d or host.endswith('.' + d) for d in _AD_DOMAINS):
            return True
        if _AD_SIZE_RE.search(parsed.path):
            return True
    except Exception:
        pass
    return False


def is_ad_frame_url(url: str) -> bool:
    """Return True when an iframe URL matches an ad/widget/banner host or path."""
    if not url:
        return False
    return _is_ad_video_url(url) or bool(_AD_FRAME_RE.search(url))


_NON_VIDEO_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")


def is_ad_video_entry(
    frame_url: str,
    src: str,
    muted: bool = False,
    area: int = 0,
    width: int = 0,
    height: int = 0,
    container: str = "",
) -> bool:
    """Identify ad, banner, widget, poster-image, or preview <video> entries."""
    if (src and _is_ad_video_url(src)) or is_ad_frame_url(frame_url):
        return True
    if src:
        path = urlparse(src).path.lower()
        if (
            path.endswith(_NON_VIDEO_SUFFIXES)
            or "/preview" in path
            or "preview." in path
            or "teaser" in path
            or "/sa-ext-vid/" in path
            or "/roomad/" in path
        ):
            return True
    if container:
        low_c = container.lower()
        if any(w in low_c for w in ("thumb", "related", "preview", "teaser", "promo", "banner", "exo", "root--", "vast", "outstream", "preroll")):
            return True
        if set(re.findall(r"[a-z0-9]+", low_c)) & {"ad", "ads", "advert", "advertisement", "sponsor"}:
            return True
    if muted and width > 0 and height > 0 and area < 120_000 and (width <= 360 or height <= 280):
        return True
    return False


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def browser_referer(page_url: str, media_url: str) -> str:
    """
    The Referer Chrome sends from page_url when it loads media_url, under its
    default policy (strict-origin-when-cross-origin): the page without its
    fragment on the same origin, only the page's origin across origins, and
    nothing from https to http. Media hosts that check Referer expect exactly
    this, and some refuse a full page URL from another origin.
    """
    if page_url.startswith("https:") and media_url.startswith("http:"):
        return ""
    if _origin(page_url) == _origin(media_url):
        return page_url.split("#")[0]
    return _origin(page_url) + "/"


async def _is_forbidden(url: str, request, referer: str) -> bool:
    """
    Probe url through the browser context's request API (`context.request`).
    It carries the session's cookies, so media behind the same Cloudflare
    clearance as the page is not misreported as forbidden.
    """
    if not url or url.startswith("blob:"):
        return True
    try:
        resp = await request.head(url, headers={"Referer": referer}, timeout=5000)
        return resp.status in (401, 403, 404)
    except Exception:
        return False


def _ffmpeg_cookies(cookies: list[dict]) -> str:
    """Render browser cookies as ffmpeg's newline-separated Set-Cookie lines."""
    return "\n".join(
        f"{c['name']}={c['value']}; path={c['path']}; domain={c['domain']};"
        for c in cookies
    )


async def _get_main_playing_video_url(page) -> tuple[str, str] | None:
    """
    Return (HTTP URL, frame URL) of the largest non-ad video element across
    the main frame and all child iframes. Prefers currentSrc over src.
    """
    _js = '''() => {
        const videos = Array.from(document.querySelectorAll('video'));
        if (!videos.length) return null;
        const ranked = videos
            .map(v => ({
                url: v.currentSrc || v.getAttribute('src') || '',
                area: Math.round((v.offsetWidth || 0) * (v.offsetHeight || 0)),
            }))
            .filter(item => item.url && !item.url.startsWith('blob:') && item.url.startsWith('http'));
        if (!ranked.length) return null;
        ranked.sort((a, b) => b.area - a.area);
        return ranked;
    }'''
    best: tuple[str, str, int] | None = None
    for target in [page, *page.frames[1:]]:
        try:
            raw = await target.evaluate(_js)
        except Exception:
            continue
        if not raw:
            continue
        items = [raw] if isinstance(raw, (str, dict)) else raw
        for item in items:
            if isinstance(item, str):
                cand_url, area = item, 0
            elif isinstance(item, dict):
                cand_url, area = item.get("url") or "", int(item.get("area") or 0)
            else:
                continue
            if not cand_url or _is_ad_video_url(cand_url):
                continue
            if best is None or area > best[2]:
                best = (cand_url, target.url, area)
            break
    if best:
        logger.info(f"Main video DOM currentSrc: {best[0][:100]}")
        return best[0], best[1]
    return None


_DIRECT_VIDEO_EXTENSIONS = frozenset([".mp4", ".m3u8", ".webm", ".mov", ".flv", ".avi", ".mkv"])
_DIRECT_VIDEO_CONTENT_TYPES = frozenset(["video/mp4", "video/webm", "video/ogg", "application/x-mpegurl",
                                          "application/vnd.apple.mpegurl", "video/x-flv", "video/quicktime"])


async def _detect_direct_video_embed(url: str, user_agent: str) -> tuple[str, str] | None:
    """
    Determine if the URL is a directly downloadable video (returns (url, ""))
    or a minimal embed page wrapping a video (returns (video_src, html)).
    Returns None for full web pages that need Playwright.
    """
    headers = {"User-Agent": user_agent}

    # Fast path: URL path ends with a known video extension — no HTTP needed
    path = urlparse(url).path.lower()
    if any(path.endswith(ext) for ext in _DIRECT_VIDEO_EXTENSIONS):
        logger.info(f"Direct video URL detected by extension: {url[:100]}")
        return url, ""

    # Cheap HEAD request to check Content-Type before downloading the body
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            head = await client.head(url, headers=headers)
            content_type = head.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type in _DIRECT_VIDEO_CONTENT_TYPES:
                logger.info(f"Direct video URL detected by Content-Type ({content_type}): {url[:100]}")
                return url, ""
            if head.status_code != 200 or "text/html" not in content_type:
                return None
    except Exception:
        return None

    # Full GET only for HTML pages — check if it's a minimal video embed
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return None
            html = resp.text
    except Exception:
        return None

    soup = BeautifulSoup(html, "html.parser")
    body = soup.body
    if not body:
        return None

    videos = body.find_all("video")
    if not videos:
        return None

    # Extract the first usable direct HTTP video URL
    video_url: str | None = None
    for video in videos:
        src = video.get("src") or ""
        if src and not src.startswith("blob:"):
            if src.startswith("/"):
                src = urljoin(url, src)
            if src.startswith("http"):
                video_url = src
                break
        source = video.find("source")
        if source:
            src = source.get("src") or ""
            if src:
                if src.startswith("/"):
                    src = urljoin(url, src)
                if src.startswith("http") and not src.startswith("blob:"):
                    video_url = src
                    break

    if not video_url:
        return None

    # Reject pages with substantial surrounding content
    for tag in body.find_all(["script", "style", "noscript"]):
        tag.decompose()
    block_tags = body.find_all(["p", "article", "section", "nav", "header", "footer", "aside",
                                 "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table"])
    if len(block_tags) > 3:
        return None
    if len(body.get_text(separator=" ", strip=True)) > 500:
        return None

    logger.info(f"Embedded video page detected, src: {video_url[:100]}")
    return video_url, html


_YTDLP_PCT_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


def _parse_ffmpeg_time_s(value: str) -> float | None:
    """Parse ffmpeg `out_time=` (`HH:MM:SS.xx`) into seconds."""
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None


def _ytdlp_exe() -> list[str]:
    """Invoke yt-dlp from the active Python environment regardless of PATH."""
    return [sys.executable, "-m", "yt_dlp"]


def _cleanup_partial_download(out_path: str) -> None:
    """Remove abandoned output or `.part` files when a download fails or times out."""
    for candidate in (out_path, f"{out_path}.part", f"{out_path}.ytdl"):
        if os.path.exists(candidate):
            try:
                os.remove(candidate)
            except OSError:
                pass


def _partial_output_bytes(out_path: str) -> int:
    total = 0
    for candidate in (out_path, f"{out_path}.part"):
        try:
            if os.path.exists(candidate):
                total += os.path.getsize(candidate)
        except OSError:
            pass
    return total


async def _wait_with_activity_timeout(
    proc: Any,
    run_coro: Any,
    out_path: str,
    last_activity: list[float],
    min_timeout_s: float,
    stall_timeout_s: float = 120.0,
) -> bool:
    """Wait for download task, extending deadline while bytes or progress actively stream."""
    task = asyncio.create_task(run_coro)
    start_ts = time.monotonic()
    last_size = _partial_output_bytes(out_path)
    hard_cap_s = max(float(min_timeout_s), 21600.0)
    next_wait = float(min_timeout_s)
    try:
        while not task.done():
            async def _step():
                return await asyncio.shield(task)

            try:
                await asyncio.wait_for(_step(), timeout=next_wait)
                return True
            except asyncio.TimeoutError:
                now = time.monotonic()
                cur_size = _partial_output_bytes(out_path)
                if cur_size > last_size:
                    last_size = cur_size
                    last_activity[0] = now
                idle_s = now - last_activity[0]
                elapsed_s = now - start_ts
                has_real_progress = cur_size > 0 or (last_activity[0] - start_ts) > 1.0
                if has_real_progress and idle_s < stall_timeout_s and elapsed_s < hard_cap_s:
                    next_wait = min(30.0, stall_timeout_s)
                    continue
                proc.kill()
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                return False
        await task
        return True
    except asyncio.CancelledError:
        proc.kill()
        task.cancel()
        raise


def _finalize_downloaded_mp4(out_path: str, label: str) -> str | None:
    """Normalize quality, validate MP4 container, and return serving URL or None."""
    if not os.path.exists(out_path) or os.path.getsize(out_path) <= 10_000:
        return None
    final_path = ensure_min_quality(out_path)
    if not _validate_mp4(final_path):
        logger.warning(f"{label}: file failed MP4 validation — discarding")
        try:
            os.remove(final_path)
        except Exception:
            pass
        return None
    sec = scan_file_for_threats(final_path, expected_kind="media")
    if not sec.safe:
        remove_unsafe_file(final_path, sec)
        return None
    final_filename = os.path.basename(final_path)
    size_kb = os.path.getsize(final_path) // 1024
    logger.info(f"{label} succeeded: {size_kb}KB → {final_filename}")
    return f"{_settings.base_url}/temp_storage/{final_filename}"


async def _stream_ffmpeg_download(
    cmd: list[str],
    out_path: str,
    timeout_s: float,
    total_duration_s: float | None = None,
    progress_callback=None,
    label: str = "ffmpeg download",
) -> str | None:
    """Run ffmpeg download while streaming duration and percentage progress."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_chunks: list[bytes] = []
    duration_ref = [total_duration_s if total_duration_s and total_duration_s > 0 else None]
    last_time_s = [0.0]
    last_pct = [-1]
    last_activity = [time.monotonic()]

    def _emit_pct(pct: int) -> None:
        if progress_callback and pct != last_pct[0]:
            last_pct[0] = pct
            progress_callback(pct)

    def _emit_from_time() -> None:
        if duration_ref[0] and last_time_s[0] > 0:
            _emit_pct(min(99, max(0, int(last_time_s[0] / duration_ref[0] * 100))))

    async def _read_stderr() -> None:
        buf = ""
        while proc.stderr:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            last_activity[0] = time.monotonic()
            stderr_chunks.append(chunk)
            if duration_ref[0] is None:
                buf += chunk.decode(errors="replace")
                parsed = _parse_ffmpeg_duration(buf)
                if parsed and parsed > 0:
                    duration_ref[0] = parsed
                    _emit_from_time()
                buf = buf[-256:]

    async def _read_stdout() -> None:
        while proc.stdout:
            line = await proc.stdout.readline()
            if not line:
                break
            last_activity[0] = time.monotonic()
            line_str = line.decode(errors="replace").strip()
            if line_str.startswith("out_time="):
                current_s = _parse_ffmpeg_time_s(line_str[len("out_time="):])
                if current_s is not None:
                    last_time_s[0] = current_s
                    _emit_from_time()

    async def _run_and_wait() -> None:
        await asyncio.gather(_read_stdout(), _read_stderr())
        await proc.wait()

    if progress_callback:
        _emit_pct(0)
    completed = await _wait_with_activity_timeout(
        proc, _run_and_wait(), out_path, last_activity, min_timeout_s=timeout_s
    )
    if not completed:
        logger.warning(f"{label} timed out after stall ({timeout_s:.0f}s budget)")
        _cleanup_partial_download(out_path)
        return None

    if proc.returncode == 0:
        url = _finalize_downloaded_mp4(out_path, label)
        if url:
            _emit_pct(100)
            return url
    _cleanup_partial_download(out_path)
    err_tail = b"".join(stderr_chunks).decode(errors="replace")[-300:]
    logger.warning(f"{label} failed (rc={proc.returncode}): {err_tail}")
    return None


async def _stream_ytdlp_download(
    cmd: list[str],
    out_path: str,
    timeout_s: float,
    progress_callback=None,
    label: str = "yt-dlp download",
    quiet_unsupported: bool = False,
) -> str | None:
    """Run yt-dlp download with `--newline`, streaming percentage progress."""
    base_cmd = [*_ytdlp_exe(), *cmd[1:]] if cmd and cmd[0] == "yt-dlp" else list(cmd)
    hardening_flags = ["--no-exec", "--newline"]
    # Keep positional options before URL (cmd[-1]) cleanly
    if base_cmd and not base_cmd[-1].startswith("-"):
        full_cmd = [*base_cmd[:-1], *hardening_flags, base_cmd[-1]]
    else:
        full_cmd = [*base_cmd, *hardening_flags]
    proc = await asyncio.create_subprocess_exec(
        *full_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_chunks: list[bytes] = []
    last_pct = [-1]
    last_activity = [time.monotonic()]

    def _emit_pct(pct: int) -> None:
        if progress_callback and pct != last_pct[0]:
            last_pct[0] = pct
            progress_callback(pct)

    async def _read_stdout() -> None:
        while proc.stdout:
            line = await proc.stdout.readline()
            if not line:
                break
            last_activity[0] = time.monotonic()
            if progress_callback:
                m = _YTDLP_PCT_RE.search(line.decode(errors="replace"))
                if m:
                    _emit_pct(min(99, max(0, int(float(m.group(1))))))

    async def _read_stderr() -> None:
        while proc.stderr:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            last_activity[0] = time.monotonic()
            stderr_chunks.append(chunk)

    async def _run_and_wait() -> None:
        await asyncio.gather(_read_stdout(), _read_stderr())
        await proc.wait()

    if progress_callback:
        _emit_pct(0)
    completed = await _wait_with_activity_timeout(
        proc, _run_and_wait(), out_path, last_activity, min_timeout_s=timeout_s
    )
    if not completed:
        logger.warning(f"{label} timed out after stall ({timeout_s:.0f}s budget)")
        _cleanup_partial_download(out_path)
        return None

    if proc.returncode == 0:
        url = _finalize_downloaded_mp4(out_path, label)
        if url:
            _emit_pct(100)
            return url
    _cleanup_partial_download(out_path)
    stderr_text = b"".join(stderr_chunks).decode(errors="replace")
    if quiet_unsupported and ("Unsupported URL" in stderr_text or "Unable to extract" in stderr_text):
        logger.debug(f"yt-dlp: site not supported or no video found ({cmd[-1][:60]})")
    else:
        logger.warning(f"{label} failed (rc={proc.returncode}): {stderr_text[-300:]}")
    return None


async def _try_ytdlp_on_page(
    url: str,
    user_agent: str,
    referer: str | None = None,
    timeout_s: int = 90,
    total_duration_s: float | None = None,
    progress_callback=None,
) -> str | None:
    """Try yt-dlp directly on a web page URL and return a local temp URL."""
    timeout_s = int(_download_budget_s(timeout_s, total_duration_s))
    storage = _settings.temp_storage_dir
    os.makedirs(storage, exist_ok=True)
    out_path = os.path.join(storage, f"{uuid.uuid4().hex}.mp4")
    extractor_path = f"{out_path}.extractor"

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--user-agent", user_agent,
        "--add-header", f"Referer:{referer or url}",
        "--print-to-file", "after_move:%(extractor_key)s", extractor_path,
        "-o", out_path,
        url,
    ]
    logger.info(f"yt-dlp page extraction: {url[:100]}")
    try:
        served_url = await _stream_ytdlp_download(
            cmd,
            out_path,
            timeout_s=timeout_s,
            progress_callback=progress_callback,
            label="yt-dlp page extraction",
            quiet_unsupported=True,
        )
        if served_url and _is_generic_ad_clip(extractor_path, os.path.join(storage, served_url.rsplit("/", 1)[-1])):
            return None
        return served_url
    except Exception as e:
        logger.warning(f"yt-dlp page extraction error: {e}")
    finally:
        _remove_quietly(extractor_path)
    return None


def _is_generic_ad_clip(extractor_path: str, video_path: str) -> bool:
    """
    True (and the clip is deleted) when yt-dlp's generic extractor grabbed an
    ad-length clip. That extractor takes a page's first <video> tag, which on
    many sites is a banner ad while the real player sits in an iframe.
    """
    try:
        with open(extractor_path) as f:
            extractor_key = f.read().strip()
    except OSError:
        return False
    if extractor_key not in _YTDLP_GENERIC_EXTRACTORS:
        return False
    duration = _probe_file_duration(video_path)
    if duration is None or duration >= AD_MAX_SECONDS:
        return False
    logger.info(
        f"yt-dlp page extraction: rejecting {duration:.1f}s clip from the {extractor_key} "
        f"extractor as a likely ad — {os.path.basename(video_path)}"
    )
    _remove_quietly(video_path)
    return True


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


async def _download_http_direct(
    video_url: str,
    referer: str,
    user_agent: str,
    out_path: str,
    progress_callback=None,
) -> str | None:
    """Stream a direct non-manifest HTTP video file sequentially, resuming via Range on drops."""
    base_headers = {"Referer": referer}
    if user_agent:
        base_headers["User-Agent"] = user_agent
    part_path = f"{out_path}.part"
    downloaded = 0
    total_bytes = 0
    last_pct = -1
    if progress_callback:
        progress_callback(0)

    try:
        timeout = httpx.Timeout(connect=15.0, read=90.0, write=30.0, pool=15.0)
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            for attempt in range(4):
                headers = dict(base_headers)
                mode = "wb"
                if downloaded > 0:
                    headers["Range"] = f"bytes={downloaded}-"
                    mode = "ab"
                try:
                    async with client.stream("GET", video_url, headers=headers) as resp:
                        if resp.status_code >= 400:
                            break
                        ct = (resp.headers.get("content-type") or "").lower().split(";")[0].strip()
                        cd = resp.headers.get("content-disposition") or ""
                        hdr_scan = inspect_http_headers(str(resp.url), ct, cd)
                        if not hdr_scan.safe:
                            logger.warning(f"[Security] HTTP direct download blocked ({hdr_scan.reason})")
                            _cleanup_partial_download(out_path)
                            return None
                        if ct and not (ct.startswith("video/") or ct == "application/octet-stream"):
                            logger.debug(f"HTTP direct download skipped non-video content-type={ct!r}")
                            _cleanup_partial_download(out_path)
                            return None
                        if attempt == 0:
                            total_bytes = int(resp.headers.get("content-length") or 0)
                        elif resp.status_code == 200:
                            # Server ignored Range header; restart cleanly at 0
                            downloaded = 0
                            mode = "wb"
                        probe_buf = bytearray()
                        checked_header = downloaded > 0
                        with open(part_path, mode) as f:
                            async for chunk in resp.aiter_bytes(262_144):
                                if not checked_header:
                                    probe_buf.extend(chunk)
                                    if len(probe_buf) < 12:
                                        continue
                                    magic = inspect_header_bytes(bytes(probe_buf[:512]), allow_media_only=True)
                                    if not magic.safe:
                                        logger.warning(
                                            f"[Security] HTTP stream aborted on leading bytes: {magic.reason}"
                                        )
                                        _cleanup_partial_download(out_path)
                                        return None
                                    f.write(probe_buf)
                                    downloaded += len(probe_buf)
                                    probe_buf.clear()
                                    checked_header = True
                                else:
                                    f.write(chunk)
                                    downloaded += len(chunk)
                                if progress_callback and total_bytes > 0:
                                    pct = min(99, max(0, int(downloaded * 100 / total_bytes)))
                                    if pct != last_pct:
                                        last_pct = pct
                                        progress_callback(pct)
                            if not checked_header and probe_buf:
                                magic = inspect_header_bytes(bytes(probe_buf), allow_media_only=True)
                                if not magic.safe:
                                    logger.warning(f"[Security] HTTP stream rejected on final header check: {magic.reason}")
                                    _cleanup_partial_download(out_path)
                                    return None
                                f.write(probe_buf)
                                downloaded += len(probe_buf)
                    if total_bytes <= 0 or downloaded >= total_bytes:
                        break
                except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ConnectError) as net_exc:
                    if downloaded <= 0 or attempt == 3:
                        raise
                    logger.info(
                        f"HTTP direct download resumed after disconnect ({downloaded // 1024}KB): {net_exc}"
                    )
                    await asyncio.sleep(1.5)
        if not os.path.exists(part_path) or os.path.getsize(part_path) <= 10_000:
            _cleanup_partial_download(out_path)
            return None
        if total_bytes > 0 and downloaded < total_bytes:
            _cleanup_partial_download(out_path)
            return None
        os.replace(part_path, out_path)
        url = _finalize_downloaded_mp4(out_path, "HTTP direct download")
        if url and progress_callback:
            progress_callback(100)
        return url
    except Exception as exc:
        logger.debug(f"HTTP direct download failed: {exc}")
        _cleanup_partial_download(out_path)
        return None


async def _download_media_stream(
    video_url: str,
    referer: str,
    user_agent: str,
    *,
    budget_s: float,
    total_duration_s: float | None = None,
    cookies: str = "",
    progress_callback=None,
    try_http_before_ffmpeg: bool = False,
    ffmpeg_label: str = "ffmpeg download",
    ytdlp_label: str = "yt-dlp download",
    ytdlp_format: str = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
) -> str | None:
    """
    Unified media download pipeline:
      1. Unwrap decoy-prefixed HLS segments when `video_url` is a disguised playlist.
      2. Direct HTTP streaming for non-manifest files (up front when length is unknown, or as fallback).
      3. FFmpeg stream copy (`-c copy`) with consistent `-user_agent`, `-headers`, and `-cookies`.
      4. `yt-dlp` fallback for tokenized/auth-gated streams.
    """
    storage = _settings.temp_storage_dir
    os.makedirs(storage, exist_ok=True)

    v_lower = video_url.lower()
    r_path = urlparse(video_url).path.rstrip("/").lower()
    is_manifest = r_path.endswith((".m3u8", ".mpd")) or "m3u8" in v_lower
    if is_manifest:
        unwrapped_url, handled, manifest_unreachable = await _try_unwrapped_hls_download(
            video_url,
            referer,
            user_agent,
            budget_s,
            progress_callback=progress_callback,
            cookies=cookies,
        )
        if handled:
            return unwrapped_url
        if manifest_unreachable and total_duration_s is None:
            logger.warning(f"Manifest unreachable, capping fallback timeout: {video_url[:100]}")
            budget_s = min(budget_s, 30)

    if try_http_before_ffmpeg and not is_manifest:
        out_path = os.path.join(storage, f"{uuid.uuid4().hex}.mp4")
        direct_url = await _download_http_direct(
            video_url, referer, user_agent, out_path, progress_callback=progress_callback
        )
        if direct_url:
            return direct_url

    ffmpeg_exe = None
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass

    if ffmpeg_exe:
        out_path = os.path.join(storage, f"{uuid.uuid4().hex}.mp4")
        cmd = [
            ffmpeg_exe, "-y",
            *(["-user_agent", user_agent] if user_agent else []),
            "-headers", f"Referer: {referer}\r\n",
            *(["-cookies", cookies] if cookies else []),
            "-i", video_url,
            "-c", "copy",
            "-progress", "pipe:1",
            "-nostats",
            out_path,
        ]
        logger.info(f"{ffmpeg_label}: {video_url[:100]}")
        try:
            url = await _stream_ffmpeg_download(
                cmd,
                out_path,
                timeout_s=budget_s,
                total_duration_s=total_duration_s,
                progress_callback=progress_callback,
                label=ffmpeg_label,
            )
            if url:
                return url
        except Exception as e:
            logger.warning(f"{ffmpeg_label} error: {e}")

    if not try_http_before_ffmpeg and not is_manifest:
        out_path = os.path.join(storage, f"{uuid.uuid4().hex}.mp4")
        direct_url = await _download_http_direct(
            video_url, referer, user_agent, out_path, progress_callback=progress_callback
        )
        if direct_url:
            return direct_url

    out_path = os.path.join(storage, f"{uuid.uuid4().hex}.mp4")
    ytdlp_cmd = [
        "yt-dlp",
        "--no-playlist",
        "--merge-output-format", "mp4",
        "-f", ytdlp_format,
        *(["--user-agent", user_agent] if user_agent else []),
        "--add-header", f"Referer:{referer}",
        "-o", out_path,
        video_url,
    ]
    logger.info(f"{ytdlp_label}{' manifest' if (ytdlp_label == 'yt-dlp' and is_manifest) else ''}: {video_url[:100]}")
    try:
        return await _stream_ytdlp_download(
            ytdlp_cmd,
            out_path,
            timeout_s=budget_s,
            progress_callback=progress_callback,
            label=ytdlp_label,
        )
    except Exception as e:
        logger.warning(f"{ytdlp_label} error: {e}")
    return None


async def _download_embed_video(
    video_url: str,
    referer: str,
    user_agent: str = "",
    timeout_s: int = 300,
    progress_callback=None,
) -> str | None:
    """
    Download a direct embed video using ffmpeg (mp4/webm/m3u8) with HTTP stream & yt-dlp fallbacks.
    Each attempt gets timeout_s plus the video's length so paced CDNs are not cut off.
    Returns a localhost URL or None on failure.
    """
    length = await asyncio.to_thread(probe_remote_duration, video_url, referer, user_agent)
    budget_s = _download_budget_s(timeout_s, length)
    return await _download_media_stream(
        video_url,
        referer,
        user_agent,
        budget_s=budget_s,
        total_duration_s=length,
        progress_callback=progress_callback,
        try_http_before_ffmpeg=(length is None),
        ffmpeg_label="ffmpeg embed download",
        ytdlp_label="yt-dlp embed fallback",
    )


def _download_budget_s(base_s: float, total_duration_s: float | None) -> float:
    """
    Seconds allowed for a download. CDNs that pace delivery to the playback
    bitrate still send a playable stream at least in real time, so the video's
    duration is added on top of the base budget.
    """
    return base_s + (total_duration_s or 0)


async def _download_video_direct(
    video_url: str,
    referer: str,
    user_agent: str,
    timeout_s: int = 120,
    total_duration_s: float | None = None,
    progress_callback=None,
    cookies: str = "",
) -> str | None:
    """
    Download video_url. Tries disguised HLS / ffmpeg stream-copy first, then
    HTTP stream and yt-dlp fallbacks for tokenized or auth-gated URLs.
    """
    budget_s = _download_budget_s(timeout_s, total_duration_s)
    return await _download_media_stream(
        video_url,
        referer,
        user_agent,
        budget_s=budget_s,
        total_duration_s=total_duration_s,
        cookies=cookies,
        progress_callback=progress_callback,
        try_http_before_ffmpeg=False,
        ffmpeg_label="ffmpeg direct download",
        ytdlp_label="yt-dlp download",
    )


async def _try_unwrapped_hls_download(
    video_url: str,
    referer: str,
    user_agent: str,
    timeout_s: float,
    progress_callback=None,
    cookies: str = "",
) -> tuple[str | None, bool, bool]:
    """
    Attempt disguised-segment HLS download if `video_url` hides TS packets behind decoys.
    Returns (downloaded_url_or_None, disguised_stream_handled, manifest_unreachable).
    """
    headers = {"Referer": referer}
    if user_agent:
        headers["User-Agent"] = user_agent
    if cookies:
        headers["Cookie"] = cookies
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=20) as client:
        segment_urls = await find_disguised_segments(client, video_url)
        if segment_urls:
            dl_url = await _download_unwrapped_hls(
                client,
                segment_urls,
                timeout_s,
                progress_callback,
            )
            return dl_url, True, False
        try:
            await client.get(video_url, timeout=10)
        except (httpx.TimeoutException, httpx.ConnectError):
            return None, False, True
        except httpx.HTTPError:
            pass
        return None, False, False


async def _download_unwrapped_hls(
    client: httpx.AsyncClient,
    segment_urls: list[str],
    timeout_s: float,
    progress_callback=None,
) -> str | None:
    """Fetch decoy-wrapped HLS segments as one transport stream, then remux it to MP4."""
    storage = _settings.temp_storage_dir
    stem = uuid.uuid4().hex
    ts_path = os.path.join(storage, f"{stem}.ts")
    out_path = os.path.join(storage, f"{stem}.mp4")
    logger.info(f"Unwrapped HLS download: {len(segment_urls)} segments")
    fallbacks = segment_urls.fallbacks if isinstance(segment_urls, DisguisedStream) else None
    dl_coro = (
        download_segments(
            client,
            segment_urls,
            ts_path,
            progress_callback,
            fallback_variants=fallbacks,
            allow_sparse_gaps=True,
        )
        if isinstance(segment_urls, DisguisedStream)
        else download_segments(client, segment_urls, ts_path, progress_callback)
    )
    try:
        await asyncio.wait_for(dl_coro, timeout=timeout_s)
        cmd = [
            imageio_ffmpeg.get_ffmpeg_exe(), "-y",
            "-f", "mpegts",
            "-i", ts_path,
            "-c", "copy",
            "-progress", "pipe:1",
            "-nostats",
            out_path,
        ]
        return await _stream_ffmpeg_download(
            cmd, out_path, timeout_s=timeout_s, label="unwrapped HLS remux",
        )
    except asyncio.TimeoutError:
        logger.warning(f"Unwrapped HLS download timed out ({timeout_s:.0f}s)")
    except Exception as e:
        logger.warning(f"Unwrapped HLS download failed: {e}")
    finally:
        if os.path.exists(ts_path):
            os.remove(ts_path)
    return None


def _validate_video_file(
    path: str,
    label: str = "video",
    require_duration: bool = True,
) -> bool:
    """
    Return True if `path` is a valid media file with a real video stream.

    Uses `ffmpeg -i` stderr parsing — the same pattern used elsewhere in this
    file — to verify three conditions:
      1. File exists and is at least 50 KB (rules out empty/HTML error saves).
      2. A Video: stream line is present with non-zero dimensions.
      3. Duration is at least 1 second when required.

    MediaRecorder WebM blobs often omit container duration metadata even when
    they contain valid video frames. For those pre-conversion inputs, callers
    can set require_duration=False and rely on stream presence + ffmpeg
    conversion as the real validation step.
    """
    if not os.path.exists(path):
        logger.warning(f"Validation: {label} file not found: {path}")
        return False
    size = os.path.getsize(path)
    min_size = 1_000 if not require_duration else 50_000
    if size < min_size:
        logger.warning(
            f"Validation: {label} {os.path.basename(path)} is only {size} bytes — "
            "likely corrupt or empty"
        )
        return False
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-i", path],
            capture_output=True, text=True, timeout=15,
        )
        stderr = result.stderr
        if not re.search(r"Video:.*\d{2,5}x\d{2,5}", stderr):
            logger.warning(
                f"Validation: no video stream found in {label} {os.path.basename(path)}"
            )
            return False
        dur_match = re.search(r"Duration:\s+(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
        if not dur_match:
            if require_duration:
                logger.warning(
                    f"Validation: could not parse duration in {label} {os.path.basename(path)}"
                )
                return False
            logger.info(
                f"Validation: no duration metadata in {label} {os.path.basename(path)}; "
                "accepting because video stream is present."
            )
            return True
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration = h * 3600 + m * 60 + s
        if duration < 1.0:
            logger.warning(
                f"Validation: {label} {os.path.basename(path)} duration too short "
                f"({duration:.2f}s)"
            )
            return False
        logger.debug(
            f"Validation OK: {label} {os.path.basename(path)} "
            f"({duration:.1f}s, has video stream)"
        )
        return True
    except Exception as e:
        logger.warning(f"Validation error for {label} {os.path.basename(path)}: {e}")
        return False


def _validate_mp4(path: str) -> bool:
    return _validate_video_file(path, label="MP4")


def _parse_ffmpeg_duration(stderr: str) -> float | None:
    """Read the `Duration: HH:MM:SS.xx` line that `ffmpeg -i` prints."""
    match = re.search(r'Duration:\s+(\d+):(\d+):(\d+(?:\.\d+)?)', stderr)
    if not match:
        return None
    h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
    return h * 3600 + m * 60 + s


def _probe_file_duration(video_path: str) -> float | None:
    """Return video duration in seconds, or None if unable to probe."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-i", video_path],
            capture_output=True, text=True,
        )
        return _parse_ffmpeg_duration(result.stderr)
    except Exception:
        pass
    return None


_REMOTE_PROBE_TIMEOUT_S = 15


def probe_remote_duration(
    url: str,
    referer: str,
    user_agent: str = "",
    cookies: str = "",
) -> float | None:
    """
    Read a remote video's length from its header without downloading it
    (about a second). Sends the same Referer, user agent and cookies as the
    download would. Returns None when the length is unknown or unreachable.
    """
    cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-headers", f"Referer: {referer}\r\n"]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if cookies:
        cmd += ["-cookies", cookies]
    cmd += ["-i", url]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=_REMOTE_PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.info(f"Length probe timed out: {url[:100]}")
        return None
    return _parse_ffmpeg_duration(result.stderr)


def _convert_to_mp4(webm_path: str) -> str | None:
    """Convert WebM to MP4 via ffmpeg. Return final path, or None if invalid."""
    if not os.path.exists(webm_path):
        logger.warning(f"WebM conversion skipped: file not found: {webm_path}")
        return None
    if not _validate_video_file(
        webm_path,
        label="WebM recording",
        require_duration=False,
    ):
        logger.error(
            f"MediaRecorder WebM is invalid before conversion: "
            f"{os.path.basename(webm_path)}"
        )
        try:
            os.remove(webm_path)
        except Exception:
            pass
        return None
    in_scan = scan_file_for_threats(webm_path, expected_kind="media")
    if not in_scan.safe:
        remove_unsafe_file(webm_path, in_scan)
        return None
    mp4_path = webm_path.replace(".webm", ".mp4")
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        logger.info(f"Converting {os.path.basename(webm_path)} to MP4…")
        cmd = [
            ffmpeg_exe, "-y",
            "-i", webm_path,
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264",
            "-c:a", "aac",
            "-pix_fmt", "yuv420p",
            mp4_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"FFMPEG error: {result.stderr}")
            return None
        os.remove(webm_path)
        final_path = ensure_min_quality(mp4_path)
        if not _validate_mp4(final_path):
            logger.warning(f"Converted MP4 failed validation: {os.path.basename(final_path)}")
            return None
        out_scan = scan_file_for_threats(final_path, expected_kind="media")
        if not out_scan.safe:
            remove_unsafe_file(final_path, out_scan)
            return None
        logger.info(f"Converted to {os.path.basename(final_path)}")
        return final_path
    except Exception as e:
        logger.error(f"MP4 conversion failed: {e}")
        return None
