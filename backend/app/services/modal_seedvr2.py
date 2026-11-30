"""Client helper to run SeedVR2 chunks on Modal on-demand GPUs."""
from __future__ import annotations

from typing import Callable, Optional

from app.services.modal_client import modal_auth_available, run_modal_chunk_job

__all__ = ["modal_auth_available", "run_modal_seedvr2_chunk"]


def run_modal_seedvr2_chunk(
    *,
    chunk_path: str,
    enhanced_chunk: str,
    app_name: str,
    function_name: str,
    gpu: str,
    target_height: int,
    dit_model: str,
    batch_size: int,
    vae_tiled: bool,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> None:
    """Upload a chunk to Modal GPU, wait with cancellation polling, and write atomically."""
    run_modal_chunk_job(
        chunk_path=chunk_path,
        enhanced_chunk=enhanced_chunk,
        app_name=app_name,
        function_name=function_name,
        gpu=gpu,
        call_kwargs={
            "target_height": target_height,
            "dit_model": dit_model,
            "batch_size": batch_size,
            "vae_tiled": vae_tiled,
        },
        error_label="Modal SeedVR2",
        is_cancelled=is_cancelled,
    )
