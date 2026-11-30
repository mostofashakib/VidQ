"""Client helper to run SeedVR2 chunks on Modal on-demand GPUs."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("ModalSeedVR2")


def modal_auth_available() -> bool:
    """True when the modal SDK is installed and Modal token/env auth exists."""
    try:
        import modal  # noqa: F401
    except ImportError:
        return False

    if os.getenv("MODAL_TOKEN_ID") and os.getenv("MODAL_TOKEN_SECRET"):
        return True
    return Path.home().joinpath(".modal.toml").is_file()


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
    import modal
    import modal.exception

    fn = modal.Function.from_name(app_name, function_name)
    if gpu:
        fn = fn.with_options(gpu=gpu)

    chunk_bytes = Path(chunk_path).read_bytes()
    call = fn.spawn(
        chunk_bytes,
        target_height=target_height,
        dit_model=dit_model,
        batch_size=batch_size,
        vae_tiled=vae_tiled,
    )

    timeout_errors = (TimeoutError, modal.exception.TimeoutError)
    while True:
        if is_cancelled and is_cancelled():
            try:
                call.cancel()
            except Exception:
                pass
            raise InterruptedError("Modal SeedVR2 job cancelled")
        try:
            restored_bytes: bytes = call.get(timeout=1.5)
            break
        except timeout_errors:
            continue

    if not restored_bytes:
        raise RuntimeError("Modal SeedVR2 returned empty video bytes")

    tmp_out = f"{enhanced_chunk}.tmp.mp4"
    Path(tmp_out).write_bytes(restored_bytes)
    os.replace(tmp_out, enhanced_chunk)
