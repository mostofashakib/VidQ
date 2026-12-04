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
        State-aware vision prompt for browser automation.
        Shows the vision model the live browser state, screenshot, ARIA tree,
        and interactive HTML so it diagnoses the current page state first and
        picks the matching action (`dom_click`, `click`, `wait`, `scroll`,
        `done`, or `abort`).
        """
        context = (
            f"ATTEMPT {attempt + 1}: the previous action did NOT achieve active media yet. "
            "Compare the screenshot and browser state below to see what changed and choose the next step.\n\n"
            if attempt > 0
            else ""
        )
        state_section = (
            "\nLIVE BROWSER STATE (DOM / frames / videos / previous action):\n"
            + state_summary.strip()
            + "\n"
            if state_summary
            else ""
        )
        aria_section = (
            "\nACCESSIBILITY TREE (ARIA snapshot — use this first for precise element identification):\n"
            + aria_snapshot[:3000]
            + "\n"
            if aria_snapshot
            else ""
        )
        return (
            "You are a vision-guided browser automation agent. First inspect the screenshot "
            "and LIVE BROWSER STATE to diagnose what is currently on screen, then pick the ONE "
            "right next action.\n\n"
            f"{context}"
            f"SCREENSHOT INFO: The attached screenshot is EXACTLY {viewport_width}×{viewport_height} pixels "
            f"and matches the browser viewport 1:1. Pixel (0,0) is the TOP-LEFT corner; "
            f"pixel ({viewport_width - 1},{viewport_height - 1}) is the BOTTOM-RIGHT corner. "
            "All pixel_x/pixel_y values you return MUST be integers within these bounds.\n\n"
            "STEP 1 — DIAGNOSE `page_state` FROM THE SCREENSHOT:\n"
            "  • consent_or_age_gate      — Cookie banner, GDPR popup, or 18+/age verification gate\n"
            "  • ad_or_overlay            — Ad banner, fake close/popup modal, or skip-ad countdown\n"
            "  • facade_or_embed_gate     — Lazy player wrapper / thumbnail with play icon overlay or 'Click to watch/load' facade before an actual <video>/<iframe> loads\n"
            "  • mirror_selection         — Multiple server/mirror/player buttons needing selection\n"
            "  • loading                  — Spinner, buffering indicator, or iframe currently loading\n"
            "  • paused_player            — Real video player is visible and ready, waiting for Play\n"
            "  • playing                  — Video is already visibly playing\n"
            "  • below_fold               — Player or embed area is off-screen / cut off below the fold\n"
            "  • blocked_or_unavailable   — Video deleted, 404, geo-blocked, or Cloudflare block\n\n"
            "STEP 2 — CHOOSE `action_type` FOR THAT STATE:\n"
            "  • dom_click — Best for `facade_or_embed_gate` or `mirror_selection` (e.g. `#player-wrapper .play-button`, `.play-button`, `#overlay_layer`, `.wp-btn-iframe__shortcode`, `.srv`) to trigger JS player mount callbacks via selector WITHOUT tripping coordinate ad hijacks.\n"
            "  • click     — Use for `consent_or_age_gate`, `ad_or_overlay`, `paused_player`, or visual-only buttons inside sandboxed iframes/canvas (via CSS selector or center pixel_x/pixel_y).\n"
            "  • wait      — Use for `loading` (spinner/buffering already in progress; do not interrupt).\n"
            "  • scroll    — Use for `below_fold` when the video player is lower on the page.\n"
            "  • done      — Use for `playing` when the main video is already active.\n"
            "  • abort     — Use ONLY when `blocked_or_unavailable` confirms no video can load.\n\n"
            "INTERACTION TIERS FOR CLICK TARGETS:\n"
            "1. Use the ACCESSIBILITY TREE or INTERACTIVE HTML to find the most specific CSS selector (`action_selector`).\n"
            "2. Leave `pixel_x`/`pixel_y` null whenever `action_selector` identifies the element.\n"
            "3. Only provide `pixel_x`/`pixel_y` when you see a button in the screenshot (e.g. inside an isolated iframe/canvas) that has no usable selector.\n\n"
            "Return ONLY valid JSON — no markdown, no <think> block, no extra text:\n"
            '{"page_state": "one state above", '
            '"action_type": "dom_click|click|wait|scroll|done|abort", '
            '"action_selector": "selector or null", '
            '"pixel_x": null, "pixel_y": null, '
            '"reason": "one short sentence explaining what the screenshot shows and why this action fits"}'
            + state_section
            + aria_section
            + "\nINTERACTIVE HTML:\n"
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
