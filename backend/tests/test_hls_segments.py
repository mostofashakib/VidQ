"""Unit tests for HLS streams whose MPEG-TS segments hide behind a decoy header."""
import httpx
import pytest

from app.services.scraper.hls_segments import (
    best_variant_url,
    download_segments,
    find_disguised_segments,
    parse_media_playlist,
    ts_payload,
)

# A 1x1 PNG, the decoy some hosts put in front of each segment.
PNG_DECOY = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d4944415478"
)


def _ts_packets(count: int, fill: int) -> bytes:
    return b"".join(bytes([0x47]) + bytes([fill]) * 187 for _ in range(count))


MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=636727,RESOLUTION=852x480
index-f1.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2954957,RESOLUTION=1920x1080
index-f3.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1367188,RESOLUTION=1280x720
index-f2.m3u8
"""

MEDIA = """#EXTM3U
#EXT-X-TARGETDURATION:10
#EXTINF:10.000,
https://img.example/seg1.image?sig=a
#EXTINF:10.000,
seg2.ts
#EXT-X-ENDLIST
"""


# ── Segment payloads ─────────────────────────────────────────────────────────

def test_ts_payload_strips_a_png_decoy_in_front_of_the_transport_stream():
    ts = _ts_packets(4, 1)
    assert ts_payload(PNG_DECOY + ts) == ts


def test_ts_payload_keeps_a_plain_transport_stream_whole():
    ts = _ts_packets(4, 2)
    assert ts_payload(ts) == ts


def test_ts_payload_rejects_data_without_a_transport_stream():
    assert ts_payload(PNG_DECOY + b"\x00" * 2000) is None


# ── Playlists ────────────────────────────────────────────────────────────────

def test_best_variant_is_the_highest_bandwidth_resolved_against_the_master():
    url = best_variant_url(MASTER, "https://cdn.example/hls/42/master.m3u8")
    assert url == "https://cdn.example/hls/42/index-f3.m3u8"


def test_best_variant_is_none_for_a_media_playlist():
    assert best_variant_url(MEDIA, "https://cdn.example/hls/42/index.m3u8") is None


def test_media_playlist_lists_absolute_segment_urls():
    playlist = parse_media_playlist(MEDIA, "https://cdn.example/hls/42/index.m3u8")
    assert playlist.segments == [
        "https://img.example/seg1.image?sig=a",
        "https://cdn.example/hls/42/seg2.ts",
    ]
    assert playlist.encrypted is False
    assert playlist.fragmented_mp4 is False


def test_media_playlist_flags_encryption_and_fmp4():
    text = (
        '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:6,\nseg1.m4s\n"
    )
    playlist = parse_media_playlist(text, "https://cdn.example/a/index.m3u8")
    assert playlist.encrypted is True
    assert playlist.fragmented_mp4 is True


def test_media_playlist_treats_method_none_as_unencrypted():
    text = "#EXTM3U\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:6,\nseg1.ts\n"
    assert parse_media_playlist(text, "https://cdn.example/a/i.m3u8").encrypted is False


# ── Network ──────────────────────────────────────────────────────────────────

def _client(routes: dict[str, bytes]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_finds_disguised_segments_through_the_master_playlist():
    routes = {
        "https://cdn.example/hls/42/master.m3u8": MASTER.encode(),
        "https://cdn.example/hls/42/index-f3.m3u8": MEDIA.encode(),
        "https://img.example/seg1.image?sig=a": PNG_DECOY + _ts_packets(4, 1),
    }
    async with _client(routes) as client:
        segments = await find_disguised_segments(client, "https://cdn.example/hls/42/master.m3u8")
    assert segments == [
        "https://img.example/seg1.image?sig=a",
        "https://cdn.example/hls/42/seg2.ts",
    ]


@pytest.mark.asyncio
async def test_plain_ts_segments_are_not_disguised():
    routes = {
        "https://cdn.example/hls/42/index-f3.m3u8": MEDIA.encode(),
        "https://img.example/seg1.image?sig=a": _ts_packets(4, 1),
    }
    async with _client(routes) as client:
        assert await find_disguised_segments(client, "https://cdn.example/hls/42/index-f3.m3u8") is None


@pytest.mark.asyncio
async def test_encrypted_playlists_are_left_to_ffmpeg():
    text = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:6,\nhttps://img.example/s1\n'
    routes = {
        "https://cdn.example/i.m3u8": text.encode(),
        "https://img.example/s1": PNG_DECOY + _ts_packets(4, 1),
    }
    async with _client(routes) as client:
        assert await find_disguised_segments(client, "https://cdn.example/i.m3u8") is None


@pytest.mark.asyncio
async def test_unreachable_manifest_is_not_disguised():
    async with _client({}) as client:
        assert await find_disguised_segments(client, "https://cdn.example/missing.m3u8") is None


@pytest.mark.asyncio
async def test_download_segments_writes_unwrapped_ts_in_playlist_order(tmp_path):
    urls = [f"https://img.example/s{i}" for i in range(5)]
    routes = {url: PNG_DECOY + _ts_packets(3, i) for i, url in enumerate(urls)}
    progress = []
    out = tmp_path / "out.ts"

    async with _client(routes) as client:
        await download_segments(client, urls, str(out), progress.append, concurrency=2)

    assert out.read_bytes() == b"".join(_ts_packets(3, i) for i in range(5))
    assert progress[-1] == 100


@pytest.mark.asyncio
async def test_download_segments_fails_on_a_missing_segment(tmp_path):
    urls = ["https://img.example/s0", "https://img.example/gone"]
    routes = {urls[0]: PNG_DECOY + _ts_packets(3, 0)}

    async with _client(routes) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await download_segments(client, urls, str(tmp_path / "out.ts"))


@pytest.mark.asyncio
async def test_download_segments_falls_back_to_sibling_variant_and_retries_403(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.scraper.hls_segments.asyncio.sleep", lambda *a: _noop())
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\nhigh.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=600000,RESOLUTION=852x480\nlow.m3u8\n"
    )
    high = "#EXTM3U\n#EXTINF:10,\nh1.png\n#EXTINF:10,\nh2.png\n#EXTINF:10,\nh3.png\n"
    low = "#EXTM3U\n#EXTINF:10,\nl1.png\n#EXTINF:10,\nl2.png\n#EXTINF:10,\nl3.png\n"
    attempts = {"h2": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("master.m3u8"):
            return httpx.Response(200, text=master)
        if url.endswith("high.m3u8"):
            return httpx.Response(200, text=high)
        if url.endswith("low.m3u8"):
            return httpx.Response(200, text=low)
        if url.endswith("h1.png"):
            return httpx.Response(200, content=PNG_DECOY + _ts_packets(3, 1))
        if url.endswith("h2.png"):
            attempts["h2"] += 1
            if attempts["h2"] == 1:
                return httpx.Response(403)
            return httpx.Response(200, content=PNG_DECOY + _ts_packets(3, 2))
        if url.endswith("l3.png"):
            return httpx.Response(200, content=PNG_DECOY + _ts_packets(3, 3))
        return httpx.Response(404)

    out = tmp_path / "out.ts"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        segs = await find_disguised_segments(client, "https://cdn.example/master.m3u8")
        assert segs is not None
        await download_segments(client, segs, str(out), fallback_variants=segs.fallbacks)

    assert attempts["h2"] == 2
    assert out.read_bytes() == _ts_packets(3, 1) + _ts_packets(3, 2) + _ts_packets(3, 3)


@pytest.mark.asyncio
async def test_download_segments_allows_sparse_gaps_only_when_enabled(tmp_path):
    urls = [f"https://img.example/s{i}" for i in range(25)]
    routes = {u: PNG_DECOY + _ts_packets(3, i) for i, u in enumerate(urls) if i != 12}
    out = tmp_path / "sparse.ts"

    async with _client(routes) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await download_segments(client, urls, str(out))
        await download_segments(client, urls, str(out), allow_sparse_gaps=True)

    assert out.read_bytes() == b"".join(_ts_packets(3, i) for i in range(25) if i != 12)


async def _noop():
    return None
