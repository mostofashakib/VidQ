"""
Unit and integration tests for PlaybackGraph (State Graph / FSM architecture).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.services.scraper.playback_graph import (
    PlaybackGraph,
    PlaybackState,
    PlaybackListenerScope,
    poll_until_playing,
)


@pytest.mark.asyncio
async def test_poll_until_playing_returns_true_fast():
    """Verify smart polling exits early when playback starts without waiting for timeout."""
    call_count = 0

    async def mock_is_playing(page):
        nonlocal call_count
        call_count += 1
        return call_count >= 2

    mock_page = MagicMock()
    start_time = asyncio.get_running_loop().time()
    result = await poll_until_playing(mock_page, mock_is_playing, timeout_s=2.0, interval_s=0.05)
    elapsed = asyncio.get_running_loop().time() - start_time

    assert result is True
    assert call_count >= 2
    assert elapsed < 0.8  # Exited well before the 2.0s timeout


@pytest.mark.asyncio
async def test_poll_until_playing_returns_false_on_timeout():
    """Verify smart polling respects timeout and returns False if never playing."""
    async def mock_never_playing(page):
        return False

    mock_page = MagicMock()
    result = await poll_until_playing(mock_page, mock_never_playing, timeout_s=0.2, interval_s=0.05)
    assert result is False


def test_playback_state_strategy_caching():
    """Verify strategy memory caching and invalidation."""
    mock_page = MagicMock()
    mock_llm = MagicMock()
    state = PlaybackState(page=mock_page, llm_manager=mock_llm)

    assert state.preferred_strategy is None
    state.remember_strategy("force_play_js", "video.play() kick", {})
    assert state.preferred_strategy == "force_play_js"
    assert state.preferred_failures == 0

    state.preferred_failures = 2
    state.invalidate_strategy()
    assert state.preferred_strategy is None
    assert state.preferred_failures == 0


@pytest.mark.asyncio
async def test_playback_listener_scope_cleanup():
    """Verify PlaybackListenerScope registers and cleans up listeners without leaks."""
    mock_page = MagicMock()
    mock_context = MagicMock()
    mock_page.context = mock_context

    state = PlaybackState(page=mock_page, llm_manager=MagicMock())

    from unittest.mock import ANY

    async with PlaybackListenerScope(state):
        mock_page.on.assert_any_call("dialog", ANY)
        mock_page.on.assert_any_call("framenavigated", ANY)
        mock_context.on.assert_any_call("page", ANY)

    mock_page.remove_listener.assert_any_call("dialog", ANY)
    mock_page.remove_listener.assert_any_call("framenavigated", ANY)
    mock_context.remove_listener.assert_any_call("page", ANY)


@pytest.mark.asyncio
async def test_playback_graph_autoplay_fast_path():
    """Verify that if autoplay is active, the graph confirms fullscreen and exits without calling LLM."""
    mock_page = MagicMock()
    mock_llm = AsyncMock()

    is_playing_mock = AsyncMock(return_value=True)
    pre_pass_mock = AsyncMock(return_value=0)
    force_play_mock = AsyncMock(return_value=False)
    try_direct_play_mock = AsyncMock(return_value=False)
    media_session_mock = AsyncMock(return_value=False)
    request_fullscreen_mock = AsyncMock()

    graph = PlaybackGraph(
        is_playing_fn=is_playing_mock,
        pre_pass_fn=pre_pass_mock,
        force_play_js_fn=force_play_mock,
        try_direct_play_fn=try_direct_play_mock,
        media_session_fn=media_session_mock,
        request_fullscreen_fn=request_fullscreen_mock,
    )

    state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=3)
    result = await graph.run(state)

    assert result is True
    assert mock_llm.execute.call_count == 0
    request_fullscreen_mock.assert_awaited()
    assert any("DetectAutoplay" in h for h in state.history)


@pytest.mark.asyncio
async def test_playback_graph_fast_heuristics_success():
    """Verify force_play_js triggers playback without vision LLM call."""
    mock_page = MagicMock()
    mock_llm = AsyncMock()

    # Initial autoplay False, but force_play_js returns True and causes is_playing to become True
    play_state = {"playing": False}

    async def mock_is_playing(page):
        return play_state["playing"]

    async def mock_force_play(page):
        play_state["playing"] = True
        return True

    graph = PlaybackGraph(
        is_playing_fn=mock_is_playing,
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=mock_force_play,
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
    )

    state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2)
    result = await graph.run(state)

    assert result is True
    assert mock_llm.execute.call_count == 0
    assert state.preferred_strategy == "force_play_js"


@pytest.mark.asyncio
async def test_playback_graph_llm_action_with_popup_recovery():
    """Verify LLM vision planning triggers a click, recovers from popup, and confirms playback."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><video></video></body></html>")

    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(return_value={
        "action_selector": "#custom-play-btn",
        "pixel_x": 960,
        "pixel_y": 540,
        "reason": "Click central custom play button",
    })

    play_state = {"playing": False}

    async def mock_is_playing(page):
        return play_state["playing"]

    graph = PlaybackGraph(
        is_playing_fn=mock_is_playing,
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls:
        mock_cu_instance = MagicMock()
        mock_cu_instance.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu_instance.aria_snapshot = AsyncMock(return_value="button 'Play'")
        mock_cu_instance.aria_snapshot_for_frame = AsyncMock(return_value="")

        async def mock_click(selector):
            # First click sets playing True
            play_state["playing"] = True
            return True

        mock_cu_instance.click_by_selector = AsyncMock(side_effect=mock_click)
        mock_cu_cls.return_value = mock_cu_instance

        state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2)
        result = await graph.run(state)

        assert result is True
        assert mock_llm.execute.call_count == 1
        assert state.last_selector == "#custom-play-btn"
        assert state.preferred_strategy == "llm_selector"


