"""Unit tests for DOM click-facade activation, iframe ad filtering, and CF relaunch."""

from types import SimpleNamespace

import pytest

from app.services.scraper import pipeline
from app.services.scraper.browser_adapter import ManagedBrowser
from app.services.scraper.media import _get_main_playing_video_url
from app.services.scraper.playback import (
    _DOM_CLICK_FACADE_JS,
    _VIDEO_SRCS_JS,
    activate_player_facades,
)


class FakeFrame:
    def __init__(self, url: str, facade_selector: str | None = None, videos=None, on_click=None):
        self.url = url
        self.facade_selector = facade_selector
        self.videos = list(videos or [])
        self.on_click = on_click
        self.clicked_selectors: list[str] = []

    async def evaluate(self, script: str, arg=None):
        if script == _VIDEO_SRCS_JS:
            return [v["url"] for v in self.videos if v.get("url")]
        if script == _DOM_CLICK_FACADE_JS:
            skip = set((arg or {}).get("skip") or ())
            selectors = (arg or {}).get("selectors") or ()
            if self.facade_selector and self.facade_selector in selectors and self.facade_selector not in skip:
                self.clicked_selectors.append(self.facade_selector)
                if self.on_click:
                    self.on_click(self)
                return self.facade_selector
            return None
        # _get_main_playing_video_url JS query
        ranked = sorted(self.videos, key=lambda v: v.get("area", 0), reverse=True)
        return ranked or None


class FakePage(FakeFrame):
    def __init__(self, url: str, facade_selector: str | None = None, videos=None, on_click=None):
        super().__init__(url, facade_selector, videos, on_click)
        self.frames = [self]


@pytest.mark.asyncio
async def test_activate_player_facades_mounts_child_frame_and_second_hop():
    child_frame = FakeFrame(
        url="https://video.example/p/abc",
        facade_selector="#overlay_layer",
        videos=[],
    )

    def spawn_gateway(page_obj):
        page_obj.frames.append(child_frame)

    def spawn_video(frame_obj):
        frame_obj.videos.append({"url": "https://stream.example/get_video?id=1", "area": 921600})

    child_frame.on_click = spawn_video
    page = FakePage(
        url="https://site.example/v/1",
        facade_selector="#player-wrapper .play-button",
        on_click=spawn_gateway,
    )

    clicks = await activate_player_facades(page, wait_timeout_s=0.6, max_hops=3)

    assert clicks == 2
    assert page.clicked_selectors == ["#player-wrapper .play-button"]
    assert child_frame.clicked_selectors == ["#overlay_layer"]


@pytest.mark.asyncio
async def test_activate_player_facades_skips_when_real_video_already_mounted():
    page = FakePage(
        url="https://site.example/v/1",
        facade_selector=".play-button",
        videos=[{"url": "https://cdn.example/full.mp4", "area": 921600}],
    )

    clicks = await activate_player_facades(page, wait_timeout_s=0.2, max_hops=2)

    assert clicks == 0
    assert page.clicked_selectors == []


@pytest.mark.asyncio
async def test_activate_player_facades_ignores_ad_video_urls_and_still_clicks():
    def mount_real_video(page_obj):
        page_obj.videos.append({"url": "https://cdn.example/movie.mp4", "area": 921600})

    page = FakePage(
        url="https://site.example/v/1",
        facade_selector=".play-button",
        videos=[{"url": "https://ads.example/300x250.medium.mp4", "area": 75000}],
        on_click=mount_real_video,
    )

    clicks = await activate_player_facades(page, wait_timeout_s=0.5, max_hops=2)

    assert clicks == 1
    assert page.clicked_selectors == [".play-button"]


@pytest.mark.asyncio
async def test_get_main_playing_video_url_skips_ad_iframe_for_real_player_frame():
    ad_frame = FakeFrame(
        url="https://ads.example/banner",
        videos=[{"url": "https://ads.doubleclick.net/300x250.medium.mp4", "area": 75000}],
    )
    player_frame = FakeFrame(
        url="https://video.example/p/sample-1",
        videos=[{"url": "https://cdn.example/get_video?id=abc&stream=1", "area": 518400}],
    )
    page = FakePage(url="https://watch.example/v/sample-1/")
    page.frames = [page, ad_frame, player_frame]

    result = await _get_main_playing_video_url(page)

    assert result == ("https://cdn.example/get_video?id=abc&stream=1", "https://video.example/p/sample-1")


@pytest.mark.asyncio
async def test_relaunch_offscreen_patchright_upgrades_headless_patchright(monkeypatch):
    launched = []

    class FakeCDPSession:
        async def send(self, method):
            return {"userAgent": "Chrome/147.0.0.0"}

        async def detach(self):
            pass

    class StubBrowser:
        def __init__(self):
            self.closed = False

        async def new_browser_cdp_session(self):
            return FakeCDPSession()

        async def close(self):
            self.closed = True

    old_raw = StubBrowser()
    old_browser = ManagedBrowser(old_raw, provider_name="patchright", native_fingerprint=True)
    new_raw = StubBrowser()
    new_browser = ManagedBrowser(new_raw, provider_name="patchright", native_fingerprint=True)

    async def fake_launch(playwright, settings, user_agent, args):
        launched.append((settings.browser_provider, settings.browser_headless))
        return new_browser

    monkeypatch.setattr(pipeline, "launch_browser", fake_launch)
    settings = SimpleNamespace(browser_provider="patchright", browser_headless=True, agent_browser_command="ab")

    upgraded = await pipeline._relaunch_offscreen_patchright(None, settings, old_browser, "UA")

    assert launched == [("patchright", False)]
    assert upgraded == (new_browser, "Chrome/147.0.0.0")
    assert old_raw.closed is True


@pytest.mark.asyncio
async def test_relaunch_offscreen_patchright_skips_when_already_non_headless():
    old_browser = ManagedBrowser(SimpleNamespace(), provider_name="patchright", native_fingerprint=True)
    settings = SimpleNamespace(browser_provider="patchright", browser_headless=False)

    assert await pipeline._relaunch_offscreen_patchright(None, settings, old_browser, "UA") is None


@pytest.mark.asyncio
async def test_computer_use_prefer_dom_runs_dom_click_before_native_click():
    from app.services.scraper.computer_use import ComputerUse

    order = []

    class FakeInteractivePage:
        frames = []

        async def click(self, selector, **kwargs):
            order.append(("native", selector))

        async def evaluate(self, script, arg=None):
            order.append(("dom", arg))
            return True

    page = FakeInteractivePage()
    page.frames = [page]
    cu = ComputerUse(page)

    assert await cu.click_by_selector("#player-wrapper .play-button", prefer_dom=True) is True
    assert order == [("dom", "#player-wrapper .play-button")]

    order.clear()
    assert await cu.click_by_selector("#play", prefer_dom=False) is True
    assert order == [("native", "#play")]
