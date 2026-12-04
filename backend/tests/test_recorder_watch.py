"""Unit tests for the human-like MediaRecorder watchdog and frame selector."""

import pytest

from app.services.scraper.media import is_ad_video_entry
from app.services.scraper.recorder_watch import (
    MAX_STRIKES,
    RecorderSnapshot,
    RecorderWatchTracker,
    is_preroll_ad_state,
    pick_recording_target_frame,
    wait_through_preroll_ad,
)


def _snap(
    elapsed_s: float,
    *,
    ct: float = 0.0,
    paused: bool = False,
    ended: bool = False,
    duration: float | None = None,
    total_size: int = 250_000,
    chunk_count: int = 10,
    frame_hash: int | None = None,
    visual_hash: str | None = None,
) -> RecorderSnapshot:
    return RecorderSnapshot(
        elapsed_s=elapsed_s,
        chunk_count=chunk_count,
        total_size=total_size,
        current_time=ct,
        duration=duration,
        paused=paused,
        ended=ended,
        frame_hash=frame_hash,
        visual_hash=visual_hash,
    )


def test_tracker_recovers_immediately_when_paused_at_zero_then_resets_strikes():
    tracker = RecorderWatchTracker(expected_duration_s=600.0)

    # Regression check: old code skipped resume whenever currentTime == 0.0
    assert tracker.evaluate(_snap(10, ct=0.0, paused=True, total_size=50_000)) == "recover"
    assert tracker.recovery_attempts == 1

    # Once playback resumes and advances, strikes clear cleanly
    assert tracker.evaluate(_snap(20, ct=8.5, paused=False, total_size=200_000, visual_hash="h1")) == "continue"
    assert tracker.evaluate(_snap(30, ct=18.5, paused=False, total_size=400_000, visual_hash="h2")) == "continue"
    assert tracker.strikes == 0


def test_tracker_uses_screenshot_visual_hash_when_canvas_blocked_and_aborts_stuck():
    tracker = RecorderWatchTracker(expected_duration_s=14_400.0)

    # Healthy cross-origin playback (frame_hash=None, screenshot hashes + bytes grow)
    assert tracker.evaluate(_snap(10, ct=10.0, total_size=300_000, visual_hash="f1")) == "continue"
    assert tracker.evaluate(_snap(20, ct=20.0, total_size=600_000, visual_hash="f2")) == "continue"

    # Stuck: paused + frozen ct + unchanged screenshot hash across MAX_STRIKES checks
    for i in range(1, MAX_STRIKES):
        action = tracker.evaluate(_snap(20 + i * 10, ct=20.0, paused=True, total_size=600_000, visual_hash="f2"))
        assert action == "recover"

    assert tracker.evaluate(_snap(20 + MAX_STRIKES * 10, ct=20.0, paused=True, total_size=600_000, visual_hash="f2")) == "abort_stuck"


def test_tracker_completes_on_real_end_or_loop_even_without_declared_duration():
    tracker = RecorderWatchTracker(expected_duration_s=None)

    assert tracker.evaluate(_snap(10, ct=10.0, total_size=300_000, frame_hash=1)) == "continue"
    assert tracker.evaluate(_snap(20, ct=22.0, total_size=600_000, frame_hash=2)) == "continue"
    # Looped back to start after playing >15s
    assert tracker.evaluate(_snap(30, ct=1.0, total_size=800_000, frame_hash=3)) == "complete_loop"

    ended_tracker = RecorderWatchTracker(expected_duration_s=300.0)
    assert ended_tracker.evaluate(_snap(250, ct=298.0, ended=True, total_size=5_000_000)) == "complete_ended"

    # Short 12s pre-roll ending inside a known 4h movie should NOT finish the recording early
    preroll_tracker = RecorderWatchTracker(expected_duration_s=14_400.0)
    assert preroll_tracker.evaluate(_snap(15, ct=12.0, ended=True, paused=True, total_size=250_000)) == "recover"


