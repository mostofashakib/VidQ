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
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")


@dataclass(frozen=True)
class MediaPlaylist:
    segments: list[str]
    encrypted: bool
    fragmented_mp4: bool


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


def best_variant_url(master_text: str, base_url: str) -> str | None:
    """Highest-bandwidth variant of a master playlist; None for a media playlist."""
    best: tuple[int, str] | None = None
    lines = [line.strip() for line in master_text.splitlines()]
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next((u for u in lines[i + 1:] if u and not u.startswith("#")), None)
        if not uri:
            continue
        match = _BANDWIDTH_RE.search(line)
        bandwidth = int(match.group(1)) if match else 0
        if best is None or bandwidth > best[0]:
            best = (bandwidth, urljoin(base_url, uri))
    return best[1] if best else None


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


async def find_disguised_segments(client: httpx.AsyncClient, manifest_url: str) -> list[str] | None:
    """
    Segment URLs of the best variant when its segments hide TS behind a decoy.
    None when the stream is ordinary (or unreadable here), so ffmpeg handles it.
    """
    try:
        text = (await _get(client, manifest_url)).decode(errors="replace")
        variant_url = best_variant_url(text, manifest_url)
        if variant_url:
            text = (await _get(client, variant_url)).decode(errors="replace")
        playlist = parse_media_playlist(text, variant_url or manifest_url)
        if playlist.encrypted or playlist.fragmented_mp4 or not playlist.segments:
            return None
        first = await _get(client, playlist.segments[0])
    except httpx.HTTPError as exc:
        logger.debug(f"HLS decoy check skipped ({exc}): {manifest_url[:100]}")
        return None

    payload = ts_payload(first)
    if payload is None or len(payload) == len(first):
        return None
    logger.info(
        f"HLS segments hide TS behind a {len(first) - len(payload)}-byte decoy "
        f"({len(playlist.segments)} segments): {manifest_url[:100]}"
    )
    return playlist.segments


async def _fetch_segment(client: httpx.AsyncClient, url: str) -> bytes:
    """One segment's transport stream, retrying transient network failures."""
    for attempt in range(1, _SEGMENT_ATTEMPTS + 1):
        try:
            data = await _get(client, url)
            break
        except httpx.TransportError:
            if attempt == _SEGMENT_ATTEMPTS:
                raise
            await asyncio.sleep(attempt)
    payload = ts_payload(data)
    if payload is None:
        raise ValueError(f"segment has no transport stream: {url[:100]}")
    return payload


async def download_segments(
    client: httpx.AsyncClient,
    segment_urls: list[str],
    out_path: str,
    progress_callback: Callable[[int], None] | None = None,
    concurrency: int = 8,
) -> None:
    """
    Write the unwrapped segments to `out_path` as one transport stream, in
    playlist order. Fetches `concurrency` segments at a time so memory stays
    bounded. Raises on any segment that cannot be fetched, since a gap would
    corrupt the video.
    """
    total = len(segment_urls)
    with open(out_path, "wb") as out:
        for start in range(0, total, concurrency):
            batch = segment_urls[start:start + concurrency]
            payloads = await asyncio.gather(*(_fetch_segment(client, url) for url in batch))
            for payload in payloads:
                out.write(payload)
            if progress_callback:
                progress_callback(int((start + len(batch)) / total * 100))
