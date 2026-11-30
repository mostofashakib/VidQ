import glob
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import logging
import signal
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from typing import Any, Optional
from pathlib import Path

import imageio_ffmpeg

from app.config import get_settings
from app.services.audio_restore import (
    lavasr_audio_runner_path,
    resolve_enhance_python,
    restore_audio_to_m4a,
)
from app.services.checkpoint_store import (
    CleanupReport,
    checkpoint_dir_for,
    cleanup_stale_storage,
    collect_protected_filenames,
    compute_checkpoint_key,
    is_manifest_stale,
    prepare_checkpoint,
    read_manifest,
    remove_checkpoint,
    update_checkpoint_manifest,
    valid_completed_chunks,
)
from app.services.video_utils import (
    detect_letterbox_crop,
    resolve_enhance_model_path,
    spandrel_runner_path,
)
from app.services.modal_flashvsr import run_modal_flashvsr_chunk
from app.services.modal_seedvr2 import modal_auth_available, run_modal_seedvr2_chunk
from app.services.ffmpeg_utils import ProcessRunResult, run_progress_process
from app.services.global_semaphore import global_job_semaphore
from app.services.worker_runtime import (
    WorkerPoolState,
    cleanup_paths,
    enqueue_registered_job,
    ensure_worker_pool,
    get_registered_job,
    new_job_id,
    process_queued_job,
)

logger = logging.getLogger("EnhanceWorker")

MAX_WORKERS = 5
CHUNK_DURATION = 60
MAX_CHUNK_WORKERS = 5
VALID_ENHANCE_STRATEGIES = ("flashvsr", "seedvr2", "realesrgan")

_jobs: dict[str, "EnhanceJob"] = {}
_lock = threading.Lock()
_task_queue: queue.Queue = queue.Queue()
_pool_state = WorkerPoolState()


def normalize_strategy(strategy: Optional[str]) -> str:
    """Validate and normalize an enhance strategy name."""
    if strategy is None or not str(strategy).strip():
        return get_settings().enhance_default_strategy
    normalized = str(strategy).lower().strip()
    if normalized not in VALID_ENHANCE_STRATEGIES:
        raise ValueError(f"Unsupported enhance strategy {strategy!r}; choose from {', '.join(VALID_ENHANCE_STRATEGIES)}")
    return normalized


class EnhanceJob:
    def __init__(
        self,
        job_id: str,
        input_path: str,
        title: Optional[str] = None,
        cleanup_input: bool = True,
        strategy: Optional[str] = None,
    ):
        self.job_id = job_id
        self.input_path = input_path
        self.title = title
        self.cleanup_input = cleanup_input
        self.strategy = normalize_strategy(strategy)
        self.status = "queued"   # queued | processing | interrupted | done | failed | cancelled
        self.phase = "queued"    # queued | splitting | enhancing N/M | paused (N/M) | assembling | done
        self.progress: int = 0
        self.error: Optional[str] = None
        self.result_url: Optional[str] = None
        self.resumed_chunks: int = 0
        self.total_chunks: int = 0
        self.completed_chunks: int = 0
        self.resumable: bool = False
        self.expires_at: Optional[float] = None
        self.checkpoint_key: Optional[str] = None
        self.checkpoint_dir: Optional[str] = None
        self._proc: Optional[subprocess.Popen] = None
        self._procs: set[subprocess.Popen] = set()


class _CancelledError(Exception):
    pass