@pytest.mark.asyncio
async def test_playback_graph_exhausted_attempts_returns_false():
    """Verify graph terminates and returns False when maximum attempts are exhausted."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html></html>")

    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(return_value={"action_selector": None, "pixel_x": None})

    graph = PlaybackGraph(
        is_playing_fn=AsyncMock(return_value=False),
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls:
        mock_cu_instance = MagicMock()
        mock_cu_instance.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu_instance.aria_snapshot = AsyncMock(return_value="")
        mock_cu_cls.return_value = mock_cu_instance

        state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2)
        result = await graph.run(state)

        assert result is False


@pytest.mark.asyncio
async def test_the_llm_reasons_only_after_a_click_failed_to_start_playback():
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><video></video></body></html>")
    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(return_value={"action_selector": "#play", "pixel_x": None, "pixel_y": None})

    graph = PlaybackGraph(
        is_playing_fn=AsyncMock(return_value=False),
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")
        mock_cu.click_by_selector = AsyncMock(return_value=True)
        mock_cu_cls.return_value = mock_cu

        # Cycle 1 uses fast think=False; failed click is not cached, so cycle 2 re-evaluates with think=True.
        await graph.run(PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2))

    assert [call.kwargs.get("think") for call in mock_llm.execute.call_args_list] == [False, True]


@pytest.mark.asyncio
async def test_vision_facade_state_uses_dom_click_without_pixel_fallback():
    """Vision diagnosing `facade_or_embed_gate` invokes DOM-preferred selector click and skips blind pixels."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.url = "https://site.example/v/1"
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><div id='player-wrapper'><div class='play-button'></div></div></html>")

    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(return_value={
        "page_state": "facade_or_embed_gate",
        "action_type": "dom_click",
        "action_selector": "#player-wrapper .play-button",
        "pixel_x": None,
        "pixel_y": None,
        "reason": "Thumbnail facade with play overlay waiting to mount player iframe",
    })

    goal_state = {"ready": False}

    async def goal_fn(page):
        return goal_state["ready"]

    graph = PlaybackGraph(
        is_playing_fn=AsyncMock(return_value=False),
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
        goal_reached_fn=goal_fn,
        skip_fullscreen=True,
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")

        async def mock_dom_click(selector, prefer_dom=False):
            assert prefer_dom is True
            goal_state["ready"] = True
            return True

        mock_cu.click_by_selector = AsyncMock(side_effect=mock_dom_click)
        mock_cu.find_play_by_pixel = AsyncMock()
        mock_cu_cls.return_value = mock_cu

        state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2)
        result = await graph.run(state)

    assert result is True
    assert state.last_page_state == "facade_or_embed_gate"
    assert state.last_action_type == "dom_click"
    mock_cu.find_play_by_pixel.assert_not_awaited()


