"""
HLS streams whose MPEG-TS segments hide behind a decoy header.

Some hosts store each segment on an image CDN: a tiny PNG followed by the
real transport stream. Browsers play them because hls.js scans for the TS
sync byte. ffmpeg refuses the segment's extension and, with that check off,
probes the PNG and finds no streams. This module finds such streams and
downloads their segments with the decoy stripped, ready for an ffmpeg remux.
"""
import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

logger = logging.getLogger("VideoScraper")

_TS_PACKET = 188
_TS_SYNC = 0x47
_SYNC_PACKETS = 3  # consecutive sync bytes that prove a TS stream starts here
_MAX_DECOY_BYTES = 64 * 1024
_SEGMENT_ATTEMPTS = 3
_RETRYABLE_STATUS_CODES = frozenset({403, 408, 429, 500, 502, 503, 504})
_SPARSE_GAP_MAX_RATIO = 0.15
_MAX_CONSECUTIVE_SKIPS = 8
_MAX_PROBED_SEGMENTS = 3
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")


@dataclass(frozen=True)
class MediaPlaylist:
    segments: list[str]
    encrypted: bool
    fragmented_mp4: bool


class DisguisedStream(list[str]):
    """Primary disguised segment URL list carrying sibling fallback variant lists."""

    def __init__(self, primary: list[str], fallbacks: list[list[str]] | None = None) -> None:
        super().__init__(primary)
        self.fallbacks: list[list[str]] = fallbacks or []


def ts_payload(data: bytes) -> bytes | None:
    """The transport stream inside `data`, minus any decoy prefix; None if there is none."""
    limit = min(len(data), _MAX_DECOY_BYTES)
    for offset in range(limit):
        if data[offset] != _TS_SYNC:
            continue
        sync_offsets = range(offset, offset + _SYNC_PACKETS * _TS_PACKET, _TS_PACKET)
        if all(i < len(data) and data[i] == _TS_SYNC for i in sync_offsets):
            return data[offset:]
    return None


def ranked_variant_urls(master_text: str, base_url: str) -> list[str]:
    """Variant URLs of a master playlist, ordered highest bandwidth first."""
    ranked: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    lines = [line.strip() for line in master_text.splitlines()]
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((u for u in lines[i + 1:] if u and not u.startswith("#")), None)
        if not uri:
            continue
        resolved = urljoin(base_url, uri)
        if resolved in seen:
            continue
        seen.add(resolved)
        match = _BANDWIDTH_RE.search(line)
        bandwidth = int(match.group(1)) if match else 0
        ranked.append((bandwidth, -i, resolved))
    ranked.sort(reverse=True)
    return [url for _, _, url in ranked]


def best_variant_url(master_text: str, base_url: str) -> str | None:
    """Highest-bandwidth variant of a master playlist; None for a media playlist."""
    ranked = ranked_variant_urls(master_text, base_url)
    return ranked[0] if ranked else None


def parse_media_playlist(text: str, base_url: str) -> MediaPlaylist:
    segments: list[str] = []
    encrypted = False
    fragmented_mp4 = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY") and "METHOD=NONE" not in line:
            encrypted = True
        elif line.startswith("#EXT-X-MAP"):
            fragmented_mp4 = True
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))
    return MediaPlaylist(segments, encrypted, fragmented_mp4)


async def _get(client: httpx.AsyncClient, url: str) -> bytes:
    response = await client.get(url)
    response.raise_for_status()
    return response.content


