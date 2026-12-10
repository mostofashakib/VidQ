# VidQ

VidQ finds and downloads any video with AI agents, then lets you edit it locally. It searches, downloads, converts, combines, translates, trims and enhances videos from one self-hosted web app.

## Install

You need:

- Python 3.10+
- Node.js 24+ for `agent-browser` (Node 18+ is enough with `SKIP_AGENT_BROWSER=1`)
- macOS or Linux
- At least one LLM provider for the Download, Search and Translate agents
- Google Chrome, if you use the `patchright` browser provider

Then run:

```bash
git clone https://github.com/mostofashakib/VidQ.git
cd VidQ
./setup.sh
```

The setup script installs:

- system tools it knows how to install (`curl`, `unzip`, Node.js and npm)
- `uv`, if it's missing
- backend Python packages from `backend/requirements.txt`
- backend test packages from `backend/requirements-dev.txt`
- Playwright Chromium
- `agent-browser` and its managed Chrome
- Playwright's Linux system libraries, on Linux
- frontend packages from `frontend/package-lock.json`
- the Real-ESRGAN ncnn and Python backends for Enhance
- Real-ESRGAN and (when Modal is not configured) local SeedVR2 restoration weights
- `backend/.env`, copied from `backend/.env.example` if it doesn't exist yet

Set any of these to `1` to change what setup does:

- `SKIP_SYSTEM_DEPS` skips system packages and prints install instructions instead.
- `SKIP_REAL_ESRGAN` skips the ncnn Enhance backend.
- `SKIP_PYTHON_REALESRGAN` skips the Python Real-ESRGAN backend.
- `SKIP_SEEDVR2` skips local SeedVR2 setup.
- `FORCE_LOCAL_SEEDVR2` installs local SeedVR2 weights even when Modal credentials are present.
- `SKIP_PLAYWRIGHT` skips the Chromium download.
- `SKIP_AGENT_BROWSER` skips `agent-browser`. Downloads then use Playwright's Chromium.
- `SKIP_PLAYWRIGHT_SYSTEM_DEPS` skips Playwright's Linux system packages.
- `FORCE_INSTALL` reinstalls everything setup manages.

For example:

```bash
SKIP_REAL_ESRGAN=1 ./setup.sh
```

## Quick start

```bash
./run.sh
```

Then open http://localhost:3000.

`./run.sh` runs setup, starts FastAPI on port `8000` and starts Next.js on port `3000`. On startup, the backend automatically prunes stale checkpoints and expired temporary files while keeping saved library videos and valid resumable checkpoints intact. If nvm is installed, `./run.sh` switches the frontend to Node 22 first. Skip setup on later runs with `SKIP_SETUP=1 ./run.sh`, and stop the app with `Ctrl+C`.

## Configuration

Settings live in `backend/.env`.

A minimal local config:

```env
DATABASE_URL=sqlite:///./videos.db
CORS_ORIGINS=http://localhost:3000
BASE_URL=http://localhost:8000
```

To run the LLMs locally with Ollama (or point to a remote Ollama server):

```env
LLM_PROVIDER=ollama
TRANSLATE_LLM_PROVIDER=ollama
OLLAMA_HOST=http://127.0.0.1:11434
OLLAMA_MODEL=bonsai-2:4b
```

To use hosted LLMs or an OpenAI-compatible inference gateway:

```env
OPENAI_API_KEY=
OPENAI_BASE_URL=
ANTHROPIC_API_KEY=
OPENROUTER_API_KEY=
OPENROUTER_MODEL=google/gemma-4-31b-it:free
```

Each provider's model is configurable. These are the defaults:

```env
OPENAI_MODEL=gpt-4o
CLAUDE_MODEL=claude-haiku-4-5-20251001
```

Leave `LLM_PROVIDER` blank to enable automatic fallback across all configured providers (`Ollama` → `OpenAI` → `Anthropic` → `OpenRouter`). Note that Download navigation requires a **vision-capable** model.

To put the app behind a password:

```env
AUTH_ENABLED=true
APP_PASSWORD=change-me
```

### Download browser