@pytest.mark.asyncio
async def test_vision_wait_and_scroll_and_abort_actions():
    """Vision handles `loading` -> wait, `below_fold` -> scroll, `blocked_or_unavailable` -> abort."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.url = "https://site.example/v/2"
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><div>Loading...</div></body></html>")

    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(side_effect=[
        {"page_state": "below_fold", "action_type": "scroll", "reason": "Player is below fold"},
        {"page_state": "loading", "action_type": "wait", "reason": "Spinner still visible"},
        {"page_state": "blocked_or_unavailable", "action_type": "abort", "reason": "Video removed (404)"},
    ])

    graph = PlaybackGraph(
        is_playing_fn=AsyncMock(return_value=False),
        pre_pass_fn=AsyncMock(return_value=0),
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=AsyncMock(return_value=False),
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")
        mock_cu.scroll = AsyncMock()
        mock_cu.click_by_selector = AsyncMock()
        mock_cu_cls.return_value = mock_cu

        state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=5)
        result = await graph.run(state)

    assert result is False
    assert mock_llm.execute.call_count == 3
    mock_cu.scroll.assert_awaited_once_with("down", 450)
    mock_cu.click_by_selector.assert_not_awaited()
    assert any("VisionScroll" in h for h in state.history)
    assert any("VisionWait" in h for h in state.history)
    assert any("VisionAbort" in h for h in state.history)


def test_parse_vision_plan_handles_modern_and_legacy_payloads():
    from app.services.scraper.playback_graph import parse_vision_plan

    modern = parse_vision_plan({
        "page_state": "mirror_selection",
        "action_type": "dom_click",
        "action_selector": ".srv[data-link='1']",
        "reason": "Select server mirror",
    })
    assert modern["action_type"] == "dom_click"
    assert modern["selector"] == ".srv[data-link='1']"

    legacy = parse_vision_plan({"action_selector": "#play", "pixel_x": 100, "pixel_y": 200, "reason": "Play"})
    assert legacy["action_type"] == "click"
    assert legacy["pixel_x"] == 100
    assert legacy["pixel_y"] == 200

    hover_plan = parse_vision_plan({"action_type": "hover", "pixel_x": 640, "pixel_y": 360, "reason": "Show bar"})
    assert hover_plan["action_type"] == "hover"
    assert (hover_plan["pixel_x"], hover_plan["pixel_y"]) == (640, 360)

    key_plan = parse_vision_plan({"action_type": "key_press", "action_selector": "Escape", "reason": "Close modal"})
    assert key_plan["action_type"] == "key_press"
    assert key_plan["key"] == "Escape"

    back_plan = parse_vision_plan({"action_type": "back", "reason": "Ad redirect"})
    assert back_plan["action_type"] == "back"


@pytest.mark.asyncio
async def test_eyes_and_hands_reobserves_every_popup_and_uses_hover_key_click():
    """Unexpected popups or overlays always re-trigger Vision observation instead of blind re-click loops."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.url = "https://site.example/v/3"
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><video></video></body></html>")

    play_state = {"playing": False}
    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(side_effect=[
        {"page_state": "ad_or_overlay", "action_type": "hover", "pixel_x": 500, "pixel_y": 400, "reason": "Hover player"},
        {"page_state": "ad_or_overlay", "action_type": "click", "pixel_x": 1120, "pixel_y": 220, "reason": "Close ad X"},
        {"page_state": "paused_player", "action_type": "click", "pixel_x": 960, "pixel_y": 540, "reason": "Click Play"},
    ])

    async def is_playing(_p):
        return play_state["playing"]

    graph = PlaybackGraph(
        is_playing_fn=is_playing,
        pre_pass_fn=None,
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=None,
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
        skip_fullscreen=True,
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")
        mock_cu.hover_at_pixel = AsyncMock(return_value=True)
        mock_cu.find_play_by_pixel = AsyncMock()

        async def hand_click(x, y):
            # Step 2 dismisses overlay at (1120, 220); Step 3 clicks play at (960, 540).
            if (x, y) == (960, 540):
                play_state["playing"] = True
            return True

        mock_cu.click_at_pixel = AsyncMock(side_effect=hand_click)
        mock_cu_cls.return_value = mock_cu

        result = await graph.run(PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=4))

    assert result is True
    assert mock_llm.execute.call_count == 3
    mock_cu.hover_at_pixel.assert_awaited_once_with(500, 400)
    assert mock_cu.click_at_pixel.await_args_list == [((1120, 220),), ((960, 540),)]
    mock_cu.find_play_by_pixel.assert_not_awaited()