@pytest.mark.asyncio
async def test_pick_recording_target_frame_skips_ad_frame_and_picks_playing_player():
    class FakeFrame:
        def __init__(self, url: str, items):
            self.url = url
            self._items = items
            self.frames = []

        async def evaluate(self, _js):
            return self._items

    ad_frame = FakeFrame(
        "https://ads.example/banner",
        [{"src": "https://cdn.example/300x250.medium.mp4", "playing": True, "area": 75000}],
    )
    player_frame = FakeFrame(
        "https://video.example/p/main",
        [{"src": "https://cdn.example/movie.mp4", "playing": True, "area": 518400}],
    )
    main_page = FakeFrame("https://watch.example/v/1", [])
    main_page.frames = [main_page, ad_frame, player_frame]

    picked = await pick_recording_target_frame(main_page)
    assert picked is player_frame


@pytest.mark.asyncio
async def test_is_playing_and_target_picker_ignore_widget_and_creative_ad_frames():
    from app.services.scraper.playback import _is_playing

    class FakeFrame:
        def __init__(self, url: str, items):
            self.url = url
            self._items = items
            self.frames = []

        async def evaluate(self, _js):
            return self._items

    widget_ad = FakeFrame(
        "https://creative.widgethost.example/widgets/v4/Universal?campaignId=w1",
        [{"src": "blob:https://creative.widgethost.example/1", "playing": True, "muted": True, "w": 290, "h": 240, "area": 69600}],
    )
    real_player = FakeFrame(
        "https://video.example/p/real",
        [{"src": "https://cdn.example/movie.mp4", "playing": False, "muted": False, "w": 924, "h": 520, "area": 480480}],
    )
    main_page = FakeFrame("https://watch.example/v/1", [])
    main_page.frames = [main_page, widget_ad, real_player]

    assert await _is_playing(main_page) is False
    assert await pick_recording_target_frame(main_page) is real_player


def test_build_crop_filter_and_write_concat_manifest(tmp_path):
    from app.services.scraper.cdp_recorder import build_crop_filter, write_concat_manifest

    assert build_crop_filter(None) == "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    assert build_crop_filter({"x": 100, "y": 50, "width": 925, "height": 521}, 1920, 1080) == (
        "crop=924:520:100:50,scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )
    manifest = write_concat_manifest([("/tmp/a.jpg", 10.0), ("/tmp/b.jpg", 10.05)], str(tmp_path))
    text = open(manifest, encoding="utf-8").read()
    assert "duration 0.0500" in text
    assert "file '/tmp/b.jpg'" in text


def test_is_preroll_ad_state_and_ad_cdn_detection():
    assert is_preroll_ad_state("https://video.sacdnssedge.com/video/ad.mp4", 30.0, 14400.0, False) is True
    assert is_preroll_ad_state("https://videos.strpst.com/sa-ext-vid/1/hls/master.m3u8", None, 14400.0, False) is True
    assert is_preroll_ad_state("https://cdn.example/clip.mp4", 30.0, 14400.0, False) is True
    assert is_preroll_ad_state("https://cdn.example/clip.mp4", 30.0, None, True) is True
    assert is_preroll_ad_state("https://cdn.example/feature.mp4", 14459.0, 14400.0, False) is False
    assert is_preroll_ad_state("https://cdn.example/short_film.mp4", 30.0, None, False) is False
    assert is_ad_video_entry("https://player.example/embed", "https://edge-hls.saawsedge.com/hls/1/master.m3u8") is True


@pytest.mark.asyncio
async def test_wait_through_preroll_ad_waits_for_feature_stream():
    states = [
        {"found": True, "src": "https://video.sacdnssedge.com/video/ad.mp4", "duration": 30.0, "currentTime": 1.0, "paused": False, "ended": False, "adDom": True},
        {"found": True, "src": "https://video.sacdnssedge.com/video/ad.mp4", "duration": 30.0, "currentTime": 5.0, "paused": False, "ended": False, "adDom": True},
        {"found": True, "src": "https://stream.example/feature.mp4", "duration": 14400.0, "currentTime": 0.2, "paused": False, "ended": False, "adDom": False},
    ]

    class FakeFrame:
        url = "https://player.example/embed"

        async def evaluate(self, script):
            if "querySelectorAll" in script and "skip" in script.lower():
                return None
            return states.pop(0) if states else {"found": True, "src": "https://stream.example/feature.mp4", "duration": 14400.0, "adDom": False}

    page = FakeFrame()
    target_frame, ready = await wait_through_preroll_ad(page, page, "video", 14400.0, cancel_event=None, max_wait_s=5)
    assert target_frame is page
    assert ready is True
