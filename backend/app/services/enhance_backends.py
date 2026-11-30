"""Adapter station for resolving and executing enhancement backends per chunk."""
from __future__ import annotations

import glob
import logging
import os
import shutil
from pathlib import Path
from typing import Callable, Optional

from app.services.audio_restore import resolve_enhance_python
from app.services.enhance_strategies import (
    CancelledError,
    SubprocessError,
    is_invalid_tilesize_error,
    is_process_segfault,
)
from app.services.ffmpeg_utils import ProcessRunResult
from app.services.video_utils import (
    build_spandrel_pipe_command,
    resolve_enhance_model_path,
    spandrel_runner_path,
)
from app.services.worker_runtime import cleanup_paths

logger = logging.getLogger("EnhanceBackends")

CmdRunner = Callable[[list[str]], ProcessRunResult]
IsolatedCmdRunner = Callable[[list[str], str], ProcessRunResult]


def real_esrgan_install_message() -> str:
    return (
        "Real-ESRGAN is not configured. Run ./setup.sh, or set "
        "REAL_ESRGAN_BIN for ncnn Vulkan / REAL_ESRGAN_PYTHON and "
        "REAL_ESRGAN_MODEL_PATH for the Python backend."
    )


def python_backend_install_message() -> str:
    return (
        "Real-ESRGAN ncnn Vulkan crashed and the Python backend is not ready. "
        "Run ./setup.sh without SKIP_PYTHON_REALESRGAN=1, then restart ./run.sh."
    )


def flashvsr_install_or_modal_message() -> str:
    return (
        "FlashVSR+ (Base) is not configured. Ensure Modal auth (~/.modal.toml or "
        "MODAL_TOKEN_ID/MODAL_TOKEN_SECRET) and the `modal` SDK are available, "
        "and run `cd backend && .venv/bin/modal deploy modal_flashvsr_app.py`."
    )


def seedvr2_install_or_modal_message() -> str:
    return (
        "SeedVR2 3B is not configured. Ensure Modal auth (~/.modal.toml) + `modal` SDK are available "
        "(and run `modal deploy backend/modal_seedvr2_app.py`), or configure local SEEDVR2_* paths."
    )