@pytest.mark.asyncio
async def test_playback_graph_rejects_repeated_failed_pixel_and_forces_think():
    """Repeating a pixel click that had zero effect triggers immediate think=True re-plan."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1920, "height": 1080}
    mock_page.url = "https://site.example/v/4"
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><video></video></body></html>")

    play_state = {"playing": False}
    mock_llm = MagicMock()
    mock_llm.execute = AsyncMock(side_effect=[
        # Attempt 1: dead click on badge (1354, 826) -> fails
        {"page_state": "ad_or_overlay", "action_type": "click", "pixel_x": 1354, "pixel_y": 826, "reason": "Click ad badge"},
        # Attempt 2 initial: repeats (1354, 826) -> rejected without clicking!
        {"page_state": "ad_or_overlay", "action_type": "click", "pixel_x": 1354, "pixel_y": 826, "reason": "Click ad badge"},
        # Attempt 2 re-query (think=True): chooses real Play button (250, 789) -> succeeds
        {"page_state": "paused_player", "action_type": "click", "pixel_x": 250, "pixel_y": 789, "reason": "Click Play"},
    ])

    async def is_playing(_p):
        return play_state["playing"]

    graph = PlaybackGraph(
        is_playing_fn=is_playing,
        pre_pass_fn=None,
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=None,
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
        skip_fullscreen=True,
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")

        async def hand_click(x, y):
            if (x, y) == (250, 789):
                play_state["playing"] = True
            return True

        mock_cu.click_at_pixel = AsyncMock(side_effect=hand_click)
        mock_cu_cls.return_value = mock_cu

        result = await graph.run(PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=3))

    assert result is True
    assert mock_cu.click_at_pixel.await_args_list == [((1354, 826),), ((250, 789),)]
    assert [call.kwargs.get("think") for call in mock_llm.execute.call_args_list] == [False, False, True]


def test_playback_state_blocks_target_after_repeated_popup_hijacks():
    state = PlaybackState(page=MagicMock(), llm_manager=None)
    assert state.record_popup_hit(None, 608, 724) == 1
    assert not state.is_target_blocked(None, 608, 724)
    assert state.record_popup_hit(None, 608, 724) == 2
    assert state.is_target_blocked(None, 610, 722)


@pytest.mark.asyncio
async def test_playback_graph_switches_mirror_clears_player_pixel_blocks_and_confirms_play():
    """Failing center-player pixel on Server 1 clears after mirror_selection so Server 2 can play."""
    mock_page = MagicMock()
    mock_page.viewport_size = {"width": 1280, "height": 720}
    mock_page.frames = [mock_page]
    mock_page.content = AsyncMock(return_value="<html><body><button id='srv2'>Server 2</button><video></video></body></html>")

    plans = [
        {"page_state": "paused_player", "action_type": "click", "action_selector": None, "pixel_x": 640, "pixel_y": 360, "reason": "Play Server 1"},
        {"page_state": "mirror_selection", "action_type": "dom_click", "action_selector": "#srv2", "pixel_x": 200, "pixel_y": 600, "reason": "Server 1 dead, switch to Server 2"},
        {"page_state": "paused_player", "action_type": "click", "action_selector": None, "pixel_x": 640, "pixel_y": 360, "reason": "Play Server 2"},
    ]
    call_idx = {"n": 0}
    mock_llm = MagicMock()

    async def fake_execute(*a, **k):
        idx = call_idx["n"]
        call_idx["n"] += 1
        return plans[min(idx, len(plans) - 1)]

    mock_llm.execute = AsyncMock(side_effect=fake_execute)
    play_state = {"server": 1, "playing": False}

    async def is_playing(_p):
        return play_state["playing"]

    graph = PlaybackGraph(
        is_playing_fn=is_playing,
        pre_pass_fn=None,
        force_play_js_fn=AsyncMock(return_value=False),
        try_direct_play_fn=None,
        media_session_fn=AsyncMock(return_value=False),
        request_fullscreen_fn=AsyncMock(),
        skip_fullscreen=True,
    )

    with patch("app.services.scraper.playback_graph.ComputerUse") as mock_cu_cls, \
            patch("app.services.scraper.playback_graph.asyncio.sleep", new=AsyncMock()):
        mock_cu = MagicMock()
        mock_cu.screenshot = AsyncMock(return_value=b"fake-jpeg")
        mock_cu.aria_snapshot = AsyncMock(return_value="")
        mock_cu.aria_snapshot_for_frame = AsyncMock(return_value="")

        async def selector_click(sel, prefer_dom=False):
            if sel == "#srv2":
                play_state["server"] = 2
                return True
            return False

        async def pixel_click(x, y):
            if play_state["server"] == 2 and (x, y) == (640, 360):
                play_state["playing"] = True
            return True

        mock_cu.click_by_selector = AsyncMock(side_effect=selector_click)
        mock_cu.click_at_pixel = AsyncMock(side_effect=pixel_click)
        mock_cu_cls.return_value = mock_cu

        # max_attempts=2 would fail on mirror 2 without mirror_selection bonus & pixel-block reset
        state = PlaybackState(page=mock_page, llm_manager=mock_llm, max_attempts=2)
        result = await graph.run(state)

    assert result is True
    assert state.tried_mirrors == ["#srv2"]
    assert play_state["server"] == 2
    assert mock_cu.click_at_pixel.await_args_list == [((640, 360),), ((640, 360),)]