```env
BROWSER_PROVIDER=agent-browser
BROWSER_HEADLESS=true
PROXY_URLS=http://user:pass@host:port,socks5://host2:port2
```

`BROWSER_PROVIDER` picks the browser that Download drives:

- `agent-browser` is the default. VidQ attaches to its Chrome session over CDP, so the network interception and recording code works unchanged. If it fails to start, VidQ falls back to Playwright's bundled Chromium.
- `patchright` drives your installed Google Chrome through a driver that hides automation signals. Use it for sites behind interactive Cloudflare checks, which reject the other two. It needs Google Chrome installed, so the Docker image stays on `agent-browser`.
- `playwright` uses the bundled Chromium directly.

All three run headless by default. `BROWSER_HEADLESS=false` opens a visible window for debugging (with `patchright`, the window opens off-screen). Whichever browser runs, VidQ sends its real user agent. A made-up one that doesn't match the engine gets blocked.

`PROXY_URLS` is a comma-separated proxy pool. When Cloudflare challenges a page, VidQ retries through random proxies from the pool, moving on whenever one fails to connect. The last attempt always goes direct.

### Search

```env
SEARCH_SAFE_SEARCH=off
```

`SEARCH_SAFE_SEARCH` sets the safe-search level for the search engines that Search drives in the browser: `off` (the default), `moderate` or `strict`. Search uses the same browser and LLM settings as Download.

### Security & malware protection

```env
MALWARE_SCAN_ENABLED=true
CLAMAV_MODE=auto
```

Every downloaded, uploaded, checkpointed, or proxied media file goes through multi-layer threat checks in `backend/app/services/file_security.py` and `backend/app/services/url_safety.py`:

- **SSRF & header filtering:** Rejects private/loopback external URLs, dangerous executable/installer/script extensions (`.exe`, `.dmg`, `.pkg`, `.sh`, `.bat`, `.ps1`, `.lnk`, `.apk`, `.html`, double extensions, etc.), and unsafe `Content-Type` / `Content-Disposition` headers before writing bytes.
- **Leading magic-byte allowlist:** Inspects the first streamed bytes immediately and aborts if a binary executable (`MZ`, `ELF`, `Mach-O`, `XAR`), archive (`PK`, `RAR`, `7z`), PDF, or script/HTML payload arrives — requiring an authentic video/audio container header (`ftyp` MP4/MOV, WebM/MKV, FLV, Ogg, RIFF, MPEG-TS/PS, MP3/FLAC).
- **Container & polyglot inspection:** Walks ISO-BMFF MP4 box headers to block malformed atoms, trailing appended payloads, and embedded scripts/binaries inside metadata/padding boxes, and scans trailing bytes on non-MP4 streams.
- **Browser & extractor hardening:** Scraping contexts enforce `accept_downloads=False` with automatic cancellation/deletion of any unsolicited page `download` events, and `yt-dlp` runs with `--no-exec` and `--proto +https,+http,-file,-ftp`.
- **Optional ClamAV CLI scan:** `CLAMAV_MODE=auto` (default) also runs `clamdscan` or `clamscan` automatically when installed on the host (`required` fails closed if missing; `off` disables CLI scanning).

### Enhance backend

VidQ supports three Enhance restoration strategies (`flashvsr` is the default, and all three are selectable in the UI and API):

- **FlashVSR+ (Base) (`flashvsr`, default):** High-detail, fast streaming diffusion restoration (~2.5x–3x faster than SeedVR2 on the same GPU) running on on-demand Modal GPUs (`A100-80GB` by default) with Triton block-sparse attention and `LavaSR v2` audio restoration.
- **SeedVR2 3B (`seedvr2`):** Alternative one-step diffusion restoration model. Runs on-demand on Modal GPUs when Modal auth is configured (`~/.modal.toml` or `MODAL_TOKEN_ID` + `MODAL_TOKEN_SECRET`), or locally via `SEEDVR2_RUNNER=local`.
- **RealESRGAN x2+ (`realesrgan`, local):** Compression-aware 2× restoration via piped Spandrel PyTorch (`ncnn` fallback), paired with `LavaSR v2` audio enhancement.