async def _probe_disguised_playlist(
    client: httpx.AsyncClient,
    segments: list[str],
) -> bool:
    """Return True if the first reachable sample segment hides TS behind a decoy prefix."""
    for seg_url in segments[:_MAX_PROBED_SEGMENTS]:
        try:
            sample = await _get(client, seg_url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in _RETRYABLE_STATUS_CODES or exc.response.status_code == 404:
                continue
            return False
        except httpx.TransportError:
            return False
        payload = ts_payload(sample)
        return payload is not None and len(payload) != len(sample)
    return False


async def find_disguised_segment_variants(
    client: httpx.AsyncClient,
    manifest_url: str,
) -> list[list[str]] | None:
    """
    Segment lists (primary highest-bandwidth variant first, plus fallback variants)
    when HLS segments hide TS behind a decoy prefix. Returns None for ordinary or
    unreadable streams so ffmpeg handles them directly.
    """
    try:
        text = (await _get(client, manifest_url)).decode(errors="replace")
        variants = ranked_variant_urls(text, manifest_url)
        candidate_playlists: list[MediaPlaylist] = []
        if variants:
            primary_text = (await _get(client, variants[0])).decode(errors="replace")
            primary_pl = parse_media_playlist(primary_text, variants[0])
            if primary_pl.encrypted or primary_pl.fragmented_mp4 or not primary_pl.segments:
                return None
            candidate_playlists.append(primary_pl)
            for variant_url in variants[1:]:
                try:
                    v_text = (await _get(client, variant_url)).decode(errors="replace")
                except httpx.HTTPError:
                    continue
                pl = parse_media_playlist(v_text, variant_url)
                if not pl.encrypted and not pl.fragmented_mp4 and len(pl.segments) == len(primary_pl.segments):
                    candidate_playlists.append(pl)
        else:
            pl = parse_media_playlist(text, manifest_url)
            if pl.encrypted or pl.fragmented_mp4 or not pl.segments:
                return None
            candidate_playlists.append(pl)

        if not await _probe_disguised_playlist(client, candidate_playlists[0].segments):
            return None
        disguised_variants = [pl.segments for pl in candidate_playlists]
    except httpx.HTTPError as exc:
        logger.debug(f"HLS decoy check skipped ({exc}): {manifest_url[:100]}")
        return None

    logger.info(
        f"HLS segments hide TS behind a decoy ({len(disguised_variants[0])} segments, "
        f"{len(disguised_variants)} variant(s)): {manifest_url[:100]}"
    )
    return disguised_variants


async def find_disguised_segments(client: httpx.AsyncClient, manifest_url: str) -> list[str] | None:
    """
    Segment URLs of the best variant when its segments hide TS behind a decoy,
    with sibling fallback variants attached on `DisguisedStream.fallbacks`.
    None when the stream is ordinary (or unreadable here), so ffmpeg handles it.
    """
    variants = await find_disguised_segment_variants(client, manifest_url)
    if not variants:
        return None
    return DisguisedStream(variants[0], variants[1:])


async def _fetch_single_url(client: httpx.AsyncClient, url: str) -> bytes:
    """One segment URL's transport stream, retrying transient network and edge-token errors."""
    for attempt in range(1, _SEGMENT_ATTEMPTS + 1):
        try:
            data = await _get(client, url)
            break
        except httpx.TransportError:
            if attempt == _SEGMENT_ATTEMPTS:
                raise
            await asyncio.sleep(0.5 * attempt)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in _RETRYABLE_STATUS_CODES or attempt == _SEGMENT_ATTEMPTS:
                raise
            await asyncio.sleep(0.4 * attempt)
    payload = ts_payload(data)
    if payload is None:
        raise ValueError(f"segment has no transport stream: {url[:100]}")
    return payload


async def _fetch_segment_with_fallbacks(
    client: httpx.AsyncClient,
    candidate_urls: list[str],
) -> bytes:
    """Fetch a segment trying primary then fallback variant URLs in order."""
    last_exc: Exception | None = None
    seen: set[str] = set()
    for url in candidate_urls:
        if url in seen:
            continue
        seen.add(url)
        try:
            return await _fetch_single_url(client, url)
        except (httpx.HTTPError, ValueError) as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


async def download_segments(
    client: httpx.AsyncClient,
    segment_urls: list[str],
    out_path: str,
    progress_callback: Callable[[int], None] | None = None,
    concurrency: int = 8,
    fallback_variants: list[list[str]] | None = None,
    allow_sparse_gaps: bool = False,
) -> None:
    """
    Write the unwrapped segments to `out_path` as one transport stream, in
    playlist order. Fetches `concurrency` segments at a time so memory stays
    bounded. Falls back to sibling variant URLs when a segment fails on primary.
    """
    total = len(segment_urls)
    fallbacks = fallback_variants or []
    max_skips = max(1, int(total * _SPARSE_GAP_MAX_RATIO)) if (allow_sparse_gaps and total >= 20) else 0
    skipped = 0
    consecutive_skips = 0
    written = 0

    with open(out_path, "wb") as out:
        for start in range(0, total, concurrency):
            end = min(total, start + concurrency)
            batch_candidates = [
                [segment_urls[i], *(var[i] for var in fallbacks if i < len(var))]
                for i in range(start, end)
            ]
            if max_skips > 0:
                results = await asyncio.gather(
                    *(_fetch_segment_with_fallbacks(client, urls) for urls in batch_candidates),
                    return_exceptions=True,
                )
                for idx_offset, res in enumerate(results):
                    if isinstance(res, BaseException):
                        skipped += 1
                        consecutive_skips += 1
                        logger.warning(f"Skipping unavailable HLS segment {start + idx_offset}: {res}")
                        if skipped > max_skips or consecutive_skips > _MAX_CONSECUTIVE_SKIPS:
                            raise res
                    else:
                        out.write(res)
                        written += 1
                        consecutive_skips = 0
            else:
                payloads = await asyncio.gather(
                    *(_fetch_segment_with_fallbacks(client, urls) for urls in batch_candidates)
                )
                for payload in payloads:
                    out.write(payload)
                    written += 1
            if progress_callback:
                progress_callback(int(end / total * 100))

    if written == 0:
        raise RuntimeError("No HLS segments could be downloaded")
