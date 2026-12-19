"""
Centralized prompt templates for all LLM calls in the pipeline.
"""

class Prompts:
    @staticmethod
    def navigation_selectors_vision(player_context: str) -> str:
        """
        Vision+HTML prompt → CSS selectors for the main player.
        `player_context` is the page's player region from `player_html`.
        """
        return (
            "You are a web automation expert. Using the HTML (and screenshot if visible), "
            "identify CSS selectors and the primary video link for the MAIN video player.\n\n"
            "Rules for the MAIN video:\n"
            "1. It occupies the largest area on screen / is the central focal point.\n"
            "2. Ignore sidebars, related-video grids, and thumbnail carousels.\n"
            "3. Look for a direct video URL in src, data-src, or data-video-id attributes.\n\n"
            "Return ONLY valid JSON — no markdown, no explanation:\n"
            "{\n"
            '  "play_selector": "CSS selector for the play button, or null",\n'
            '  "fullscreen_selector": "CSS selector for fullscreen button, or null",\n'
            '  "settings_selector": "CSS selector for settings/gear button, or null",\n'
            '  "quality_selector": "CSS selector for quality option, or null",\n'
            '  "main_video_selector": "CSS selector for the <video> element, or null",\n'
            '  "direct_video_url": "direct stream URL found in HTML, or null",\n'
            '  "duration": "main video duration in seconds if visible in HTML/text, or null"\n'
            "}\n\n"
            "Player HTML (the page's player region, with page chrome removed):\n"
            + player_context
        )

    @staticmethod
    def agentic_interact(
        interactive_html: str,
        attempt: int = 0,
        aria_snapshot: str = "",
        viewport_width: int = 1920,
        viewport_height: int = 1080,
        state_summary: str = "",
    ) -> str:
        """
        Eyes-and-Hands vision prompt for human-like browser interaction.
        Shows the vision model the live screenshot, browser state, ARIA tree,
        and compact HTML so it visually identifies what is on screen and chooses
        the exact pointer/keyboard/navigation action (`click`, `double_click`,
        `hover`, `dom_click`, `key_press`, `scroll`, `back`, `wait`, `done`, `abort`).
        """
        context = (
            f"STEP {attempt + 1}: Re-examine the current screenshot after the last action. "
            "Unexpected popups, overlays, ads, countdowns, or hidden controls may have appeared — "
            "act on what you actually see RIGHT NOW.\n\n"
            if attempt > 0
            else ""
        )
        state_section = (
            "\nLIVE BROWSER STATE:\n" + state_summary.strip() + "\n"
            if state_summary
            else ""
        )
        aria_section = (
            "\nACCESSIBILITY TREE:\n" + aria_snapshot[:2000] + "\n"
            if aria_snapshot
            else ""
        )
        return (
            "You are a human-like browser operator with EYES (this screenshot) and HANDS (mouse, keyboard, scroll, back).\n"
            "Inspect the screenshot carefully, identify any obstacle or unexpected element (cookie/age gate, popup modal, "
            "floating ad, tiny 'X' close button, 'Close & Play' blocker, 'Skip Ad', lazy facade wrapper, hidden hover bar, "
            "ad redirect, buffering spinner, or paused player), and choose ONE precise next action.\n\n"
            f"{context}"
            f"VIEWPORT: {viewport_width}x{viewport_height}px (0,0 top-left to {viewport_width - 1},{viewport_height - 1} bottom-right). "
            "Return integer pixel_x, pixel_y within these bounds.\n\n"
            "PAGE STATES:\n"
            "  consent_or_age_gate | ad_or_overlay | facade_or_embed_gate | mirror_selection | "
            "loading | paused_player | playing | below_fold | ad_redirect | blocked_or_unavailable\n\n"
            "HAND TOOLS (pick ONE):\n"
            "  • click        — Move mouse to target center and click. Read exact (pixel_x, pixel_y) from the screenshot and VISIBLE TARGETS (e.g. 'Close & Play', 'X' close icon, 'Continue', Play button, or visible corner icon). Also set action_selector if listed.\n"
            "  • double_click — Move mouse to (pixel_x, pixel_y) and double-click.\n"
            "  • hover        — Move mouse over (pixel_x, pixel_y) or action_selector without clicking to reveal hidden controls/close buttons.\n"
            "  • dom_click    — Invoke JS el.click() on action_selector ONLY when a facade wrapper hijacks pointer clicks with ads.\n"
            "  • key_press    — Press a key ('Escape', 'Space', 'Enter', 'f') via action_selector.\n"
            "  • scroll       — Scroll 'down' or 'up' via action_selector.\n"
            "  • back         — Navigate browser Back after an ad redirect.\n"
            "  • wait         — Wait ~2s while buffering/countdown runs.\n"
            "  • done         — Main video is visibly playing.\n"
            "  • abort        — ALL available player links/mirrors failed or single-player page confirms permanent removal.\n\n"
            "RULES:\n"
            "- Multiple player links / servers / mirrors: If the current player shows an error ('Not found', 'Deleted', 'Unavailable', blocked, blank, infinite spinner) or clicking Play repeatedly has no effect, switch to the next UNTRIED server/mirror tab or player link using `page_state='mirror_selection'`.\n"
            "- NEVER choose `abort` while any untried player/server/mirror link still exists on the page. Exhaust every available player link before concluding the video cannot be fetched.\n"
            "- If a pre-roll video ad or 'Skip ad in Xs' / 'Ends in Xs' countdown is running inside the player, use `wait` (~2s) — NEVER click Play/Pause during a running ad (that pauses the ad). Once 'Skip ad' or close 'X' is clickable, `click` IT.\n"
            "- Never repeat an action/pixel from PRIOR ATTEMPTS that spawned a popup or failed; pick a different button/target or switch mirror.\n"
            "- Do NOT click external banner ads outside the video player.\n\n"
            "Return ONLY valid JSON (no markdown, no <think>):\n"
            '{"page_state": "paused_player", '
            '"action_type": "click", '
            '"action_selector": null, '
            '"pixel_x": null, "pixel_y": null, '
            '"reason": "short description of what is visible and target"}'
            + state_section
            + aria_section
            + "\nHTML:\n"
            + interactive_html
        )

    @staticmethod
    def cloudflare_bypass() -> str:
        """
        Vision prompt: the LLM looks at a Cloudflare challenge screenshot and
        returns the pixel coordinates of the checkbox / button to click.
        """
        return (
            "You are a browser automation agent. The browser is currently showing a Cloudflare "
            "security verification page (Turnstile, 'Verifying you are human', or similar).\n\n"
            "Look at the screenshot. Find the ONE interactive element that a human would click "
            "to pass the check. This is typically:\n"
            "  • A small checkbox on the left side of a compact widget labelled "
            "'I am human' or similar\n"
            "  • A 'Verify you are human' button\n"
            "  • A 'Click to continue' link\n\n"
            "Return the CENTER pixel position of that element in the 1920×1080 viewport.\n\n"
            "Return ONLY valid JSON — no markdown, no explanation:\n"
            '{"pixel_x": <integer or null>, "pixel_y": <integer or null>, '
            '"reason": "one sentence describing what you found"}'
        )

    @staticmethod
    def video_metadata(page_summary: str) -> str:
        """Text prompt: name a video from a short summary of its page."""
        return (
            "You name videos for a media library. Below is a summary of the page a video "
            "was downloaded from: what the page states, its headings and its opening text.\n"
            "Write the video's title as the page presents it, and a description of at most "
            "2 sentences. Ignore site names, menus and related videos.\n\n"
            "Return ONLY valid JSON, no markdown:\n"
            '{"title": "the video title", "description": "what the video shows"}\n\n'
            "Page summary:\n" + page_summary
        )

    @staticmethod
    def search_queries(description: str) -> str:
        """Text prompt: turn a video description into web search queries."""
        return (
            "You plan web searches that find videos.\n"
            "The user describes the video they want to watch:\n"
            f"{description}\n\n"
            "Write 3 or 4 short search queries that find matching videos. Keep every name "
            "and key term the user wrote. Vary the word order and use synonyms or the "
            "wording a video title would use. Do not add a genre, format or topic the user "
            "did not mention. Any kind of video is fine.\n\n"
            "Return ONLY valid JSON, no markdown:\n"
            '{"queries": ["query one", "query two", "query three"]}'
        )

    @staticmethod
    def follow_up_search_queries(description: str, tried: list[str], match_titles: list[str], count: int) -> str:
        """Text prompt: new search queries learned from the matches found so far."""
        matches = "\n".join(f"- {t}" for t in match_titles) or "- none yet"
        return (
            "You refine a video search. Read what it found so far and search again.\n"
            f"The user wants: {description}\n\n"
            "Queries already searched:\n" + "\n".join(f"- {q}" for q in tried) + "\n\n"
            "Titles of videos that matched, best first:\n" + matches + "\n\n"
            f"Write {count} new short search queries that find more videos the user wants. "
            "Use the exact names, series, channels and spellings that appear in the matching "
            "titles. Keep every name the user wrote. Do not repeat a query already searched "
            "and do not add a genre, format or topic the user did not mention. "
            "With no matches yet, word the search differently.\n\n"
            "Return ONLY valid JSON, no markdown:\n"
            '{"queries": ["query one", "query two"]}'
        )

    @staticmethod
    def rank_search_results(description: str, candidate_lines: list[str]) -> str:
        """Text prompt: score each search result against the user's description."""
        return (
            "You judge video search results for a user.\n"
            f"The user wants: {description}\n\n"
            "Each candidate line is: id | title | length | site | snippet\n"
            "Score every candidate from 0 to 3 for how well it matches what the user wants:\n"
            "3 = clearly the video the user describes, 2 = likely matches, "
            "1 = loosely related, 0 = does not match.\n"
            "A match has every name the user gave, spelled the same. Synonyms and other "
            "wordings count. Any kind of video counts.\n"
            "Give each candidate with a score of 2 or 3 a reason of at most 12 words.\n\n"
            "Return ONLY valid JSON, no markdown:\n"
            '{"scores": [{"id": 0, "score": 3, "reason": "why it matches"}]}\n\n'
            "Candidates:\n" + "\n".join(candidate_lines)
        )