```env
ENHANCE_DEFAULT_STRATEGY=flashvsr
FLASHVSR_MODAL_APP_NAME=vidq-flashvsr
FLASHVSR_MODAL_GPU=A100-80GB
FLASHVSR_MODE=base
FLASHVSR_CHUNK_DURATION=20
FLASHVSR_MODAL_MAX_WORKERS=4
FLASHVSR_TEMPORAL_COMPRESSION=4
FLASHVSR_COLOR_CORRECTION=false

SEEDVR2_RUNNER=auto
SEEDVR2_MODAL_APP_NAME=vidq-seedvr2
SEEDVR2_MODAL_GPU=A100-80GB
SEEDVR2_MODAL_BATCH_SIZE=17
SEEDVR2_MODAL_VAE_TILED=false
SEEDVR2_MODAL_MAX_WORKERS=4
SEEDVR2_CHUNK_DURATION=10
ENHANCE_AUTO_CROP=true
ENHANCE_AUDIO_RESTORE=true
ENHANCE_CHECKPOINT_TTL_SECONDS=86400
TEMP_STORAGE_TTL_SECONDS=86400

REAL_ESRGAN_BACKEND=auto
REAL_ESRGAN_BIN=
REAL_ESRGAN_PYTHON=/path/to/backend/.realesrgan-venv/bin/python
REAL_ESRGAN_MODEL_PATH=/path/to/backend/models/realesrgan/RealESRGAN_x2plus.pth
```

To use Modal on-demand GPUs for FlashVSR+ (Base) and SeedVR2, authenticate with `modal token new` (stored outside the repo in `~/.modal.toml`) or export `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` in your shell environment (never commit tokens to git or `.env`), then deploy the workers once (they scale to zero containers when idle so no GPU hours are billed while unused):

```bash
cd backend && .venv/bin/modal deploy modal_flashvsr_app.py
cd backend && .venv/bin/modal deploy modal_seedvr2_app.py
```

## Features

- Search: describe the video you want in plain words and get the 20 best matches from across the web, with a reason for each. Search reads what it finds and searches again, and shows only pages that hold a video. Play any result in the app, send it to Download, or load 20 more.
- Download: paste a link and VidQ finds the video, skips ads and trailers, and saves it. A link to an album page queues every video on it as a separate download.
- Convert: upload a video and get an H.264/AAC MP4 (upscales `< 720p` clips via Real-ESRGAN, keeps smaller `> 720p` originals, and restores low-quality audio).
- Combine: drop in 2 to 20 clips and get one MP4 with crossfades.
- Translate: upload a video and get it back with burned-in English subtitles.
- Trim: upload a video and export the segment you select.
- Enhance: restore low-quality footage using `FlashVSR+ (Base)` (default, Modal GPU), `SeedVR2 3B` (Modal GPU or local), or `RealESRGAN x2+` (local), with automatic letterbox cropping, `48 kHz` audio extension, and resumable per-chunk checkpoints.

Every feature has its own job queue with progress, cancel buttons and download links.

## Dependency notes

### Enhance (FlashVSR+ Base + SeedVR2 3B + RealESRGAN_x2plus + LavaSR v2)

