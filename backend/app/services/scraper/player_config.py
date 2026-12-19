"""
Read a video player's stream URL straight from page HTML, without a browser.

Players such as JW Player, video.js, Clappr and Plyr take their source from an
inline script, e.g. `sources: [{file: "https://.../master.m3u8"}]`. Many video
hosts pack that script as eval(function(p,a,c,k,e,d){...}), which yt-dlp's
decoder unpacks. Article pages often hold no player of their own but embed a
host's player page in an iframe, so when the page has no sources its iframes
are read the same way, with the Referer a browser would send.

Other players fetch their source from an API when the page loads and only
request the stream once playback starts. The browser stage reads those small
fetch/XHR answers with `api_media_urls`, so the stream is known even when
playback never starts.

Every quoted URL in a script or API answer whose path ends in a media
extension counts as a source. Known ad URLs are dropped; the caller checks
lengths against the page.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from yt_dlp.utils import decode_packed_codes

from app.services.scraper.candidates import PageVideoFacts, extract_page_facts
from app.services.scraper.media import _is_ad_video_url, browser_referer
from app.services.url_safety import is_safe_url

logger = logging.getLogger("VideoScraper")

_MEDIA_SUFFIXES = (".m3u8", ".mp4", ".mpd", ".webm")
_QUOTED_RE = re.compile(r'"([^"<>]*)"|\'([^\'<>]*)\'')
_IFRAME_URL_RE = re.compile(r"""["']iframe_url["']\s*:\s*["']([^"'\s]+)["']""")
_CFG_KEYS_RE = re.compile(r"""\bkeys\s*:\s*\[([^\]]+)\]""")
_CFG_RTYPE_RE = re.compile(r"""\brtype\s*:\s*['"]([A-Za-z0-9_-]+)['"]""")
_CFG_BASE_RE = re.compile(r"""\bbase\s*:\s*['"]([^'"]+)['"]""")
_TOKEN_ITEM_RE = re.compile(r"""['"]([A-Za-z0-9_-]+)['"]""")
_PACKED_MARKER = "p,a,c,k,e,"
_MAX_FRAMES = 10
_MAX_GATEWAY_HOPS = 2
_API_RESOURCE_TYPES = frozenset({"fetch", "xhr"})
_API_CONTENT_TYPES = ("application/json", "text/plain", "text/json")
_MAX_REDIRECTS = 5
_FETCH_TIMEOUT_S = 15


@dataclass(frozen=True)
class PlayerStream:
    url: str
    player_page: str  # the page whose script named the stream; its URL is the Referer


@dataclass(frozen=True)
class PlayerPage:
    streams: list[PlayerStream]
    facts: PageVideoFacts  # what the page states about its video, to vet the streams

    @classmethod
    def empty(cls) -> "PlayerPage":
        return cls(streams=[], facts=PageVideoFacts(content_urls=(), duration=None, video_id=None))


def _scripts(html: str) -> list[str]:
    """Inline script bodies, with packed scripts unpacked."""
    bodies = []
    for script in BeautifulSoup(html, "html.parser").find_all("script", src=False):
        body = script.string or script.get_text() or ""
        if _PACKED_MARKER in body:
            try:
                body = decode_packed_codes(body)
            except (AttributeError, ValueError, IndexError) as exc:
                logger.debug(f"Packed script could not be decoded: {exc}")
        bodies.append(body)
    return bodies


def _is_media_path(url: str) -> bool:
    return urlparse(url).path.rstrip("/").lower().endswith(_MEDIA_SUFFIXES)


_TRACKING_KEY_RE = re.compile(
    r"(?:event_reporting|tracking|stats|analytics|pixel|beacon)\w*\s*[:=]\s*$",
    re.I,
)


def _media_urls_in_text(text: str, base_url: str) -> list[str]:
    """Quoted media URLs in script or JSON text, absolute, without ads, tracking pixels, or repeats."""
    cleaned = text.replace("\\/", "/")
    found: dict[str, None] = {}
    for m in _QUOTED_RE.finditer(cleaned):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        if not raw or any(ch.isspace() for ch in raw):
            continue
        raw_clean = raw.strip().lower()
        if not raw_clean or raw_clean in _MEDIA_SUFFIXES or raw_clean.lstrip("/") in _MEDIA_SUFFIXES:
            continue
        prefix = cleaned[max(0, m.start() - 48) : m.start()]
        if _TRACKING_KEY_RE.search(prefix):
            continue
        url = urljoin(base_url, raw)
        if url.startswith("http") and _is_media_path(url) and not _is_ad_video_url(url):
            found.setdefault(url)
    return list(found)


def player_sources(html: str, page_url: str) -> list[str]:
    """Media URLs named in the page's scripts, absolute, in page order."""
    found: dict[str, None] = {}
    for body in _scripts(html):
        for url in _media_urls_in_text(body, page_url):
            found.setdefault(url)
    return list(found)


def is_api_answer(resource_type: str, content_type: str) -> bool:
    """A fetch/XHR response with JSON or text: what a player's source API returns."""
    return resource_type in _API_RESOURCE_TYPES and content_type.lower().startswith(_API_CONTENT_TYPES)


def api_media_urls(resource_type: str, content_type: str, body: str, url: str) -> list[str]:
    """Media URLs in a player's API answer, or [] for any other response."""
    return _media_urls_in_text(body, url) if is_api_answer(resource_type, content_type) else []


def _decode_base64_url(raw: str, base_url: str) -> str | None:
    """Decode a base64-encoded facade URL and return a safe HTTP(S) target, or None."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    padded = cleaned + "=" * (-len(cleaned) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded).decode("utf-8").strip()
            break
        except (binascii.Error, ValueError, UnicodeDecodeError):
            decoded = ""
    if not decoded or any(ch.isspace() for ch in decoded):
        return None
    resolved = urljoin(base_url, decoded)
    parsed = urlparse(resolved)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or _is_ad_video_url(resolved):
        return None
    return resolved


def _encoded_iframe_targets(html: str, page_url: str) -> list[str]:
    """Decode base64-encoded `iframe_url` mirror targets embedded in inline scripts."""
    targets: dict[str, None] = {}
    for body in _scripts(html):
        for raw in _IFRAME_URL_RE.findall(body):
            resolved = _decode_base64_url(raw, page_url)
            if resolved:
                targets.setdefault(resolved)
    return list(targets)


def _extract_gateway_redirect(html: str, page_url: str) -> str | None:
    """
    Resolve a reversed `data-*` token gateway (`window.cfg = {base, rtype, keys}`).

    Gateways assemble the target query parameter by concatenating selected `data-*`
    attributes from a stream container element and reversing the combined string.
    """
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", src=False):
        body = script.string or script.get_text() or ""
        keys_match = _CFG_KEYS_RE.search(body)
        rtype_match = _CFG_RTYPE_RE.search(body)
        if not keys_match or not rtype_match:
            continue
        keys = _TOKEN_ITEM_RE.findall(keys_match.group(1))
        if not keys:
            continue
        rtype = rtype_match.group(1)
        base_match = _CFG_BASE_RE.search(body)
        base = urljoin(page_url, base_match.group(1)) if base_match else page_url.split("?", 1)[0]
        for tag in soup.find_all(True):
            parts = [tag.get(k) for k in keys]
            if all(isinstance(p, str) and p for p in parts):
                token = "".join(parts)[::-1]
                return urljoin(base, f"?{rtype}r={token}")
    return None


_DEFERRED_JSON_ATTRS = frozenset({
    "data-servers", "data-mirrors", "data-embeds", "data-players", "data-sources",
})
_DEFERRED_URL_ATTRS = frozenset({
    "data-embed", "data-iframe", "data-player", "data-player-url",
})


def _extract_urls_from_json(node, page_url: str, targets: dict[str, None], depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(node, list):
        for item in node:
            _extract_urls_from_json(item, page_url, targets, depth + 1)
    elif isinstance(node, dict):
        kind = str(node.get("t") or node.get("type") or "").strip().lower()
        if not kind or kind in ("iframe", "embed"):
            for key in ("u", "url", "src", "embed"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    resolved = urljoin(page_url, val.strip())
                    if resolved.startswith("http") and not _is_ad_video_url(resolved):
                        targets.setdefault(resolved)
        for val in node.values():
            if isinstance(val, (list, dict)):
                _extract_urls_from_json(val, page_url, targets, depth + 1)


def _deferred_frame_targets(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Extract mirror/embed URLs stored in lazy `data-*` JSON lists or embed attributes."""
    targets: dict[str, None] = {}
    for tag in soup.find_all(True):
        attrs = getattr(tag, "attrs", None) or {}
        for attr, raw in attrs.items():
            if not isinstance(raw, str) or not raw.strip():
                continue
            attr_l = attr.lower()
            val = raw.strip()
            if attr_l in _DEFERRED_JSON_ATTRS or (attr_l.startswith("data-") and val.startswith(("[", "{"))):
                try:
                    parsed = json.loads(val)
                except ValueError:
                    continue
                _extract_urls_from_json(parsed, page_url, targets)
            elif attr_l in _DEFERRED_URL_ATTRS:
                resolved = urljoin(page_url, val)
                if resolved.startswith("http") and not _is_ad_video_url(resolved):
                    targets.setdefault(resolved)
    return list(targets)


def player_frames(html: str, page_url: str) -> list[str]:
    """Absolute iframe sources and encoded facade targets that could hold a player."""
    soup = BeautifulSoup(html, "html.parser")
    frames: dict[str, None] = {}
    for iframe in soup.find_all("iframe"):
        src = urljoin(page_url, (iframe.get("src") or iframe.get("data-src") or "").strip())
        if src.startswith("http") and not _is_ad_video_url(src):
            frames.setdefault(src)
    for target in _deferred_frame_targets(soup, page_url):
        frames.setdefault(target)
    for target in _encoded_iframe_targets(html, page_url):
        frames.setdefault(target)
    return list(frames)


async def fetch_page(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> httpx.Response | None:
    """
    The final response for url, checking every redirect hop against private
    networks. None when a hop is unsafe or there are too many redirects.
    """
    for _ in range(_MAX_REDIRECTS + 1):
        if not is_safe_url(url):
            logger.warning(f"Page fetch refused unsafe URL: {url[:100]}")
            return None
        response = await client.get(url, headers=headers, follow_redirects=False)
        if not response.is_redirect:
            return response
        url = urljoin(url, response.headers["location"])
    return None


async def _get_html(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> tuple[str, str] | None:
    """(final URL, HTML) of a page; None on failure."""
    response = await fetch_page(client, url, headers)
    if response is None or response.status_code != 200 or "html" not in response.headers.get("content-type", ""):
        return None
    return str(response.url), response.text


async def _fetch_resolved_frame(
    client: httpx.AsyncClient,
    frame_url: str,
    referer_url: str,
    user_agent: str,
) -> tuple[str, str] | None:
    """Fetch a player frame, unwrapping intermediate click-gateway hops safely."""
    current_url = frame_url
    referer = browser_referer(referer_url, current_url)
    seen: set[str] = set()
    for _ in range(_MAX_GATEWAY_HOPS + 1):
        if current_url in seen:
            return None
        seen.add(current_url)
        fetched = await _get_html(client, current_url, {"User-Agent": user_agent, "Referer": referer})
        if not fetched:
            return None
        final_url, html = fetched
        next_url = _extract_gateway_redirect(html, final_url)
        if not next_url:
            return final_url, html
        referer = final_url
        current_url = next_url
    return None


async def find_player_streams(
    page_url: str,
    user_agent: str,
    client: httpx.AsyncClient | None = None,
) -> PlayerPage:
    """Streams named by the page's player config, or by its embedded players'."""
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=_FETCH_TIMEOUT_S)
    try:
        page = await _get_html(client, page_url, {"User-Agent": user_agent})
        if page is None:
            return PlayerPage.empty()
        final_url, html = page
        facts = extract_page_facts(BeautifulSoup(html, "html.parser"), final_url)
        streams = [PlayerStream(url=u, player_page=final_url) for u in player_sources(html, final_url)]
        if not streams:
            for frame_url in player_frames(html, final_url)[:_MAX_FRAMES]:
                try:
                    frame = await _fetch_resolved_frame(client, frame_url, final_url, user_agent)
                except httpx.HTTPError as exc:
                    logger.debug(f"Skipping unreachable player frame {frame_url[:80]}: {exc}")
                    continue
                if frame:
                    frame_final, frame_html = frame
                    streams += [PlayerStream(url=u, player_page=frame_final)
                                for u in player_sources(frame_html, frame_final)]
        return PlayerPage(streams=streams, facts=facts)
    except httpx.HTTPError as exc:
        logger.info(f"Player config fetch failed for {page_url[:100]}: {exc}")
        return PlayerPage.empty()
    finally:
        if owns_client:
            await client.aclose()
