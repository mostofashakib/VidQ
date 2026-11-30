"""Shared Modal GPU RPC helper with cancellation polling and atomic file output."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Optional


def modal_auth_available() -> bool:
    """True when the modal SDK is installed and Modal token/env auth exists."""
    try:
        import modal  # noqa: F401
    except ImportError:
        return False

    if os.getenv("MODAL_TOKEN_ID") and os.getenv("MODAL_TOKEN_SECRET"):
        return True
    return Path.home().joinpath(".modal.toml").is_file()


def run_modal_chunk_job(
    *,
    chunk_path: str,
    enhanced_chunk: str,
    app_name: str,
    function_name: str,
    gpu: str,
    call_kwargs: dict[str, Any],
    error_label: str = "Modal",
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> None:
    """Spawn a Modal function for one chunk, poll for cancellation, and write atomically."""
    import modal
    import modal.exception

    fn = modal.Function.from_name(app_name, function_name)
    if gpu:
        fn = fn.with_options(gpu=gpu)

    chunk_bytes = Path(chunk_path).read_bytes()
    call = fn.spawn(chunk_bytes, **call_kwargs)

    timeout_errors = (TimeoutError, modal.exception.TimeoutError)
    while True:
        if is_cancelled and is_cancelled():
            try:
                call.cancel()
            except Exception:
                pass
            raise InterruptedError(f"{error_label} job cancelled")
        try:
            restored_bytes: bytes = call.get(timeout=1.5)
            break
        except timeout_errors:
            continue

    if not restored_bytes:
        raise RuntimeError(f"{error_label} returned empty video bytes")

    tmp_out = f"{enhanced_chunk}.tmp.mp4"
    Path(tmp_out).write_bytes(restored_bytes)
    os.replace(tmp_out, enhanced_chunk)