- **FlashVSR+ (`modal_flashvsr_app.py`):** Runs `FlashVSR+ (Base)` on on-demand Modal GPUs (`A100-80GB` by default) using bundled Triton block-sparse attention (`flashvsr_attn`) with a persistent Modal Volume (`vidq-flashvsr-models`) caching weights after the first run and automatic 128-pixel resolution alignment. Scales to zero (`Tasks: 0`) when idle.
- **SeedVR2 (`modal_seedvr2_app.py`):** Runs `SeedVR2 3B` FP16 on on-demand Modal GPUs (`A100-80GB` by default) with a persistent Modal Volume (`vidq-seedvr2-models`) caching weights after the first run. Multi-chunk jobs fan out across up to `FLASHVSR_MODAL_MAX_WORKERS` / `SEEDVR2_MODAL_MAX_WORKERS` containers concurrently.
- **Spandrel 2x + LavaSR v2:** Uses [Spandrel](https://github.com/chaiNNer-org/spandrel) with `RealESRGAN_x2plus` for fast piped restoration (zero PNG disk round-trips, batched MPS/CUDA/CPU inference) and [LavaSR v2](https://github.com/ysharma3501/LavaSR) for `48 kHz` audio bandwidth extension (speech denoising is disabled by default to preserve original loudness and clarity; enable explicitly with `--denoise`). `realesrgan-ncnn-vulkan` remains available as a fallback when `REAL_ESRGAN_BACKEND=ncnn` or the Python backend isn't installed.

`./setup.sh` installs the Enhance Python environment into `backend/.realesrgan-venv` and downloads `RealESRGAN_x2plus.pth` into `backend/models/realesrgan/`. Local SeedVR2 installation (`backend/.seedvr2-venv` and `backend/models/seedvr2/`) is skipped automatically when Modal credentials exist unless `FORCE_LOCAL_SEEDVR2=1` is set.

### Whisper

VidQ transcribes locally with `faster-whisper` by default:

```env
TRANSCRIPTION_PROVIDER=faster_whisper
TRANSCRIPTION_MODEL=large-v3-turbo
```

To use OpenAI Whisper instead:

```env
TRANSCRIPTION_PROVIDER=openai_whisper
TRANSCRIPTION_MODEL=whisper-1
OPENAI_API_KEY=sk-...
```

### Playwright

Download needs Chromium for browser automation. Setup installs it with:

```bash
uv run playwright install chromium
```

## Commands

```bash
./setup.sh
./run.sh
./kill.sh
backend/.venv/bin/pytest
cd frontend && npm run build
```

## Project layout

```text
frontend/                    Next.js app
  app/                       Pages for Download, Search, Convert, Combine, Translate, Trim, Enhance
  src/components/            Shared UI

backend/                     FastAPI app
  app/routers/               API routes
  app/services/              Workers, browser automation, media pipelines
  tests/                     Backend tests

setup.sh                     One-command setup, including the macOS Real-ESRGAN install
```

## Architecture

VidQ is a local full-stack app:

```text
Browser UI
  ↓
Next.js app routes
  ↓
FastAPI routers
  ↓
Background worker queues
  ↓
Media tools, browser automation, LLM providers and local storage
```

- Frontend: Next.js App Router pages in `frontend/app` handle upload forms, progress polling, cancelling, playback and downloads.
- API: FastAPI routers in `backend/app/routers` validate requests, save uploads, create jobs and report job status.
- Workers: services in `backend/app/services` run the long video tasks outside the request handlers, so the UI stays responsive.
- Queue runtime: shared helpers keep job state, cancellation, cleanup and the global concurrency limit in one place.
- Media: `imageio-ffmpeg`, `yt-dlp`, `agent-browser`, Patchright and Playwright do the downloading, probing, converting, trimming, combining, subtitling and final MP4 output.
- AI: Download uses LLM-guided browser navigation and the ComputerUse engine. Search uses an LLM to plan queries and score results. Translate uses Whisper plus an LLM. Enhance uses FlashVSR+ (Base) on Modal GPU, SeedVR2 3B (Modal GPU or local fallback), Real-ESRGAN x2+, and LavaSR v2.
- Storage: SQLite holds saved video metadata. Generated files live in `backend/temp_storage`, and FastAPI serves them back.

## How it's built

- Convert saves the upload, transcodes it to H.264/AAC 1280×720 MP4 with padding to keep the aspect ratio, and adds the result to the uploaded video library.
- Combine takes the clips in order and runs a single ffmpeg pass to a 720p MP4, padded the same way.
- Translate extracts the audio, transcribes it locally with `faster-whisper` or with OpenAI Whisper, translates the text, builds subtitles and burns them in.
- Trim takes start and end timestamps from the UI, and ffmpeg exports that segment.
- Enhance splits videos into checkpointed chunks, restores them with `FlashVSR+ (Base)` (default, via Modal GPU), `SeedVR2 3B` (via Modal GPU or local fallback), or `RealESRGAN_x2plus` (local), and stitches video and audio back together. Interrupted/failed jobs can resume until their TTL expires.
- Setup installs the Python, Node, browser, frontend, backend and Enhance dependencies, so a fresh clone starts with `./run.sh`.

Download is more involved, so it gets its own section.

## How downloading works

When you submit a link, the backend first fetches the page's plain HTML and checks whether it's an album. If the HTML lists one or more video players with direct files, each one becomes its own job, titled "Album title (2/3)" and using the player's poster as the thumbnail. Each file downloads with the page as `Referer`, because album media hosts refuse requests without it. Players inside ad containers and looping hover previews don't count. A lone video also has to be reachable this way, or the link goes through the regular pipeline. Pages built with JavaScript go through the regular pipeline too.

Each job then tries these stages in order and stops at the first one that works:

1. Player-config scripts, direct files and minimal embed pages download directly with `ffmpeg`, `yt-dlp`, or sequential `httpx` streaming (with `Range:` resume for rate-paced EOF-`moov` MP4s).
2. `yt-dlp` tries the page.
3. The browser opens the page (with unsolicited browser downloads blocked), gets past Cloudflare if needed (rotating proxies, then clicking through the challenge), uses Vision LLM navigation mapping and the Eyes-and-Hands interaction loop to clear obstacles and capture every media URL the page loads, then downloads the main stream using the browser session's cookies.
4. If no direct stream downloads, the Eyes-and-Hands agent drives playback to fullscreen and records either in-page via `MediaRecorder` (transferred directly via `Blob.slice` evaluation rather than `<a download>`) or via CDP Screencast when cross-origin restrictions block `captureStream()`.
5. Long recordings (`> 1800s` / 30 minutes) have no fixed maximum cap and persist incremental `30`-minute MP4 segments under `backend/temp_storage/checkpoints/` (short videos `<= 30m` skip checkpoints cleanly), allowing interrupted or failed downloads to resume from their last timestamp via `POST /queue/{job_id}/resume` or the UI **Resume** button. Finished downloads are scanned and verified by `file_security.py` before serving.

VidQ keeps a browser profile in `BROWSER_PROFILE_DIR` between sessions, so sites see a returning visitor rather than a fresh browser every time.

### Picking the main video

A page loads lots of video besides the one you want: pre-rolls, floating ad sliders, hover previews in the related grid, trailers. VidQ scores every URL against evidence from the page. A URL is trusted when it matches the JSON-LD `contentUrl`, plays in the largest player outside any ad container, or contains the page's numeric video ID (`/video/90563/...` gives `90563`). URLs inside ad containers (class or id names like `ads`, `sponsor`, `promo`, `banner` or `preroll`) and URLs on known ad networks get rejected outright.

When the page names its video, only trusted URLs get tried. If they're all blocked, VidQ moves on to the next stage instead of grabbing some other clip.

Trailers are harder than ads. They're the same content cut shorter, and they often share the real video's ID and host. VidQ checks three things:

1. Names. A file with `trailer`, `preview`, `teaser`, `sample` or `clip` in its path, label or container is dropped when a file without those words exists.
2. Length. Before downloading anything, ffmpeg reads each file's header (about a second per file) to get its length. A file under half the length the page states is a trailer.
3. Rivals. Files that share the page's video ID are tried longest first.

If every file turns out to be a trailer, the job fails with "Only a trailer is available on this page" instead of saving one. A finished download goes through the same length check. When the page states no length, a short clip (under 60 seconds) from an untrusted URL counts as an ad.

## How search works

Search turns a description into videos you watch or download. It works in rounds: search, read what came back, then search again with what it learned. A search runs in the background while the page polls for progress, so each step shows as it happens: planning, searching, ranking, checking for video pages, searching again and checking for duplicates.

1. Planning. Your description is always the first query, exactly as you typed it. The LLM adds up to 4 rewordings that keep every name and term you wrote. It never adds a genre, format or topic you didn't mention, so a search for two people's names doesn't turn into a search for documentaries about them.
2. Searching. Each round runs the queries that are furthest behind on every source at once. A new query starts at page 1 and catches up before older queries turn the page. YouTube and Bilibili go through `yt-dlp`'s built-in search. DuckDuckGo, Brave and Bing video results load in a headless browser. VidQ reads DuckDuckGo's and Brave's outbound links, so it doesn't depend on their markup, and reads the JSON Bing keeps on each result card. Before reading a page, VidQ strips scripts, styles, frames, page chrome, hidden elements, ad containers and every attribute except links, titles and image sources. Only results that show a length count, which drops each engine's own promo links. A failing source gets skipped, and a query that finds nothing new is dropped.
3. Ranking. Results whose titles share the most words with your description go to the LLM first, in batches of 20 (up to 60 per round). It scores every one from 0 to 3, and only scores of 2 or 3 show up. A match needs every name you gave, spelled the same, while synonyms count ("siblings" matches "brother and sister"). If the LLM is down, results come back in source order and the page says so.
4. Video pages only. A result `yt-dlp` search returned is a video. Every other match gets its page fetched once, and it stays only when the page declares a video (a schema.org VideoObject, OpenGraph or Twitter video tags) or carries a player (a media link in a player script, packed scripts included, or an embedded player frame). Articles, galleries, listing pages, forum threads and dead links drop out. A page that refuses the check, like a paywall or a bot wall, stays, since many real video sites block plain fetches.
5. Searching again. The LLM reads the titles of the best matches so far and writes up to 3 follow-up queries with the exact names, series, channels and spellings they use. The first page always runs one follow-up round before showing anything, so a better match found by a follow-up can take the top spot. Later rounds plan follow-ups whenever the matches can't fill a page, up to 12 queries per search.
6. Ordering. Results sort by a simplified PageRank. Every result list (one source answering one query) votes for its results, and a vote counts less the lower a result sits: 1 / (10 + position). Copies of one video pool their votes. The LLM's score decides first, and votes order results that share a score, so the most relevant matches lead and the most widely found come first within them.
7. Paging. Each page shows 20 results you haven't seen. "More results" serves ranked matches first and runs more rounds only when those run out, until no query finds anything new.

### Duplicates

The same video turns up at several addresses, often under different titles. VidQ treats two results as one video when any of these match:

1. The address, after removing tracking parameters, `www.` and `m.` prefixes, and search-engine redirect wrappers.
2. The video ID. `yt-dlp`'s URL patterns map every form of a link (`watch?v=`, `youtu.be`, `/shorts/`) to one ID without a network call.
3. Length and title. Results on different sites within 3 seconds of each other, whose titles share at least 3 distinctive words and half the words of the shorter title.
4. The picture. Results on different sites within 2 seconds of each other get their frames compared before the second one shows. ffmpeg reads one frame at a quarter, half and three quarters of the way through each video and shrinks it to a 64-bit fingerprint. Two matching frames, with none that clearly differs, mean the same video. Re-encodes, resizing and watermarks change a few bits of a fingerprint, while different footage changes about half.

On a single site, matching titles and lengths count as separate uploads. Every check covers the current page and every result shown before it.

### Playing results

Play opens a player in the app. The backend resolves the result with `yt-dlp`, preferring an H.264 file over an HLS stream so every browser plays it, and checks that the site serves the first bytes. The backend then relays the stream with the headers and cookies the site expects, and passes byte ranges through so seeking works. HLS playlists get their segment links rewritten to point at the backend, and the player loads them with `hls.js`.

When the site refuses the stream, VidQ looks for the page's oEmbed link and shows the site's own embedded player instead. YouTube videos often play this way. When neither works, the player offers a link to open the video on the site.

The relay only fetches the stream it resolved and the parts its playlists list, and every redirect goes through the same safe-URL check as the rest of the app. A `<video>` element has no way to send a login token, so the stream link uses a random ID that expires after an hour.

### Enhance

Enhance restores video and audio with automatic border cleanup and resumable per-chunk checkpoints:

1. Extract the audio track and restore high-frequency bandwidth to 48 kHz with LavaSR v2 (preserving original speech loudness and clarity; falling back to original audio if unavailable).
2. Auto-detect and crop significant black letterbox/pillarbox borders (`ENHANCE_AUTO_CROP=true`), then target `720p` for SD sources (`128`-pixel aligned on `flashvsr`, e.g. `1408x768`, capped at `1080p` for diffusion models and `2160p` for Real-ESRGAN).
3. Split the video into chunks (`20s` for `flashvsr`, `10s` for `seedvr2`, `60s` for `realesrgan`) and process remaining chunks in parallel across Modal `A100-80GB` containers (for `flashvsr` and remote `seedvr2`) or locally (piped Spandrel `RealESRGAN_x2plus` with `realesrgan-ncnn-vulkan` fallback).
4. Atomically persist each finished chunk to `backend/temp_storage/checkpoints/<key>/` with a configurable TTL (`ENHANCE_CHECKPOINT_TTL_SECONDS`, default `86400s`). Incomplete jobs can resume from completed chunks via `POST /enhance-jobs/{job_id}/resume` or the UI **Resume** button; on startup, FastAPI prunes all stale checkpoints and expired temporary artifacts past `TEMP_STORAGE_TTL_SECONDS`.
5. Reassemble the chunks in order, mux the restored audio back in, and remove the finished checkpoint directory.

Chunking keeps disk use bounded on long videos, TTL checkpointing makes long GPU runs resilient to restarts, and the shared worker semaphore stops one Enhance job from starving the rest of the queue.

## The ComputerUse fallback

A lot of sites fight automated downloads. `yt-dlp`, `curl` and stream sniffers fail on players built as client-side state machines, single-page video apps, encrypted blob streams and Cloudflare Turnstile checks. When VidQ fails to intercept a stream, it has to drive the player the way a person would. That's the hardest part of the project, because sites set traps:

- Overlays. Invisible click-jackers, fake play buttons, cookie walls and age gates sit on top of the video. A naive click opens a popup, an ad redirect or a page reload instead of playing the video.
- Iframes. Players often live in nested cross-origin iframes, out of reach for `document.querySelector`.
- Unstable markup. Some players rename their CSS classes on every deploy. Others draw their controls on a canvas, with no DOM elements at all.
- Popups and navigation. Clicking a player fires `alert()` or `confirm()` dialogs, opens new tabs or navigates away from the page.

### How Eyes-and-Hands handles it

Browser interaction goes through the state graph in `backend/app/services/scraper/playback_graph.py` paired with `ComputerUse` pointer/keyboard tools in `backend/app/services/scraper/computer_use.py`:

1. **Non-UI fast kicks:** If the video is already playing via autoplay or starts immediately from `MediaSession` / `video.play()` DOM APIs, no UI clicks are needed.
2. **Observe with Eyes:** Whenever an obstacle blocks playback (cookie/age gates, ad overlays, fake close icons, click-facade wrappers, hover bars, buffering, pre-roll countdowns), `node_inspect_page` captures the current viewport screenshot, visible on-screen clickable coordinates, ad-vs-feature `<video>` telemetry, ARIA snapshot, compact HTML, and prior failed targets, and asks the vision LLM what is on screen right now.
3. **Act with Hands:** `ComputerUse` dispatches smooth cursor moves (`mouse.move(..., steps=8)`), physical clicks, double-clicks, hovers, keyboard presses (`Escape`, `Space`, etc.), scrolls, browser `back` navigation, waits for pre-roll countdowns, or targeted `dom_click` actions for pointer-hijacking facades. Repeated dead click targets are rejected and escalated with deeper reasoning (`think=True`).
4. **Re-observe on every unexpected event:** Popup windows/tabs are closed immediately by `PlaybackListenerScope`, cross-origin ad redirects trigger `go_back()`, and every intermediate overlay or pre-roll transition returns straight to Vision inspection instead of blindly looping hardcoded CSS selectors. The same Eyes-and-Hands recovery and listener scope protect active recordings during `MediaRecorder` and CDP Screencast monitoring.

## License

MIT. See [LICENSE](LICENSE).

Built by [Mostofa Shakib](https://www.mostofashakib.com).
