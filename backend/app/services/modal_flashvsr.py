"""Client helper to run FlashVSR+ chunks on Modal on-demand GPUs."""
from __future__ import annotations

from typing import Callable, Optional

from app.services.modal_client import modal_auth_available, run_modal_chunk_job

__all__ = ["modal_auth_available", "run_modal_flashvsr_chunk"]


def run_modal_flashvsr_chunk(
    *,
    chunk_path: str,
    enhanced_chunk: str,
    app_name: str,
    function_name: str,
    gpu: str,
    width: int,
    height: int,
    mode: str = "base",
    temporal_compression: int = 4,
    color_correction: bool = False,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> None:
    """Upload a chunk to Modal FlashVSR+, wait with cancellation polling, and write atomically."""
    run_modal_chunk_job(
        chunk_path=chunk_path,
        enhanced_chunk=enhanced_chunk,
        app_name=app_name,
        function_name=function_name,
        gpu=gpu,
        call_kwargs={
            "width": width,
            "height": height,
            "mode": mode,
            "temporal_compression": temporal_compression,
            "color_correction": color_correction,
        },
        error_label="Modal FlashVSR+",
        is_cancelled=is_cancelled,
    )
