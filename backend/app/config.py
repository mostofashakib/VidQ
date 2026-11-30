import logging
import os
from pathlib import Path
from dotenv import load_dotenv

# Load env file once globally
env_path = Path(__file__).parent.parent / '.env'
load_dotenv(dotenv_path=env_path)

logger = logging.getLogger("Config")


def _get_bool_env(name: str, default: bool) -> bool:
    """Parse a boolean env var without turning typos into unsafe behavior."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default

    normalized = raw_value.lower().strip()
    if normalized in ("true", "1", "yes", "on"):
        return True
    if normalized in ("false", "0", "no", "off"):
        return False

    logger.warning("Invalid %s=%r; using default %s", name, raw_value, default)
    return default


def _get_choice_env(name: str, choices: tuple[str, ...], default: str) -> str:
    """Read an env var that must be one of `choices` (case-insensitive)."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default

    normalized = raw_value.lower().strip()
    if normalized in choices:
        return normalized

    logger.warning("Invalid %s=%r; using default %s", name, raw_value, default)
    return default


class Settings:
    def __init__(self):
        self.app_password: str = os.getenv("APP_PASSWORD", "")
        self.database_url: str = os.getenv("DATABASE_URL", "")
        self.cors_origins: str = os.getenv("CORS_ORIGINS", "")
        self.openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
        self.anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
        self.openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")
        self.openrouter_model: str = os.getenv("OPENROUTER_MODEL", "google/gemma-4-31b-it:free")
        # Model names for each provider — override via env var to switch without code changes
        self.openai_base_url: str = os.getenv("OPENAI_BASE_URL", "").strip()
        self.openai_model: str = os.getenv("OPENAI_MODEL", "gpt-4o").strip()
        self.claude_model: str = os.getenv("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
        # HTTP-Referer sent to OpenRouter so usage is attributed correctly
        self.openrouter_site_url: str = os.getenv("OPENROUTER_SITE_URL", "https://vidq.app")
        self.auth_enabled: bool = os.getenv("AUTH_ENABLED", "False").lower() in ("true", "1", "yes")
        # LLM provider selection: "ollama" | "openai" | "anthropic" | "openrouter" | "" (auto-fallback chain)
        self.llm_provider: str = os.getenv("LLM_PROVIDER", "ollama").lower().strip()
        self.translate_llm_provider: str = os.getenv("TRANSLATE_LLM_PROVIDER", self.llm_provider).lower().strip()
        self.ollama_host: str = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
        self.ollama_model: str = os.getenv("OLLAMA_MODEL", "bonsai-2:4b")

        # Transcription adapter for the Translate feature
        # Options: faster_whisper (default, local) | openai_whisper
        self.transcription_provider: str = os.getenv("TRANSCRIPTION_PROVIDER", "faster_whisper")
        self.transcription_model: str = os.getenv("TRANSCRIPTION_MODEL", "large-v3-turbo")
        # Local directory where faster-whisper stores downloaded model weights.
        # Model is downloaded once on first use; every subsequent restart loads from disk.
        default_model_dir = str(Path(__file__).parent.parent / "models" / "whisper")
        self.whisper_model_dir: str = os.getenv("WHISPER_MODEL_DIR", default_model_dir)

        # Determine the temp storage directory path
        default_storage = str(Path(__file__).parent.parent / "temp_storage")
        self.temp_storage_dir: str = os.getenv("TEMP_STORAGE_DIR", default_storage)

        # Real-ESRGAN ncnn executable used by the Enhance feature.
        # Set this when the binary is installed outside PATH, for example:
        # REAL_ESRGAN_BIN=/opt/homebrew/bin/realesrgan-ncnn-vulkan
        self.real_esrgan_bin: str = os.getenv("REAL_ESRGAN_BIN", "").strip()
        # Enhance backend selection: auto | ncnn | python
        self.real_esrgan_backend: str = os.getenv("REAL_ESRGAN_BACKEND", "auto").lower().strip()
        self.real_esrgan_python: str = os.getenv("REAL_ESRGAN_PYTHON", "").strip()
        self.real_esrgan_model_path: str = os.getenv("REAL_ESRGAN_MODEL_PATH", "").strip()
        # Local speech denoising + 48 kHz bandwidth extension (LavaSR v2)
        self.enhance_audio_restore: bool = _get_bool_env("ENHANCE_AUDIO_RESTORE", default=True)

        # Base URL for generating self-referencing URLs (e.g. temp_storage links)
        self.base_url: str = os.getenv("BASE_URL", "http://localhost:8000")

        # All browser providers run headless unless explicitly overridden.
        # BROWSER_HEADLESS=false enables a visible window for local debugging.
        self.browser_headless: bool = _get_bool_env("BROWSER_HEADLESS", default=True)
        # Browser adapter: agent-browser is the default; direct Playwright is the
        # compatibility fallback and can also be selected explicitly.
        self.browser_provider: str = os.getenv("BROWSER_PROVIDER", "agent-browser").lower().strip()
        self.agent_browser_command: str = os.getenv("AGENT_BROWSER_COMMAND", "agent-browser").strip()
        # Persistent browser profile: cookies/localStorage saved here and reloaded each session
        # so the browser looks like a returning human visitor rather than a fresh bot.
        default_profile = str(Path(__file__).parent / "browser_profile")
        self.browser_profile_dir: str = os.getenv("BROWSER_PROFILE_DIR", default_profile)

        # Proxy pool for Cloudflare evasion. Comma-separated list of proxy URLs.
        # Format: http://user:pass@host:port  or  socks5://host:port
        # Leave empty to run without a proxy. On CF detection the pipeline rotates
        # to a fresh proxy + clears cookies so the site sees a new IP each attempt.
        raw_proxies = os.getenv("PROXY_URLS", "")
        self.proxy_urls: list[str] = [p.strip() for p in raw_proxies.split(",") if p.strip()]

        # Safe-search level sent to the browser-driven search engines.
        self.search_safe_search: str = _get_choice_env(
            "SEARCH_SAFE_SEARCH", ("off", "moderate", "strict"), default="off"
        )

        # Optional SearXNG instance URL for aggregated privacy/alternative web search
        self.searxng_url: str = os.getenv("SEARXNG_URL", "").strip().rstrip("/")

        if not self.database_url:
            raise ValueError("Missing required environment variable: DATABASE_URL")
settings = Settings()

def get_settings() -> Settings:
    return settings
