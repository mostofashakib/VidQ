"""Pure domain logic for video enhancement strategy selection, scaling, and chunk planning."""
from __future__ import annotations

import signal
from dataclasses import dataclass
from typing import Any, Optional

VALID_ENHANCE_STRATEGIES = ("flashvsr", "seedvr2", "realesrgan")


class CancelledError(Exception):
    """Raised internally when an enhance job is cancelled mid-flight."""


class SubprocessError(RuntimeError):
    """Raised when an external media/upscaler subprocess fails."""

    def __init__(self, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(format_subprocess_failure(returncode, stderr))


@dataclass(frozen=True)
class ChunkExecutionPlan:
    """Concurrency and inference settings resolved for a job's pending chunks."""

    chunk_workers: int
    seedvr2_batch_size: int
    seedvr2_vae_tiled: bool


def normalize_strategy(strategy: Optional[str], default: Optional[str] = None) -> str:
    """Validate and normalize an enhance strategy name."""
    if strategy is None or not str(strategy).strip():
        if default is None:
            from app.config import get_settings

            return get_settings().enhance_default_strategy
        return default

    normalized = str(strategy).lower().strip()
    if normalized not in VALID_ENHANCE_STRATEGIES:
        raise ValueError(
            f"Unsupported enhance strategy {strategy!r}; choose from {', '.join(VALID_ENHANCE_STRATEGIES)}"
        )
    return normalized


def target_enhance_height(height: int, strategy: str = "realesrgan") -> int:
    """Compute even output height; SD videos target 720p to cap diffusion/VAE compute."""
    if strategy in ("seedvr2", "flashvsr"):
        target_height = 720 if height <= 720 else min(height, 1080)
    elif height < 720:
        target_height = 720
    elif height >= 2160:
        target_height = height
    else:
        target_height = min(height * 2, 2160)

    if target_height % 2 != 0:
        target_height += 1
    return target_height


def flashvsr_target_dimensions(
    src_width: int,
    src_height: int,
    desired_height: int,
) -> tuple[int, int]:
    """Compute 128-aligned (width, height) preserving input aspect ratio."""
    target_h = max(128, int(round(desired_height / 128.0) * 128))
    aspect = (src_width / src_height) if (src_width > 0 and src_height > 0) else (16.0 / 9.0)
    target_w = max(128, int(round((target_h * aspect) / 128.0) * 128))
    return target_w, target_h


def resolve_strategy_chunk_duration(
    strategy: str,
    settings: Any,
    *,
    fallback_duration: int,
) -> int:
    """Return configured chunk length in seconds for the selected restoration strategy."""
    if strategy == "flashvsr":
        return settings.flashvsr_chunk_duration
    if strategy == "seedvr2":
        return settings.seedvr2_chunk_duration
    return fallback_duration


def resolve_execution_plan(
    strategy: str,
    *,
    seedvr2_runner: str,
    pending_count: int,
    settings: Any,
    max_local_workers: int,
) -> ChunkExecutionPlan:
    """Compute parallel worker count and SeedVR2 batch/tiling options for pending chunks."""
    safe_pending = max(1, pending_count)
    if strategy == "flashvsr":
        return ChunkExecutionPlan(
            chunk_workers=min(settings.flashvsr_modal_max_workers, safe_pending),
            seedvr2_batch_size=settings.seedvr2_batch_size,
            seedvr2_vae_tiled=settings.seedvr2_vae_tiled,
        )
    if strategy == "seedvr2":
        is_modal = seedvr2_runner == "modal"
        return ChunkExecutionPlan(
            chunk_workers=min(settings.seedvr2_modal_max_workers, safe_pending) if is_modal else 1,
            seedvr2_batch_size=settings.seedvr2_modal_batch_size if is_modal else settings.seedvr2_batch_size,
            seedvr2_vae_tiled=settings.seedvr2_modal_vae_tiled if is_modal else settings.seedvr2_vae_tiled,
        )
    return ChunkExecutionPlan(
        chunk_workers=min(max_local_workers, safe_pending),
        seedvr2_batch_size=settings.seedvr2_batch_size,
        seedvr2_vae_tiled=settings.seedvr2_vae_tiled,
    )


def format_subprocess_failure(returncode: int, stderr: str) -> str:
    """Format a concise subprocess failure message including signal name when applicable."""
    stderr_tail = stderr[-300:].strip()
    if returncode < 0:
        signal_number = -returncode
        try:
            signal_name = signal.Signals(signal_number).name
        except ValueError:
            signal_name = f"signal {signal_number}"
        message = f"Subprocess crashed ({signal_name})"
    else:
        message = f"Subprocess failed (rc={returncode})"

    if stderr_tail:
        return f"{message}: {stderr_tail}"
    return message


def is_process_segfault(returncode: int) -> bool:
    return returncode in (-signal.SIGSEGV, 128 + signal.SIGSEGV)


def is_invalid_tilesize_error(stderr: str) -> bool:
    return "invalid tilesize argument" in stderr.lower()