def resolve_real_esrgan_bin(configured_path: str = "") -> Optional[str]:
    if configured_path:
        configured = Path(configured_path).expanduser()
        if configured.is_file() and os.access(configured, os.X_OK):
            return str(configured)

    found = shutil.which("realesrgan-ncnn-vulkan")
    if found:
        return found

    for candidate in (
        "/opt/homebrew/bin/realesrgan-ncnn-vulkan",
        "/usr/local/bin/realesrgan-ncnn-vulkan",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_seedvr2_python(configured_path: str = "") -> Optional[str]:
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.extend([
        str(backend_dir / ".seedvr2-venv" / "bin" / "python"),
        str(backend_dir / ".realesrgan-venv" / "bin" / "python"),
        str(backend_dir / ".venv" / "bin" / "python"),
    ])
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_seedvr2_cli_path(configured_path: str = "") -> Optional[str]:
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.append(str(backend_dir / "vendor" / "seedvr2" / "inference_cli.py"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def resolve_seedvr2_model_dir(configured_path: str = "") -> Optional[str]:
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.append(str(backend_dir / "models" / "seedvr2"))
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return None


def _frame_paths(frames_dir: str) -> list[str]:
    return sorted(
        path for path in glob.glob(os.path.join(frames_dir, "*"))
        if os.path.isfile(path)
    )


def _real_esrgan_model_args(real_esrgan_bin: str) -> list[str]:
    model_dir = os.path.join(os.path.dirname(real_esrgan_bin), "models")
    return ["-m", model_dir] if os.path.isdir(model_dir) else []


def _real_esrgan_base_command(
    real_esrgan_bin: str,
    input_path: str,
    output_path: str,
) -> list[str]:
    return [
        real_esrgan_bin,
        "-i", input_path,
        "-o", output_path,
        "-n", "realesrgan-x4plus",
        "-s", "4",
        "-f", "png",
        *_real_esrgan_model_args(real_esrgan_bin),
    ]


def run_spandrel_pipe_chunk(
    *,
    python_executable: str,
    model_path: str,
    chunk_path: str,
    enhanced_chunk: str,
    width: int,
    height: int,
    fps: float,
    target_height: int,
    ffmpeg_exe: str,
    run_isolated: IsolatedCmdRunner,
    runner_path: Optional[str] = None,
) -> None:
    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    tmp_chunk = f"{enhanced_chunk}.tmp.mp4"
    cmd = build_spandrel_pipe_command(
        python_executable=python_executable,
        runner_path=runner_path or spandrel_runner_path(),
        input_path=chunk_path,
        output_path=tmp_chunk,
        model_path=model_path,
        width=width,
        height=height,
        fps=fps,
        target_height=target_height,
        ffmpeg_exe=ffmpeg_exe,
    )
    result = run_isolated(cmd, backend_dir)
    if result.returncode != 0:
        cleanup_paths([tmp_chunk])
        raise SubprocessError(result.returncode, result.stderr)
    os.replace(tmp_chunk, enhanced_chunk)


def run_seedvr2_local_chunk(
    *,
    python_executable: str,
    cli_path: str,
    model_dir: str,
    dit_model: str,
    batch_size: int,
    vae_tiled: bool,
    chunk_path: str,
    enhanced_chunk: str,
    target_height: int,
    run_isolated: IsolatedCmdRunner,
) -> None:
    tmp_chunk = f"{enhanced_chunk}.tmp.mp4"
    cmd = [
        python_executable,
        cli_path,
        chunk_path,
        "--output", tmp_chunk,
        "--output_format", "mp4",
        "--video_backend", "ffmpeg",
        "--model_dir", model_dir,
        "--dit_model", dit_model,
        "--resolution", str(target_height),
        "--batch_size", str(batch_size),
        "--uniform_batch_size",
        "--color_correction", "lab",
    ]
    if vae_tiled:
        cmd.extend(["--vae_encode_tiled", "--vae_decode_tiled"])

    result = run_isolated(cmd, str(Path(cli_path).resolve().parent))
    if result.returncode != 0:
        cleanup_paths([tmp_chunk])
        raise SubprocessError(result.returncode, result.stderr)
    os.replace(tmp_chunk, enhanced_chunk)


def run_real_esrgan_frames(
    job_id: str,
    *,
    backend: str,
    real_esrgan_bin: str | None,
    python_executable: str | None,
    model_path: str | None,
    frames_dir: str,
    enhanced_dir: str,
    run_cmd: CmdRunner,
    run_isolated: IsolatedCmdRunner,
    runner_path: Optional[str] = None,
) -> None:
    """Upscale extracted PNG frames via Spandrel Python or ncnn Vulkan with frame retry."""
    if backend not in {"auto", "ncnn", "python"}:
        raise RuntimeError("REAL_ESRGAN_BACKEND must be one of: auto, ncnn, python")

    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    if backend in {"auto", "python"} and python_executable and model_path:
        result = run_isolated(
            [
                python_executable,
                runner_path or spandrel_runner_path(),
                "--input", frames_dir,
                "--output", enhanced_dir,
                "--model", model_path,
                "--tile", "0",
            ],
            backend_dir,
        )
        if result.returncode != 0:
            raise SubprocessError(result.returncode, result.stderr)
        return

    ncnn_error: Exception | None = None
    if backend in {"auto", "ncnn"} and real_esrgan_bin:
        try:
            _run_ncnn_with_frame_retry(
                job_id,
                real_esrgan_bin=real_esrgan_bin,
                frames_dir=frames_dir,
                enhanced_dir=enhanced_dir,
                run_cmd=run_cmd,
            )
            return
        except CancelledError:
            raise
        except Exception as error:
            ncnn_error = error
            if backend == "ncnn":
                raise
            logger.warning(
                "[%s] Real-ESRGAN ncnn backend failed; trying Python backend: %s",
                job_id,
                error,
            )
            shutil.rmtree(enhanced_dir, ignore_errors=True)
            os.makedirs(enhanced_dir, exist_ok=True)

    if backend in {"auto", "python"} and (not python_executable or not model_path):
        if ncnn_error:
            raise RuntimeError(python_backend_install_message()) from ncnn_error
        raise RuntimeError(real_esrgan_install_message())

    raise RuntimeError(real_esrgan_install_message())


def _run_ncnn_with_frame_retry(
    job_id: str,
    *,
    real_esrgan_bin: str,
    frames_dir: str,
    enhanced_dir: str,
    run_cmd: CmdRunner,
) -> None:
    result = run_cmd(_real_esrgan_base_command(real_esrgan_bin, frames_dir, enhanced_dir))
    if result.returncode == 0:
        return

    last_error = SubprocessError(result.returncode, result.stderr)
    if not (is_process_segfault(result.returncode) or is_invalid_tilesize_error(result.stderr)):
        raise last_error

    logger.warning(
        "[%s] Real-ESRGAN directory mode failed; retrying frame-by-frame: %s",
        job_id,
        last_error,
    )
    shutil.rmtree(enhanced_dir, ignore_errors=True)
    os.makedirs(enhanced_dir, exist_ok=True)

    frame_paths = _frame_paths(frames_dir)
    if not frame_paths:
        raise RuntimeError("No extracted frames available for Real-ESRGAN")

    for frame_path in frame_paths:
        output_path = os.path.join(enhanced_dir, f"{Path(frame_path).stem}.png")
        frame_result = run_cmd([
            *_real_esrgan_base_command(real_esrgan_bin, frame_path, output_path),
            "-j", "1:1:1",
        ])
        if frame_result.returncode != 0:
            raise SubprocessError(frame_result.returncode, frame_result.stderr)


# Keep local import available cleanly if callers inspect default model helpers
__all__ = [
    "flashvsr_install_or_modal_message",
    "python_backend_install_message",
    "real_esrgan_install_message",
    "resolve_enhance_model_path",
    "resolve_enhance_python",
    "resolve_real_esrgan_bin",
    "resolve_seedvr2_cli_path",
    "resolve_seedvr2_model_dir",
    "resolve_seedvr2_python",
    "run_real_esrgan_frames",
    "run_seedvr2_local_chunk",
    "run_spandrel_pipe_chunk",
    "seedvr2_install_or_modal_message",
]