class _SubprocessError(RuntimeError):
    def __init__(self, returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(_format_subprocess_failure(returncode, stderr))


def _real_esrgan_install_message() -> str:
    return (
        "Real-ESRGAN is not configured. Run ./setup.sh, or set "
        "REAL_ESRGAN_BIN for ncnn Vulkan / REAL_ESRGAN_PYTHON and "
        "REAL_ESRGAN_MODEL_PATH for the Python backend."
    )


def _resolve_real_esrgan_bin(configured_path: str = "") -> Optional[str]:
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


def _resolve_real_esrgan_python(configured_path: str = "") -> Optional[str]:
    return resolve_enhance_python(configured_path)


def _resolve_real_esrgan_model_path(
    configured_path: str = "",
) -> Optional[str]:
    return resolve_enhance_model_path(configured_path)


def _seedvr2_install_message() -> str:
    return (
        "SeedVR2 3B is not configured. Run ./setup.sh (without SKIP_SEEDVR2=1), "
        "or set SEEDVR2_PYTHON, SEEDVR2_CLI_PATH, and SEEDVR2_MODEL_DIR."
    )


def _resolve_seedvr2_python(configured_path: str = "") -> Optional[str]:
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


def _resolve_seedvr2_cli_path(configured_path: str = "") -> Optional[str]:
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.append(str(backend_dir / "vendor" / "seedvr2" / "inference_cli.py"))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _resolve_seedvr2_model_dir(configured_path: str = "") -> Optional[str]:
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.append(str(backend_dir / "models" / "seedvr2"))
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return None


def _python_backend_install_message() -> str:
    return (
        "Real-ESRGAN ncnn Vulkan crashed and the Python backend is not ready. "
        "Run ./setup.sh without SKIP_PYTHON_REALESRGAN=1, then restart ./run.sh."
    )


def _format_subprocess_failure(returncode: int, stderr: str) -> str:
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


def _ensure_pool() -> None:
    ensure_worker_pool(
        _pool_state,
        max_workers=MAX_WORKERS,
        target=_worker_loop,
        name_prefix="enhance-worker",
        logger=logger,
        label="Enhance",
    )


def _worker_loop() -> None:
    while True:
        job_id = _task_queue.get()
        try:
            process_queued_job(
                job_id=job_id,
                jobs=_jobs,
                lock=_lock,
                logger=logger,
                cleanup_cancelled=lambda job: cleanup_paths([job.input_path]) if (job and getattr(job, "cleanup_input", True)) else None,
                picked_message=lambda job: f"[{job.job_id}] Worker picked up enhance job",
                process=lambda job: _process_job(job.job_id),
                acquire_global_slot=False,
            )
        except Exception as e:
            logger.error(f"Enhance worker loop error for {job_id}: {e}", exc_info=True)
        finally:
            _task_queue.task_done()


def _prune_expired_checkpoints_and_jobs(now: Optional[float] = None) -> None:
    """Remove expired checkpoint directories and drop stale interrupted jobs."""
    settings = get_settings()
    current_time = now if now is not None else time.time()
    ttl = settings.enhance_checkpoint_ttl_seconds
    expired_ids: list[str] = []
    ckpt_dirs_to_remove: list[Path] = []
    cleanup_inputs: list[str] = []

    with _lock:
        for job_id, job in list(_jobs.items()):
            if job.status in ("queued", "processing", "done"):
                continue
            if job.expires_at is not None and current_time >= job.expires_at:
                job.resumable = False
                if job.checkpoint_dir:
                    ckpt_dirs_to_remove.append(Path(job.checkpoint_dir))
                if job.cleanup_input and job.input_path:
                    cleanup_inputs.append(job.input_path)
                if job.status == "interrupted":
                    expired_ids.append(job_id)
        for job_id in expired_ids:
            _jobs.pop(job_id, None)

    for ckpt_dir in ckpt_dirs_to_remove:
        remove_checkpoint(ckpt_dir)
    if cleanup_inputs:
        cleanup_paths(cleanup_inputs)

    with _lock:
        active_keys = {
            job.checkpoint_key
            for job in _jobs.values()
            if job.checkpoint_key and job.status in ("queued", "processing")
        }
    cleanup_stale_storage(
        settings.temp_storage_dir,
        checkpoint_ttl_seconds=ttl,
        temp_storage_ttl_seconds=settings.temp_storage_ttl_seconds,
        now=current_time,
        protected_filenames=collect_protected_filenames(),
        active_checkpoint_keys=active_keys,
        remove_orphan_work_dirs=False,
    )


def _register_resumable_manifest(manifest: dict[str, Any], temp_storage_dir: str) -> EnhanceJob:
    job_id = str(manifest.get("job_id") or new_job_id())
    ckpt_key = str(manifest["checkpoint_key"])
    ckpt_dir = checkpoint_dir_for(temp_storage_dir, ckpt_key)
    total_chunks = int(manifest.get("total_chunks") or 0)
    completed = valid_completed_chunks(ckpt_dir, total_chunks, manifest.get("completed_chunks"))
    job = EnhanceJob(
        job_id=job_id,
        input_path=str(manifest.get("source_path") or ""),
        title=manifest.get("title"),
        cleanup_input=bool(manifest.get("cleanup_input", True)),
        strategy=normalize_strategy(manifest.get("strategy")),
    )
    status = str(manifest.get("status") or "interrupted")
    job.status = status if status in ("interrupted", "failed") else "interrupted"
    job.error = manifest.get("error")
    job.total_chunks = total_chunks
    job.completed_chunks = len(completed)
    job.resumed_chunks = len(completed)
    job.resumable = True
    job.expires_at = manifest.get("expires_at")
    job.checkpoint_key = ckpt_key
    job.checkpoint_dir = str(ckpt_dir)
    if total_chunks > 0:
        job.progress = 5 + int((len(completed) / total_chunks) * 85)
        job.phase = f"paused ({len(completed)}/{total_chunks} chunks)"
    else:
        job.progress = 0
        job.phase = "paused"
    return job


def reconcile_checkpoints_on_startup(now: Optional[float] = None) -> CleanupReport:
    """Purge stale checkpoints/temp videos on startup and surface valid resumable jobs."""
    settings = get_settings()
    os.makedirs(settings.temp_storage_dir, exist_ok=True)
    with _lock:
        active_keys = {
            job.checkpoint_key
            for job in _jobs.values()
            if job.checkpoint_key and job.status in ("queued", "processing")
        }
    report = cleanup_stale_storage(
        settings.temp_storage_dir,
        checkpoint_ttl_seconds=settings.enhance_checkpoint_ttl_seconds,
        temp_storage_ttl_seconds=settings.temp_storage_ttl_seconds,
        now=now,
        protected_filenames=collect_protected_filenames(),
        active_checkpoint_keys=active_keys,
        remove_orphan_work_dirs=True,
    )
    with _lock:
        for manifest in report.resumable_manifests:
            job_id = str(manifest.get("job_id") or "")
            existing = _jobs.get(job_id)
            if existing and existing.status in ("queued", "processing"):
                continue
            restored = _register_resumable_manifest(manifest, settings.temp_storage_dir)
            _jobs[restored.job_id] = restored
    if report.removed_checkpoints or report.removed_temp_entries or report.resumable_manifests:
        logger.info(
            "Startup temp cleanup: removed %d stale checkpoints, %d stale temp entries, %d resumable checkpoints kept",
            len(report.removed_checkpoints),
            len(report.removed_temp_entries),
            len(report.resumable_manifests),
        )
    return report


def get_job(job_id: str) -> Optional[EnhanceJob]:
    job = get_registered_job(_jobs, _lock, job_id)
    if job and job.expires_at is not None and job.status in ("interrupted", "failed") and time.time() >= job.expires_at:
        _prune_expired_checkpoints_and_jobs()
        return get_registered_job(_jobs, _lock, job_id)
    return job


def list_jobs() -> list[EnhanceJob]:
    _prune_expired_checkpoints_and_jobs()
    with _lock:
        return list(reversed(list(_jobs.values())))


def _kill_job_processes(job: EnhanceJob) -> None:
    with _lock:
        procs = list(job._procs)
        current_proc = job._proc

    for proc in procs:
        try:
            proc.kill()
        except Exception:
            pass
    if current_proc:
        try:
            current_proc.kill()
        except Exception:
            pass


def cancel_job(job_id: str) -> bool:
    ckpt_dir: Optional[str] = None
    cleanup_input_path: Optional[str] = None
    was_idle = False
    with _lock:
        job = _jobs.get(job_id)
        if not job or job.status in ("done", "cancelled"):
            return False
        if job.status == "failed" and not job.resumable:
            return False
        was_idle = job.status in ("interrupted", "failed")
        job.status = "cancelled"
        job.resumable = False
        job.expires_at = None
        ckpt_dir = job.checkpoint_dir
        if job.cleanup_input:
            cleanup_input_path = job.input_path
    _kill_job_processes(job)
    if was_idle:
        if ckpt_dir:
            remove_checkpoint(Path(ckpt_dir))
        if cleanup_input_path:
            cleanup_paths([cleanup_input_path])
    return True


def resume_enhance_job(job_id: str) -> EnhanceJob:
    """Re-queue an interrupted or failed enhance job from its non-stale checkpoint."""
    _prune_expired_checkpoints_and_jobs()
    settings = get_settings()
    _ensure_pool()
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            raise KeyError("Job not found")
        if job.status in ("queued", "processing"):
            return job
        if job.status not in ("interrupted", "failed") or not job.resumable or not job.checkpoint_dir:
            raise ValueError("Job has no active checkpoint to resume")

        ckpt_dir = Path(job.checkpoint_dir)
        manifest = read_manifest(ckpt_dir)
        now = time.time()
        if not manifest or is_manifest_stale(manifest, now=now, ttl_seconds=settings.enhance_checkpoint_ttl_seconds):
            job.resumable = False
            job.expires_at = None
            remove_checkpoint(ckpt_dir)
            raise ValueError("Checkpoint has expired or is incomplete")

        source_path = str(manifest.get("source_path") or job.input_path or "")
        if not source_path or not os.path.isfile(source_path) or os.path.getsize(source_path) == 0:
            job.resumable = False
            remove_checkpoint(ckpt_dir)
            raise ValueError("Source video for checkpoint is no longer available")

        update_checkpoint_manifest(
            ckpt_dir,
            manifest,
            ttl_seconds=settings.enhance_checkpoint_ttl_seconds,
            now=now,
            status="in_progress",
            error=None,
        )
        job.input_path = source_path
        job.status = "queued"
        job.phase = "queued"
        job.error = None
        job.expires_at = manifest["expires_at"]
    _task_queue.put(job.job_id)
    logger.info(f"[{job.job_id}] Resumed enhance job from checkpoint")
    return job


def start_enhance_job(
    input_path: str,
    title: Optional[str] = None,
    cleanup_input: bool = True,
    strategy: Optional[str] = None,
) -> str:
    normalized_strategy = normalize_strategy(strategy)
    _ensure_pool()
    job_id = new_job_id()
    job = EnhanceJob(
        job_id=job_id,
        input_path=input_path,
        title=title,
        cleanup_input=cleanup_input,
        strategy=normalized_strategy,
    )
    enqueue_registered_job(_jobs, _lock, _task_queue, job)
    logger.info(f"[{job_id}] Queued enhance job (strategy={normalized_strategy})")
    return job_id


def _probe_video(input_path: str) -> tuple[float, float, int, int]:
    """Returns (fps, duration_seconds, width, height). Raises RuntimeError on failure."""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run(
        [ffmpeg_exe, "-i", input_path],
        capture_output=True,
        text=True,
    )
    stderr = result.stderr

    fps_match = re.search(r'(\d+(?:\.\d+)?)\s*fps', stderr)
    fps = float(fps_match.group(1)) if fps_match else 30.0

    dur_match = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', stderr)
    if not dur_match:
        raise RuntimeError(f"Could not parse video duration")
    h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
    duration = h * 3600 + m * 60 + s

    dim_match = re.search(r'Video:.*?(\d{2,5})x(\d{2,5})', stderr)
    width = int(dim_match.group(1)) if dim_match else 640
    height = int(dim_match.group(2)) if dim_match else 480

    return fps, duration, width, height


def _run_subprocess_result(job_id: str, cmd: list[str]) -> ProcessRunResult:
    """Run cmd via Popen, store handle in job._proc. Raises _CancelledError."""
    job = _jobs[job_id]
    result = run_progress_process(
        cmd=cmd,
        job=job,
        lock=_lock,
        popen=subprocess.Popen,
    )

    if result.cancelled:
        raise _CancelledError()
    return result


def _run_subprocess_result_isolated(
    job_id: str,
    cmd: list[str],
    *,
    cwd: str,
) -> ProcessRunResult:
    """Run helper scripts outside the app package to avoid stdlib module shadowing."""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = run_progress_process(
        cmd=cmd,
        job=_jobs[job_id],
        lock=_lock,
        popen=subprocess.Popen,
        cwd=cwd,
        env=env,
    )

    if result.cancelled:
        raise _CancelledError()
    return result


def _run_subprocess(job_id: str, cmd: list[str]) -> None:
    """Run cmd via Popen, store handle in job._proc. Raises _CancelledError or RuntimeError."""
    result = _run_subprocess_result(job_id, cmd)
    if result.returncode != 0:
        raise _SubprocessError(result.returncode, result.stderr)


def _raise_if_cancelled(job_id: str) -> None:
    with _lock:
        job = _jobs[job_id]
        if job.status == "cancelled":
            raise _CancelledError()


@contextmanager
def _global_slot(job_id: str):
    acquired = False
    while not acquired:
        _raise_if_cancelled(job_id)
        acquired = global_job_semaphore.acquire(timeout=0.1)
    try:
        yield
    finally:
        global_job_semaphore.release()


def _frame_paths(frames_dir: str) -> list[str]:
    return sorted(
        path for path in glob.glob(os.path.join(frames_dir, "*"))
        if os.path.isfile(path)
    )


def _is_process_segfault(returncode: int) -> bool:
    return returncode in (-signal.SIGSEGV, 128 + signal.SIGSEGV)


def _is_invalid_tilesize_error(stderr: str) -> bool:
    return "invalid tilesize argument" in stderr.lower()


def _real_esrgan_model_args(real_esrgan_bin: str) -> list[str]:
    model_dir = os.path.join(os.path.dirname(real_esrgan_bin), "models")
    if os.path.isdir(model_dir):
        return ["-m", model_dir]
    return []


def _real_esrgan_python_runner_path() -> str:
    return spandrel_runner_path()


def _lavasr_audio_runner_path() -> str:
    return lavasr_audio_runner_path()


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


def _run_real_esrgan_directory(
    job_id: str,
    real_esrgan_bin: str,
    frames_dir: str,
    enhanced_dir: str,
) -> ProcessRunResult:
    return _run_subprocess_result(
        job_id,
        _real_esrgan_base_command(real_esrgan_bin, frames_dir, enhanced_dir),
    )


def _run_real_esrgan_per_frame(
    job_id: str,
    real_esrgan_bin: str,
    frames_dir: str,
    enhanced_dir: str,
) -> None:
    frame_paths = _frame_paths(frames_dir)
    if not frame_paths:
        raise RuntimeError("No extracted frames available for Real-ESRGAN")

    os.makedirs(enhanced_dir, exist_ok=True)
    for frame_path in frame_paths:
        output_path = os.path.join(
            enhanced_dir,
            f"{Path(frame_path).stem}.png",
        )
        result = _run_subprocess_result(
            job_id,
            [
                *_real_esrgan_base_command(real_esrgan_bin, frame_path, output_path),
                "-j", "1:1:1",
            ],
        )
        if result.returncode != 0:
            raise _SubprocessError(result.returncode, result.stderr)


def _run_spandrel_pipe_chunk(
    job_id: str,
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
) -> None:
    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    tmp_chunk = f"{enhanced_chunk}.tmp.mp4"
    result = _run_subprocess_result_isolated(
        job_id,
        [
            python_executable,
            _real_esrgan_python_runner_path(),
            "--pipe",
            "--input", chunk_path,
            "--width", str(width),
            "--height", str(height),
            "--fps", str(fps),
            "--target-height", str(target_height),
            "--model", model_path,
            "--batch-size", "4",
            "--ffmpeg", ffmpeg_exe,
            "--output", tmp_chunk,
        ],
        cwd=backend_dir,
    )
    if result.returncode != 0:
        cleanup_paths([tmp_chunk])
        raise _SubprocessError(result.returncode, result.stderr)
    os.replace(tmp_chunk, enhanced_chunk)


def _run_seedvr2_chunk(
    job_id: str,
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

    result = _run_subprocess_result_isolated(
        job_id,
        cmd,
        cwd=str(Path(cli_path).resolve().parent),
    )
    if result.returncode != 0:
        cleanup_paths([tmp_chunk])
        raise _SubprocessError(result.returncode, result.stderr)
    os.replace(tmp_chunk, enhanced_chunk)


def _run_real_esrgan_python_backend(
    job_id: str,
    python_executable: str,
    model_path: str,
    frames_dir: str,
    enhanced_dir: str,
) -> None:
    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    result = _run_subprocess_result_isolated(
        job_id,
        [
            python_executable,
            _real_esrgan_python_runner_path(),
            "--input", frames_dir,
            "--output", enhanced_dir,
            "--model", model_path,
            "--tile", "0",
        ],
        cwd=backend_dir,
    )
    if result.returncode != 0:
        raise _SubprocessError(result.returncode, result.stderr)


def _run_real_esrgan_ncnn_with_frame_retry(
    job_id: str,
    real_esrgan_bin: str,
    frames_dir: str,
    enhanced_dir: str,
) -> None:
    result = _run_real_esrgan_directory(job_id, real_esrgan_bin, frames_dir, enhanced_dir)
    if result.returncode == 0:
        return

    last_error = _SubprocessError(result.returncode, result.stderr)
    if not (
        _is_process_segfault(result.returncode)
        or _is_invalid_tilesize_error(result.stderr)
    ):
        raise last_error

    logger.warning(
        "[%s] Real-ESRGAN directory mode failed; retrying frame-by-frame: %s",
        job_id,
        last_error,
    )
    shutil.rmtree(enhanced_dir, ignore_errors=True)
    os.makedirs(enhanced_dir, exist_ok=True)

    _run_real_esrgan_per_frame(job_id, real_esrgan_bin, frames_dir, enhanced_dir)


def _run_real_esrgan(
    job_id: str,
    *,
    backend: str,
    real_esrgan_bin: str | None,
    python_executable: str | None,
    model_path: str | None,
    frames_dir: str,
    enhanced_dir: str,
) -> None:
    if backend not in {"auto", "ncnn", "python"}:
        raise RuntimeError("REAL_ESRGAN_BACKEND must be one of: auto, ncnn, python")

    if backend in {"auto", "python"} and python_executable and model_path:
        _run_real_esrgan_python_backend(
            job_id,
            python_executable,
            model_path,
            frames_dir,
            enhanced_dir,
        )
        return

    ncnn_error: Exception | None = None
    if backend in {"auto", "ncnn"} and real_esrgan_bin:
        try:
            _run_real_esrgan_ncnn_with_frame_retry(
                job_id,
                real_esrgan_bin,
                frames_dir,
                enhanced_dir,
            )
            return
        except _CancelledError:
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

    if backend in {"auto", "python"}:
        if not python_executable or not model_path:
            if ncnn_error:
                raise RuntimeError(_python_backend_install_message()) from ncnn_error
            raise RuntimeError(_real_esrgan_install_message())

    raise RuntimeError(_real_esrgan_install_message())


def _target_enhance_height(height: int, strategy: str = "realesrgan") -> int:
    """Compute output height: SD videos target 720p to avoid 2.25x 1080p diffusion/VAE cost."""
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


def _flashvsr_target_dimensions(
    src_width: int,
    src_height: int,
    desired_height: int,
) -> tuple[int, int]:
    """Compute 128-aligned (width, height) preserving aspect ratio as closely as possible."""
    target_h = max(128, int(round(desired_height / 128.0) * 128))
    aspect = (src_width / src_height) if (src_width > 0 and src_height > 0) else (16.0 / 9.0)
    target_w = max(128, int(round((target_h * aspect) / 128.0) * 128))
    return target_w, target_h


def _process_chunk(
    *,
    job_id: str,
    strategy: str,
    chunk_index: int,
    chunk_path: str,
    enhanced_dir_root: str,
    scratch_root: str,
    ffmpeg_exe: str,
    fps: float,
    width: int,
    height: int,
    target_height: int,
    backend: str,
    real_esrgan_bin: str | None,
    real_esrgan_python: str | None,
    real_esrgan_model_path: str | None,
    flashvsr_modal_app_name: str = "vidq-flashvsr",
    flashvsr_modal_function_name: str = "restore_chunk_bytes",
    flashvsr_modal_gpu: str = "A100-80GB",
    flashvsr_mode: str = "base",
    flashvsr_temporal_compression: int = 4,
    flashvsr_color_correction: bool = False,
    seedvr2_runner: str = "local",
    seedvr2_modal_app_name: str = "vidq-seedvr2",
    seedvr2_modal_function_name: str = "restore_chunk_bytes",
    seedvr2_modal_gpu: str = "A100-80GB",
    seedvr2_python: str | None = None,
    seedvr2_cli_path: str | None = None,
    seedvr2_model_dir: str | None = None,
    seedvr2_dit_model: str = "seedvr2_ema_3b_fp16.safetensors",
    seedvr2_batch_size: int = 5,
    seedvr2_vae_tiled: bool = True,
) -> tuple[int, str]:
    with _global_slot(job_id):
        _raise_if_cancelled(job_id)

        frames_dir = os.path.join(scratch_root, f"frames_{chunk_index:04d}")
        enhanced_dir = os.path.join(scratch_root, f"enhanced_{chunk_index:04d}")
        enhanced_chunk = os.path.join(enhanced_dir_root, f"enhanced_chunk_{chunk_index:04d}.mp4")
        tmp_chunk = f"{enhanced_chunk}.tmp.mp4"

        if strategy == "flashvsr":
            flash_w, flash_h = _flashvsr_target_dimensions(width, height, target_height)
            try:
                run_modal_flashvsr_chunk(
                    chunk_path=chunk_path,
                    enhanced_chunk=enhanced_chunk,
                    app_name=flashvsr_modal_app_name,
                    function_name=flashvsr_modal_function_name,
                    gpu=flashvsr_modal_gpu,
                    width=flash_w,
                    height=flash_h,
                    mode=flashvsr_mode,
                    temporal_compression=flashvsr_temporal_compression,
                    color_correction=flashvsr_color_correction,
                    is_cancelled=lambda: _jobs[job_id].status == "cancelled",
                )
            except InterruptedError as exc:
                raise _CancelledError() from exc
            return chunk_index, enhanced_chunk

        if strategy == "seedvr2":
            if seedvr2_runner == "modal":
                try:
                    run_modal_seedvr2_chunk(
                        chunk_path=chunk_path,
                        enhanced_chunk=enhanced_chunk,
                        app_name=seedvr2_modal_app_name,
                        function_name=seedvr2_modal_function_name,
                        gpu=seedvr2_modal_gpu,
                        target_height=target_height,
                        dit_model=seedvr2_dit_model,
                        batch_size=seedvr2_batch_size,
                        vae_tiled=seedvr2_vae_tiled,
                        is_cancelled=lambda: _jobs[job_id].status == "cancelled",
                    )
                except InterruptedError as exc:
                    raise _CancelledError() from exc
                return chunk_index, enhanced_chunk

            if not seedvr2_python or not seedvr2_cli_path or not seedvr2_model_dir:
                raise RuntimeError(_seedvr2_install_message())
            _run_seedvr2_chunk(
                job_id,
                python_executable=seedvr2_python,
                cli_path=seedvr2_cli_path,
                model_dir=seedvr2_model_dir,
                dit_model=seedvr2_dit_model,
                batch_size=seedvr2_batch_size,
                vae_tiled=seedvr2_vae_tiled,
                chunk_path=chunk_path,
                enhanced_chunk=enhanced_chunk,
                target_height=target_height,
            )
            return chunk_index, enhanced_chunk

        # Winning strategy for fast path: stream raw RGB frames directly through Spandrel 2x on
        # MPS/CUDA/CPU without writing thousands of PNGs to disk.
        tried_python_pipe = False
        if backend in {"auto", "python"} and real_esrgan_python and real_esrgan_model_path:
            tried_python_pipe = True
            try:
                _run_spandrel_pipe_chunk(
                    job_id,
                    python_executable=real_esrgan_python,
                    model_path=real_esrgan_model_path,
                    chunk_path=chunk_path,
                    enhanced_chunk=enhanced_chunk,
                    width=width,
                    height=height,
                    fps=fps,
                    target_height=target_height,
                    ffmpeg_exe=ffmpeg_exe,
                )
                return chunk_index, enhanced_chunk
            except _CancelledError:
                raise
            except Exception as error:
                if backend == "python" or not real_esrgan_bin:
                    raise
                logger.warning(
                    "[%s] Spandrel piped backend failed on chunk %s; falling back to ncnn: %s",
                    job_id,
                    chunk_index,
                    error,
                )
                cleanup_paths([enhanced_chunk, tmp_chunk])

        try:
            os.makedirs(frames_dir)
            os.makedirs(enhanced_dir)

            _run_subprocess(job_id, [
                ffmpeg_exe, "-y", "-i", chunk_path,
                os.path.join(frames_dir, "%08d.png"),
            ])

            _run_real_esrgan(
                job_id,
                backend="ncnn" if tried_python_pipe else backend,
                real_esrgan_bin=real_esrgan_bin,
                python_executable=real_esrgan_python,
                model_path=real_esrgan_model_path,
                frames_dir=frames_dir,
                enhanced_dir=enhanced_dir,
            )

            _run_subprocess(job_id, [
                ffmpeg_exe, "-y",
                "-framerate", str(fps),
                "-i", os.path.join(enhanced_dir, "%08d.png"),
                "-vf", f"scale=-2:{target_height}",
                "-c:v", "libx264",
                "-crf", "18",
                "-preset", "slow",
                "-pix_fmt", "yuv420p",
                tmp_chunk,
            ])
            os.replace(tmp_chunk, enhanced_chunk)

            return chunk_index, enhanced_chunk

        finally:
            cleanup_paths([tmp_chunk])
            shutil.rmtree(frames_dir, ignore_errors=True)
            shutil.rmtree(enhanced_dir, ignore_errors=True)


def _prepare_audio_track(
    job_id: str,
    *,
    input_path: str,
    tmp_base: str,
    audio_path: str,
    ffmpeg_exe: str,
    python_executable: str | None,
    restore_audio: bool,
) -> bool:
    """Extract audio and optionally restore speech/bandwidth with LavaSR v2 (best-effort)."""
    def _run_cancellable(cmd: list[str], cwd: str | None) -> tuple[int, str]:
        with _global_slot(job_id):
            if cwd is not None:
                res = _run_subprocess_result_isolated(job_id, cmd, cwd=cwd)
            else:
                res = _run_subprocess_result(job_id, cmd)
            return res.returncode, res.stderr

    try:
        return restore_audio_to_m4a(
            input_path,
            audio_path,
            tmp_base,
            python_executable=python_executable,
            restore_with_lavasr=bool(restore_audio and os.path.isfile(_lavasr_audio_runner_path())),
            ffmpeg_exe=ffmpeg_exe,
            run_cmd=_run_cancellable,
        )
    except _CancelledError:
        raise
    except Exception as e:
        logger.info(f"[{job_id}] Audio extraction skipped: {e}")
        return False


def _modal_seedvr2_available() -> bool:
    return modal_auth_available()


def _modal_flashvsr_available() -> bool:
    return modal_auth_available()


def _flashvsr_install_or_modal_message() -> str:
    return (
        "FlashVSR+ (Base) is not configured. Ensure Modal auth (~/.modal.toml or "
        "MODAL_TOKEN_ID/MODAL_TOKEN_SECRET) and the `modal` SDK are available, "
        "and run `cd backend && .venv/bin/modal deploy modal_flashvsr_app.py`."
    )


def _seedvr2_install_or_modal_message() -> str:
    return (
        "SeedVR2 3B is not configured. Ensure Modal auth (~/.modal.toml) + `modal` SDK are available "
        "(and run `modal deploy backend/modal_seedvr2_app.py`), or configure local SEEDVR2_* paths."
    )


def _validate_strategy_backends(
    job_id: str,
    strategy: str,
    settings,
) -> Optional[dict[str, Any]]:
    """Resolve and validate backend binaries/models for the requested strategy."""
    backend = settings.real_esrgan_backend
    real_esrgan_bin = _resolve_real_esrgan_bin(settings.real_esrgan_bin)
    real_esrgan_python = _resolve_real_esrgan_python(settings.real_esrgan_python)
    real_esrgan_model_path = _resolve_real_esrgan_model_path(settings.real_esrgan_model_path)

    if strategy == "flashvsr":
        if not _modal_flashvsr_available():
            with _lock:
                _jobs[job_id].status = "failed"
                _jobs[job_id].error = _flashvsr_install_or_modal_message()
            return None
        return {
            "backend": backend,
            "real_esrgan_bin": real_esrgan_bin,
            "real_esrgan_python": real_esrgan_python,
            "real_esrgan_model_path": real_esrgan_model_path,
            "flashvsr_runner": "modal",
            "seedvr2_runner": None,
            "seedvr2_python": None,
            "seedvr2_cli_path": None,
            "seedvr2_model_dir": None,
        }

    if strategy == "seedvr2":
        runner_pref = getattr(settings, "seedvr2_runner", "auto")
        has_modal = _modal_seedvr2_available()
        seedvr2_python = _resolve_seedvr2_python(settings.seedvr2_python)
        seedvr2_cli_path = _resolve_seedvr2_cli_path(settings.seedvr2_cli_path)
        seedvr2_model_dir = _resolve_seedvr2_model_dir(settings.seedvr2_model_dir)
        has_local = bool(seedvr2_python and seedvr2_cli_path and seedvr2_model_dir)

        selected_runner: Optional[str] = None
        if runner_pref == "modal":
            selected_runner = "modal" if has_modal else None
        elif runner_pref == "local":
            selected_runner = "local" if has_local else None
        else:
            if has_modal:
                selected_runner = "modal"
            elif has_local:
                selected_runner = "local"

        if selected_runner is None:
            with _lock:
                _jobs[job_id].status = "failed"
                _jobs[job_id].error = _seedvr2_install_or_modal_message()
            return None
        return {
            "backend": backend,
            "real_esrgan_bin": real_esrgan_bin,
            "real_esrgan_python": real_esrgan_python,
            "real_esrgan_model_path": real_esrgan_model_path,
            "seedvr2_runner": selected_runner,
            "seedvr2_python": seedvr2_python,
            "seedvr2_cli_path": seedvr2_cli_path,
            "seedvr2_model_dir": seedvr2_model_dir,
        }

    if backend == "ncnn" and not real_esrgan_bin:
        with _lock:
            _jobs[job_id].status = "failed"
            _jobs[job_id].error = _real_esrgan_install_message()
        return None
    if backend == "python" and (not real_esrgan_python or not real_esrgan_model_path):
        with _lock:
            _jobs[job_id].status = "failed"
            _jobs[job_id].error = _real_esrgan_install_message()
        return None
    if backend == "auto" and not real_esrgan_bin and (not real_esrgan_python or not real_esrgan_model_path):
        with _lock:
            _jobs[job_id].status = "failed"
            _jobs[job_id].error = _real_esrgan_install_message()
        return None

    return {
        "backend": backend,
        "real_esrgan_bin": real_esrgan_bin,
        "real_esrgan_python": real_esrgan_python,
        "real_esrgan_model_path": real_esrgan_model_path,
        "seedvr2_python": None,
        "seedvr2_cli_path": None,
        "seedvr2_model_dir": None,
    }


def _unique_checkpoint_key(job_id: str, base_key: str) -> str:
    """Avoid checkpoint collision if two queued/processing jobs use identical inputs."""
    with _lock:
        conflict = any(
            other.job_id != job_id
            and other.checkpoint_key == base_key
            and other.status in ("queued", "processing")
            for other in _jobs.values()
        )
    return f"{base_key}_{job_id[:8]}" if conflict else base_key


def _process_job(job_id: str) -> None:
    job = _jobs[job_id]
    settings = get_settings()
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    ttl_seconds = settings.enhance_checkpoint_ttl_seconds

    orig_input_path = job.input_path
    strategy = job.strategy
    if strategy == "flashvsr":
        chunk_duration = settings.flashvsr_chunk_duration
    elif strategy == "seedvr2":
        chunk_duration = settings.seedvr2_chunk_duration
    else:
        chunk_duration = CHUNK_DURATION
    out_filename = f"enhanced_{job_id}.mp4"
    out_path = os.path.join(settings.temp_storage_dir, out_filename)
    tmp_out_path = os.path.join(settings.temp_storage_dir, f".{out_filename}.tmp.mp4")

    ckpt_dir: Optional[Path] = None
    manifest: Optional[dict[str, Any]] = None
    scratch_root: Optional[str] = None

    try:
        # 1. Backend check
        backends = _validate_strategy_backends(job_id, strategy, settings)
        if backends is None:
            return

        # 2. Probe video metadata
        fps, duration, width, height = _probe_video(job.input_path)
        ckpt_key_height = _target_enhance_height(height, strategy=strategy)

        # 3. Prepare or resume durable TTL-bounded checkpoint
        base_key = job.checkpoint_key or compute_checkpoint_key(
            job.input_path,
            strategy=strategy,
            target_height=ckpt_key_height,
            restore_audio=settings.enhance_audio_restore,
            chunk_duration=chunk_duration,
        )
        checkpoint_key = _unique_checkpoint_key(job_id, base_key)
        ckpt_dir, manifest, _ = prepare_checkpoint(
            temp_storage_dir=settings.temp_storage_dir,
            checkpoint_key=checkpoint_key,
            job_id=job_id,
            input_path=job.input_path,
            strategy=strategy,
            title=job.title,
            cleanup_input=job.cleanup_input,
            fps=fps,
            duration=duration,
            width=width,
            height=height,
            target_height=ckpt_key_height,
            chunk_duration=chunk_duration,
            ttl_seconds=ttl_seconds,
        )
        source_path = str(manifest["source_path"])
        chunks_dir = str(ckpt_dir / "chunks")
        enhanced_dir_root = str(ckpt_dir / "enhanced")
        scratch_root = str(ckpt_dir / "scratch")
        os.makedirs(chunks_dir, exist_ok=True)
        os.makedirs(enhanced_dir_root, exist_ok=True)
        os.makedirs(scratch_root, exist_ok=True)

        with _lock:
            job.input_path = source_path
            job.checkpoint_key = checkpoint_key
            job.checkpoint_dir = str(ckpt_dir)
            job.resumable = True
            job.expires_at = manifest["expires_at"]
            job.phase = "splitting"
            job.progress = 1

        # Remove raw upload copy once checkpoint owns source_input copy
        if job.cleanup_input and orig_input_path and orig_input_path != source_path:
            cleanup_paths([orig_input_path])

        # 4. Audio track (reused if already checkpointed)
        audio_path = str(ckpt_dir / "audio.m4a")
        audio_state = manifest.get("audio_state", "pending")
        if audio_state == "ready" and os.path.isfile(audio_path) and os.path.getsize(audio_path) > 0:
            has_audio = True
            logger.info(f"[{job_id}] Reusing checkpointed audio track")
        elif audio_state == "none":
            has_audio = False
        else:
            has_audio = _prepare_audio_track(
                job_id,
                input_path=source_path,
                tmp_base=scratch_root,
                audio_path=audio_path,
                ffmpeg_exe=ffmpeg_exe,
                python_executable=backends["real_esrgan_python"] or backends["seedvr2_python"],
                restore_audio=settings.enhance_audio_restore,
            )
            update_checkpoint_manifest(
                ckpt_dir,
                manifest,
                ttl_seconds=ttl_seconds,
                audio_state="ready" if has_audio else "none",
            )
            with _lock:
                job.expires_at = manifest["expires_at"]

        # 4b. Auto-crop black letterbox/pillarbox borders before splitting/AI inference
        cropped_video_path = str(ckpt_dir / "source_cropped.mp4")
        video_for_chunks = source_path
        crop_state = manifest.get("crop_state", "pending")
        if crop_state == "done" and os.path.isfile(cropped_video_path) and os.path.getsize(cropped_video_path) > 0:
            width = int(manifest.get("cropped_width") or width)
            height = int(manifest.get("cropped_height") or height)
            video_for_chunks = cropped_video_path
            logger.info(f"[{job_id}] Reusing checkpointed cropped video ({width}x{height})")
        elif settings.enhance_auto_crop and crop_state != "none":
            def _run_crop_probe(cmd: list[str]) -> tuple[int, str]:
                with _global_slot(job_id):
                    res = _run_subprocess_result(job_id, cmd)
                    return res.returncode, res.stderr

            crop_box = detect_letterbox_crop(
                source_path,
                width,
                height,
                duration=duration,
                ffmpeg_exe=ffmpeg_exe,
                run_cmd=_run_crop_probe,
            )
            if crop_box is not None:
                cw, ch, cx, cy = crop_box
                tmp_cropped = f"{cropped_video_path}.tmp.mp4"
                logger.info(
                    f"[{job_id}] Auto-cropping black letterbox borders: "
                    f"{width}x{height} -> {cw}x{ch} (offset {cx},{cy})"
                )
                with _global_slot(job_id):
                    _run_subprocess(job_id, [
                        ffmpeg_exe, "-y", "-i", source_path,
                        "-an",
                        "-vf", f"crop={cw}:{ch}:{cx}:{cy}",
                        "-c:v", "libx264",
                        "-crf", "12",
                        "-preset", "fast",
                        "-pix_fmt", "yuv420p",
                        tmp_cropped,
                    ])
                if os.path.isfile(tmp_cropped) and os.path.getsize(tmp_cropped) > 0:
                    os.replace(tmp_cropped, cropped_video_path)
                    width, height = cw, ch
                    video_for_chunks = cropped_video_path
                    update_checkpoint_manifest(
                        ckpt_dir,
                        manifest,
                        ttl_seconds=ttl_seconds,
                        crop_state="done",
                        cropped_width=cw,
                        cropped_height=ch,
                        crop_box=[cw, ch, cx, cy],
                    )
                else:
                    cleanup_paths([tmp_cropped])
                    update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, crop_state="none")
            else:
                update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, crop_state="none")

        target_height = _target_enhance_height(height, strategy=strategy)

        # 5. Split into chunks (reused if split already completed)
        existing_chunks = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
        recorded_total = int(manifest.get("total_chunks") or 0)
        if manifest.get("split_done") and recorded_total > 0 and len(existing_chunks) == recorded_total:
            chunk_files = existing_chunks
            logger.info(f"[{job_id}] Reusing {len(chunk_files)} checkpointed source chunks")
        else:
            for stale_chunk in existing_chunks:
                cleanup_paths([stale_chunk])
            chunk_pattern = os.path.join(chunks_dir, "chunk_%04d.mp4")
            with _global_slot(job_id):
                _run_subprocess(job_id, [
                    ffmpeg_exe, "-y", "-i", video_for_chunks,
                    "-c", "copy", "-map", "0:v",
                    "-f", "segment", "-segment_time", str(chunk_duration),
                    "-reset_timestamps", "1",
                    chunk_pattern,
                ])
            chunk_files = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
            if not chunk_files:
                raise RuntimeError("No chunks created from video split")
            update_checkpoint_manifest(
                ckpt_dir,
                manifest,
                ttl_seconds=ttl_seconds,
                split_done=True,
                total_chunks=len(chunk_files),
            )

        total_chunks = len(chunk_files)

        # 6. Restore already-completed chunks & process only remaining chunks
        already_done = valid_completed_chunks(ckpt_dir, total_chunks, manifest.get("completed_chunks"))
        done_set = set(already_done)
        enhanced_chunks: list[str | None] = [None] * total_chunks
        for idx in already_done:
            enhanced_chunks[idx] = os.path.join(enhanced_dir_root, f"enhanced_chunk_{idx:04d}.mp4")

        completed_chunks = len(already_done)
        pending_indices = [idx for idx in range(total_chunks) if idx not in done_set]
        seedvr2_runner = backends.get("seedvr2_runner") or "local"
        if strategy == "flashvsr":
            chunk_workers = min(settings.flashvsr_modal_max_workers, max(1, len(pending_indices)))
            seedvr2_batch_size = settings.seedvr2_batch_size
            seedvr2_vae_tiled = settings.seedvr2_vae_tiled
        elif strategy == "seedvr2":
            chunk_workers = (
                min(settings.seedvr2_modal_max_workers, max(1, len(pending_indices)))
                if seedvr2_runner == "modal"
                else 1
            )
            seedvr2_batch_size = (
                settings.seedvr2_modal_batch_size
                if seedvr2_runner == "modal"
                else settings.seedvr2_batch_size
            )
            seedvr2_vae_tiled = (
                settings.seedvr2_modal_vae_tiled
                if seedvr2_runner == "modal"
                else settings.seedvr2_vae_tiled
            )
        else:
            chunk_workers = min(MAX_CHUNK_WORKERS, max(1, len(pending_indices)))
            seedvr2_batch_size = settings.seedvr2_batch_size
            seedvr2_vae_tiled = settings.seedvr2_vae_tiled

        with _lock:
            if job.status == "cancelled":
                raise _CancelledError()
            job.total_chunks = total_chunks
            job.completed_chunks = completed_chunks
            job.resumed_chunks = completed_chunks
            job.expires_at = manifest["expires_at"]
            job.phase = f"enhancing {completed_chunks}/{total_chunks}"
            job.progress = 5 + int((completed_chunks / total_chunks) * 85)

        if pending_indices:
            runner_label = (
                backends.get("flashvsr_runner") if strategy == "flashvsr"
                else seedvr2_runner if strategy == "seedvr2"
                else backends["backend"]
            )
            logger.info(
                f"[{job_id}] Enhancing {len(pending_indices)}/{total_chunks} remaining chunks "
                f"(strategy={strategy}, runner={runner_label}, resumed={completed_chunks}, workers={chunk_workers})"
            )
            ckpt_lock = threading.Lock()
            with ThreadPoolExecutor(max_workers=chunk_workers, thread_name_prefix=f"enhance-{job_id[:8]}") as executor:
                futures = [
                    executor.submit(
                        _process_chunk,
                        job_id=job_id,
                        strategy=strategy,
                        chunk_index=idx,
                        chunk_path=chunk_files[idx],
                        enhanced_dir_root=enhanced_dir_root,
                        scratch_root=scratch_root,
                        ffmpeg_exe=ffmpeg_exe,
                        fps=fps,
                        width=width,
                        height=height,
                        target_height=target_height,
                        backend=backends["backend"],
                        real_esrgan_bin=backends["real_esrgan_bin"],
                        real_esrgan_python=backends["real_esrgan_python"],
                        real_esrgan_model_path=backends["real_esrgan_model_path"],
                        flashvsr_modal_app_name=settings.flashvsr_modal_app_name,
                        flashvsr_modal_function_name=settings.flashvsr_modal_function_name,
                        flashvsr_modal_gpu=settings.flashvsr_modal_gpu,
                        flashvsr_mode=settings.flashvsr_mode,
                        flashvsr_temporal_compression=settings.flashvsr_temporal_compression,
                        flashvsr_color_correction=settings.flashvsr_color_correction,
                        seedvr2_runner=seedvr2_runner,
                        seedvr2_modal_app_name=settings.seedvr2_modal_app_name,
                        seedvr2_modal_function_name=settings.seedvr2_modal_function_name,
                        seedvr2_modal_gpu=settings.seedvr2_modal_gpu,
                        seedvr2_python=backends["seedvr2_python"],
                        seedvr2_cli_path=backends["seedvr2_cli_path"],
                        seedvr2_model_dir=backends["seedvr2_model_dir"],
                        seedvr2_dit_model=settings.seedvr2_dit_model,
                        seedvr2_batch_size=seedvr2_batch_size,
                        seedvr2_vae_tiled=seedvr2_vae_tiled,
                    )
                    for idx in pending_indices
                ]

                try:
                    for future in as_completed(futures):
                        idx, enhanced_chunk = future.result()
                        enhanced_chunks[idx] = enhanced_chunk
                        with ckpt_lock:
                            done_set.add(idx)
                            completed_chunks = len(done_set)
                            update_checkpoint_manifest(
                                ckpt_dir,
                                manifest,
                                ttl_seconds=ttl_seconds,
                                completed_chunks=sorted(done_set),
                            )
                        with _lock:
                            if job.status == "cancelled":
                                raise _CancelledError()
                            job.completed_chunks = completed_chunks
                            job.expires_at = manifest["expires_at"]
                            job.phase = f"enhancing {completed_chunks}/{total_chunks}"
                            job.progress = 5 + int((completed_chunks / total_chunks) * 85)
                except _CancelledError:
                    for future in futures:
                        future.cancel()
                    _kill_job_processes(job)
                    raise
                except Exception:
                    for future in futures:
                        future.cancel()
                    _kill_job_processes(job)
                    raise

        if any(chunk is None for chunk in enhanced_chunks):
            raise RuntimeError("One or more chunks did not finish enhancing")
        ordered_enhanced_chunks = [chunk for chunk in enhanced_chunks if chunk is not None]

        # 7. Assemble all chunks + mux audio atomically
        with _lock:
            job.phase = "assembling"
            job.progress = 92

        concat_list = os.path.join(scratch_root, "concat_list.txt")
        with open(concat_list, "w") as f:
            for c in ordered_enhanced_chunks:
                f.write(f"file '{c}'\n")

        if has_audio:
            with _global_slot(job_id):
                _run_subprocess(job_id, [
                    ffmpeg_exe, "-y",
                    "-f", "concat", "-safe", "0", "-i", concat_list,
                    "-i", audio_path,
                    "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "copy",
                    tmp_out_path,
                ])
        else:
            with _global_slot(job_id):
                _run_subprocess(job_id, [
                    ffmpeg_exe, "-y",
                    "-f", "concat", "-safe", "0", "-i", concat_list,
                    "-c", "copy",
                    tmp_out_path,
                ])

        if not os.path.exists(tmp_out_path) or os.path.getsize(tmp_out_path) < 1000:
            raise RuntimeError("Assembly produced empty output")
        os.replace(tmp_out_path, out_path)

        result_url = f"{settings.base_url}/temp_storage/{out_filename}"
        with _lock:
            job.progress = 100
            job.status = "done"
            job.result_url = result_url
            job.phase = "done"
            job.resumable = False
            job.expires_at = None
        logger.info(f"[{job_id}] Done: {out_filename} (strategy={strategy})")

        if job.title:
            try:
                from app.db import SessionLocal, create_video_record
                with SessionLocal() as db:
                    create_video_record(
                        db,
                        result_url,
                        category="enhanced",
                        title=f"{job.title} (Upscaled)",
                        duration=duration,
                        source="enhance",
                    )
            except Exception as exc:
                logger.warning(f"Could not save enhanced video to DB: {exc}")

        # Remove completed checkpoint artifacts cleanly
        remove_checkpoint(ckpt_dir)

    except _CancelledError:
        logger.info(f"[{job_id}] Cancelled")
        cleanup_paths([tmp_out_path, out_path])
        if ckpt_dir is not None:
            remove_checkpoint(ckpt_dir)
        with _lock:
            job.resumable = False
            job.expires_at = None

    except Exception as e:
        logger.error(f"[{job_id}] Process error: {e}", exc_info=True)
        cleanup_paths([tmp_out_path])
        has_valid_ckpt = bool(ckpt_dir is not None and ckpt_dir.is_dir())
        if ckpt_dir is not None and manifest is not None and has_valid_ckpt:
            try:
                update_checkpoint_manifest(
                    ckpt_dir,
                    manifest,
                    ttl_seconds=ttl_seconds,
                    status="failed",
                    error=str(e),
                )
            except Exception:
                pass
        with _lock:
            if job.status == "processing":
                job.status = "failed"
                job.error = str(e)
            job.resumable = bool(has_valid_ckpt and job.status == "failed")
            if manifest and job.resumable:
                job.expires_at = manifest.get("expires_at")

    finally:
        if scratch_root:
            shutil.rmtree(scratch_root, ignore_errors=True)
        # Keep source_input inside checkpoint if failed+resumable; otherwise remove temp uploaded input.
        if getattr(job, "cleanup_input", True):
            paths_to_clean = [orig_input_path] if orig_input_path else []
            if ckpt_dir is not None and (not ckpt_dir.exists() or job.status in ("done", "cancelled")):
                if job.input_path:
                    paths_to_clean.append(job.input_path)
            cleanup_paths(list(dict.fromkeys(paths_to_clean)))
