"""Video enhancement job queue, TTL checkpoint orchestration, and final assembly."""
from __future__ import annotations

import glob
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

import imageio_ffmpeg

from app.config import get_settings
from app.services.audio_restore import lavasr_audio_runner_path, restore_audio_to_m4a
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
from app.services.enhance_backends import (
    flashvsr_install_or_modal_message as _flashvsr_install_or_modal_message,
    python_backend_install_message as _python_backend_install_message,
    real_esrgan_install_message as _real_esrgan_install_message,
    resolve_enhance_model_path as _resolve_real_esrgan_model_path,
    resolve_enhance_python as _resolve_real_esrgan_python,
    resolve_real_esrgan_bin as _resolve_real_esrgan_bin,
    resolve_seedvr2_cli_path as _resolve_seedvr2_cli_path,
    resolve_seedvr2_model_dir as _resolve_seedvr2_model_dir,
    resolve_seedvr2_python as _resolve_seedvr2_python,
    run_real_esrgan_frames,
    run_seedvr2_local_chunk,
    run_spandrel_pipe_chunk,
    seedvr2_install_or_modal_message as _seedvr2_install_or_modal_message,
)
from app.services.enhance_strategies import (
    VALID_ENHANCE_STRATEGIES,
    CancelledError as _CancelledError,
    SubprocessError as _SubprocessError,
    flashvsr_target_dimensions as _flashvsr_target_dimensions,
    normalize_strategy,
    resolve_execution_plan,
    resolve_strategy_chunk_duration,
    target_enhance_height as _target_enhance_height,
)
from app.services.ffmpeg_utils import (
    ProcessRunResult,
    build_concat_mux_command,
    probe_video_summary,
    run_progress_process,
)
from app.services.global_semaphore import global_job_semaphore
from app.services.modal_flashvsr import run_modal_flashvsr_chunk
from app.services.modal_seedvr2 import modal_auth_available, run_modal_seedvr2_chunk
from app.services.video_utils import detect_letterbox_crop, spandrel_runner_path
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

_jobs: dict[str, "EnhanceJob"] = {}
_lock = threading.Lock()
_task_queue: queue.Queue = queue.Queue()
_pool_state = WorkerPoolState()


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


# ---------------------------------------------------------------------------
# Pool & Checkpoint Lifecycle
# ---------------------------------------------------------------------------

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


def _active_checkpoint_keys() -> set[str]:
    with _lock:
        return {
            job.checkpoint_key
            for job in _jobs.values()
            if job.checkpoint_key and job.status in ("queued", "processing")
        }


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

    try:
        from app.services.queue import video_queue
        video_keys = video_queue.active_checkpoint_keys()
    except Exception:
        video_keys = set()

    cleanup_stale_storage(
        settings.temp_storage_dir,
        checkpoint_ttl_seconds=ttl,
        temp_storage_ttl_seconds=settings.temp_storage_ttl_seconds,
        now=current_time,
        protected_filenames=collect_protected_filenames(),
        active_checkpoint_keys=_active_checkpoint_keys() | video_keys,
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
    report = cleanup_stale_storage(
        settings.temp_storage_dir,
        checkpoint_ttl_seconds=settings.enhance_checkpoint_ttl_seconds,
        temp_storage_ttl_seconds=settings.temp_storage_ttl_seconds,
        now=now,
        protected_filenames=collect_protected_filenames(),
        active_checkpoint_keys=_active_checkpoint_keys(),
        remove_orphan_work_dirs=True,
    )
    with _lock:
        for manifest in report.resumable_manifests:
            if str(manifest.get("kind") or "enhance").lower() != "enhance":
                continue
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


# ---------------------------------------------------------------------------
# Subprocess & Availability Wrappers (also mocked directly in unit tests)
# ---------------------------------------------------------------------------

def _probe_video(input_path: str) -> tuple[float, float, int, int]:
    return probe_video_summary(input_path)


def _modal_seedvr2_available() -> bool:
    return modal_auth_available()


def _modal_flashvsr_available() -> bool:
    return modal_auth_available()


def _real_esrgan_python_runner_path() -> str:
    return spandrel_runner_path()


def _lavasr_audio_runner_path() -> str:
    return lavasr_audio_runner_path()


def _run_subprocess_result(job_id: str, cmd: list[str]) -> ProcessRunResult:
    result = run_progress_process(
        cmd=cmd,
        job=_jobs[job_id],
        lock=_lock,
        popen=subprocess.Popen,
    )
    if result.cancelled:
        raise _CancelledError()
    return result


def _run_subprocess_result_isolated(job_id: str, cmd: list[str], *, cwd: str) -> ProcessRunResult:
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
    result = _run_subprocess_result(job_id, cmd)
    if result.returncode != 0:
        raise _SubprocessError(result.returncode, result.stderr)


def _raise_if_cancelled(job_id: str) -> None:
    with _lock:
        if _jobs[job_id].status == "cancelled":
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
    run_real_esrgan_frames(
        job_id,
        backend=backend,
        real_esrgan_bin=real_esrgan_bin,
        python_executable=python_executable,
        model_path=model_path,
        frames_dir=frames_dir,
        enhanced_dir=enhanced_dir,
        run_cmd=lambda cmd: _run_subprocess_result(job_id, cmd),
        run_isolated=lambda cmd, cwd: _run_subprocess_result_isolated(job_id, cmd, cwd=cwd),
        runner_path=_real_esrgan_python_runner_path(),
    )


# ---------------------------------------------------------------------------
# Strategy Validation & Chunk Processing
# ---------------------------------------------------------------------------

def _fail_backend_validation(job_id: str, message: str) -> None:
    with _lock:
        _jobs[job_id].status = "failed"
        _jobs[job_id].error = message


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

    base_info = {
        "backend": backend,
        "real_esrgan_bin": real_esrgan_bin,
        "real_esrgan_python": real_esrgan_python,
        "real_esrgan_model_path": real_esrgan_model_path,
        "flashvsr_runner": None,
        "seedvr2_runner": None,
        "seedvr2_python": None,
        "seedvr2_cli_path": None,
        "seedvr2_model_dir": None,
    }

    if strategy == "flashvsr":
        if not _modal_flashvsr_available():
            _fail_backend_validation(job_id, _flashvsr_install_or_modal_message())
            return None
        return {**base_info, "flashvsr_runner": "modal"}

    if strategy == "seedvr2":
        runner_pref = getattr(settings, "seedvr2_runner", "auto")
        has_modal = _modal_seedvr2_available()
        seedvr2_python = _resolve_seedvr2_python(settings.seedvr2_python)
        seedvr2_cli_path = _resolve_seedvr2_cli_path(settings.seedvr2_cli_path)
        seedvr2_model_dir = _resolve_seedvr2_model_dir(settings.seedvr2_model_dir)
        has_local = bool(seedvr2_python and seedvr2_cli_path and seedvr2_model_dir)

        selected_runner = (
            "modal" if (runner_pref in ("modal", "auto") and has_modal)
            else "local" if (runner_pref in ("local", "auto") and has_local)
            else None
        )
        if selected_runner is None:
            _fail_backend_validation(job_id, _seedvr2_install_or_modal_message())
            return None
        return {
            **base_info,
            "seedvr2_runner": selected_runner,
            "seedvr2_python": seedvr2_python,
            "seedvr2_cli_path": seedvr2_cli_path,
            "seedvr2_model_dir": seedvr2_model_dir,
        }

    missing_ncnn = backend == "ncnn" and not real_esrgan_bin
    missing_python = backend == "python" and (not real_esrgan_python or not real_esrgan_model_path)
    missing_auto = backend == "auto" and not real_esrgan_bin and (not real_esrgan_python or not real_esrgan_model_path)
    if missing_ncnn or missing_python or missing_auto:
        _fail_backend_validation(job_id, _real_esrgan_install_message())
        return None
    return base_info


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
                raise RuntimeError(_seedvr2_install_or_modal_message())
            run_seedvr2_local_chunk(
                python_executable=seedvr2_python,
                cli_path=seedvr2_cli_path,
                model_dir=seedvr2_model_dir,
                dit_model=seedvr2_dit_model,
                batch_size=seedvr2_batch_size,
                vae_tiled=seedvr2_vae_tiled,
                chunk_path=chunk_path,
                enhanced_chunk=enhanced_chunk,
                target_height=target_height,
                run_isolated=lambda cmd, cwd: _run_subprocess_result_isolated(job_id, cmd, cwd=cwd),
            )
            return chunk_index, enhanced_chunk

        # Real-ESRGAN fast path: stream raw frames directly through Spandrel piped runner.
        tried_python_pipe = False
        if backend in {"auto", "python"} and real_esrgan_python and real_esrgan_model_path:
            tried_python_pipe = True
            try:
                run_spandrel_pipe_chunk(
                    python_executable=real_esrgan_python,
                    model_path=real_esrgan_model_path,
                    chunk_path=chunk_path,
                    enhanced_chunk=enhanced_chunk,
                    width=width,
                    height=height,
                    fps=fps,
                    target_height=target_height,
                    ffmpeg_exe=ffmpeg_exe,
                    run_isolated=lambda cmd, cwd: _run_subprocess_result_isolated(job_id, cmd, cwd=cwd),
                    runner_path=_real_esrgan_python_runner_path(),
                )
                return chunk_index, enhanced_chunk
            except _CancelledError:
                raise
            except Exception as error:
                if backend == "python" or not real_esrgan_bin:
                    raise
                logger.warning(
                    "[%s] Spandrel piped backend failed on chunk %s; falling back to ncnn: %s",
                    job_id, chunk_index, error,
                )
                cleanup_paths([enhanced_chunk, tmp_chunk])

        try:
            os.makedirs(frames_dir)
            os.makedirs(enhanced_dir)
            _run_subprocess(job_id, [ffmpeg_exe, "-y", "-i", chunk_path, os.path.join(frames_dir, "%08d.png")])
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
                ffmpeg_exe, "-y", "-framerate", str(fps),
                "-i", os.path.join(enhanced_dir, "%08d.png"),
                "-vf", f"scale=-2:{target_height}",
                "-c:v", "libx264", "-crf", "18", "-preset", "slow", "-pix_fmt", "yuv420p",
                tmp_chunk,
            ])
            os.replace(tmp_chunk, enhanced_chunk)
            return chunk_index, enhanced_chunk
        finally:
            cleanup_paths([tmp_chunk])
            shutil.rmtree(frames_dir, ignore_errors=True)
            shutil.rmtree(enhanced_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Job Pipeline Stages
# ---------------------------------------------------------------------------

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
            res = (
                _run_subprocess_result_isolated(job_id, cmd, cwd=cwd)
                if cwd is not None
                else _run_subprocess_result(job_id, cmd)
            )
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


def _prepare_cropped_video(
    job_id: str,
    *,
    ckpt_dir: Path,
    manifest: dict[str, Any],
    source_path: str,
    width: int,
    height: int,
    duration: float,
    ffmpeg_exe: str,
    settings,
) -> tuple[str, int, int]:
    """Reuse or compute auto-cropped source video when black letterbox borders exist."""
    cropped_video_path = str(ckpt_dir / "source_cropped.mp4")
    crop_state = manifest.get("crop_state", "pending")
    if crop_state == "done" and os.path.isfile(cropped_video_path) and os.path.getsize(cropped_video_path) > 0:
        cw = int(manifest.get("cropped_width") or width)
        ch = int(manifest.get("cropped_height") or height)
        logger.info(f"[{job_id}] Reusing checkpointed cropped video ({cw}x{ch})")
        return cropped_video_path, cw, ch

    if not settings.enhance_auto_crop or crop_state == "none":
        return source_path, width, height

    def _run_crop_probe(cmd: list[str]) -> tuple[int, str]:
        with _global_slot(job_id):
            res = _run_subprocess_result(job_id, cmd)
            return res.returncode, res.stderr

    crop_box = detect_letterbox_crop(
        source_path, width, height, duration=duration, ffmpeg_exe=ffmpeg_exe, run_cmd=_run_crop_probe,
    )
    ttl_seconds = settings.enhance_checkpoint_ttl_seconds
    if crop_box is None:
        update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, crop_state="none")
        return source_path, width, height

    cw, ch, cx, cy = crop_box
    tmp_cropped = f"{cropped_video_path}.tmp.mp4"
    logger.info(f"[{job_id}] Auto-cropping black letterbox borders: {width}x{height} -> {cw}x{ch} (offset {cx},{cy})")
    with _global_slot(job_id):
        _run_subprocess(job_id, [
            ffmpeg_exe, "-y", "-i", source_path, "-an",
            "-vf", f"crop={cw}:{ch}:{cx}:{cy}",
            "-c:v", "libx264", "-crf", "12", "-preset", "fast", "-pix_fmt", "yuv420p",
            tmp_cropped,
        ])
    if os.path.isfile(tmp_cropped) and os.path.getsize(tmp_cropped) > 0:
        os.replace(tmp_cropped, cropped_video_path)
        update_checkpoint_manifest(
            ckpt_dir, manifest, ttl_seconds=ttl_seconds, crop_state="done",
            cropped_width=cw, cropped_height=ch, crop_box=[cw, ch, cx, cy],
        )
        return cropped_video_path, cw, ch

    cleanup_paths([tmp_cropped])
    update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, crop_state="none")
    return source_path, width, height


def _split_source_chunks(
    job_id: str,
    *,
    ckpt_dir: Path,
    manifest: dict[str, Any],
    chunks_dir: str,
    video_for_chunks: str,
    chunk_duration: int,
    ffmpeg_exe: str,
    ttl_seconds: int,
) -> list[str]:
    existing_chunks = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
    recorded_total = int(manifest.get("total_chunks") or 0)
    if manifest.get("split_done") and recorded_total > 0 and len(existing_chunks) == recorded_total:
        logger.info(f"[{job_id}] Reusing {len(existing_chunks)} checkpointed source chunks")
        return existing_chunks

    for stale_chunk in existing_chunks:
        cleanup_paths([stale_chunk])
    with _global_slot(job_id):
        _run_subprocess(job_id, [
            ffmpeg_exe, "-y", "-i", video_for_chunks, "-c", "copy", "-map", "0:v",
            "-f", "segment", "-segment_time", str(chunk_duration), "-reset_timestamps", "1",
            os.path.join(chunks_dir, "chunk_%04d.mp4"),
        ])
    chunk_files = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*.mp4")))
    if not chunk_files:
        raise RuntimeError("No chunks created from video split")
    update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, split_done=True, total_chunks=len(chunk_files))
    return chunk_files


def _execute_pending_chunks(
    job: EnhanceJob,
    *,
    strategy: str,
    backends: dict[str, Any],
    settings,
    ckpt_dir: Path,
    manifest: dict[str, Any],
    chunk_files: list[str],
    enhanced_dir_root: str,
    scratch_root: str,
    ffmpeg_exe: str,
    fps: float,
    width: int,
    height: int,
    target_height: int,
) -> list[str]:
    total_chunks = len(chunk_files)
    already_done = valid_completed_chunks(ckpt_dir, total_chunks, manifest.get("completed_chunks"))
    done_set = set(already_done)
    enhanced_chunks: list[str | None] = [
        os.path.join(enhanced_dir_root, f"enhanced_chunk_{idx:04d}.mp4") if idx in done_set else None
        for idx in range(total_chunks)
    ]

    completed_chunks = len(already_done)
    pending_indices = [idx for idx in range(total_chunks) if idx not in done_set]
    seedvr2_runner = backends.get("seedvr2_runner") or "local"
    plan = resolve_execution_plan(
        strategy,
        seedvr2_runner=seedvr2_runner,
        pending_count=len(pending_indices),
        settings=settings,
        max_local_workers=MAX_CHUNK_WORKERS,
    )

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
            f"[{job.job_id}] Enhancing {len(pending_indices)}/{total_chunks} remaining chunks "
            f"(strategy={strategy}, runner={runner_label}, resumed={completed_chunks}, workers={plan.chunk_workers})"
        )
        ckpt_lock = threading.Lock()
        ttl_seconds = settings.enhance_checkpoint_ttl_seconds
        with ThreadPoolExecutor(max_workers=plan.chunk_workers, thread_name_prefix=f"enhance-{job.job_id[:8]}") as executor:
            futures = [
                executor.submit(
                    _process_chunk,
                    job_id=job.job_id,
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
                    seedvr2_batch_size=plan.seedvr2_batch_size,
                    seedvr2_vae_tiled=plan.seedvr2_vae_tiled,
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
                            ckpt_dir, manifest, ttl_seconds=ttl_seconds, completed_chunks=sorted(done_set),
                        )
                    with _lock:
                        if job.status == "cancelled":
                            raise _CancelledError()
                        job.completed_chunks = completed_chunks
                        job.expires_at = manifest["expires_at"]
                        job.phase = f"enhancing {completed_chunks}/{total_chunks}"
                        job.progress = 5 + int((completed_chunks / total_chunks) * 85)
            except Exception:
                for future in futures:
                    future.cancel()
                _kill_job_processes(job)
                raise

    if any(chunk is None for chunk in enhanced_chunks):
        raise RuntimeError("One or more chunks did not finish enhancing")
    return [chunk for chunk in enhanced_chunks if chunk is not None]


def _assemble_and_save_output(
    job: EnhanceJob,
    *,
    ordered_chunks: list[str],
    scratch_root: str,
    ffmpeg_exe: str,
    has_audio: bool,
    audio_path: str,
    tmp_out_path: str,
    out_path: str,
    out_filename: str,
    duration: float,
    strategy: str,
    settings,
) -> None:
    with _lock:
        job.phase = "assembling"
        job.progress = 92

    concat_list = os.path.join(scratch_root, "concat_list.txt")
    with open(concat_list, "w") as f:
        for chunk in ordered_chunks:
            f.write(f"file '{chunk}'\n")

    with _global_slot(job.job_id):
        _run_subprocess(
            job.job_id,
            build_concat_mux_command(
                ffmpeg_exe=ffmpeg_exe,
                concat_list_path=concat_list,
                output_path=tmp_out_path,
                audio_path=audio_path if has_audio else None,
            ),
        )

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
    logger.info(f"[{job.job_id}] Done: {out_filename} (strategy={strategy})")

    if job.title:
        try:
            from app.db import SessionLocal, create_video_record

            with SessionLocal() as db:
                create_video_record(
                    db, result_url, category="enhanced", title=f"{job.title} (Upscaled)",
                    duration=duration, source="enhance",
                )
        except Exception as exc:
            logger.warning(f"Could not save enhanced video to DB: {exc}")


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
    chunk_duration = resolve_strategy_chunk_duration(strategy, settings, fallback_duration=CHUNK_DURATION)
    out_filename = f"enhanced_{job_id}.mp4"
    out_path = os.path.join(settings.temp_storage_dir, out_filename)
    tmp_out_path = os.path.join(settings.temp_storage_dir, f".{out_filename}.tmp.mp4")

    ckpt_dir: Optional[Path] = None
    manifest: Optional[dict[str, Any]] = None
    scratch_root: Optional[str] = None

    try:
        backends = _validate_strategy_backends(job_id, strategy, settings)
        if backends is None:
            return

        fps, duration, width, height = _probe_video(job.input_path)
        ckpt_key_height = _target_enhance_height(height, strategy=strategy)
        checkpoint_key = _unique_checkpoint_key(
            job_id,
            job.checkpoint_key or compute_checkpoint_key(
                job.input_path, strategy=strategy, target_height=ckpt_key_height,
                restore_audio=settings.enhance_audio_restore, chunk_duration=chunk_duration,
            ),
        )
        ckpt_dir, manifest, _ = prepare_checkpoint(
            temp_storage_dir=settings.temp_storage_dir, checkpoint_key=checkpoint_key,
            job_id=job_id, input_path=job.input_path, strategy=strategy, title=job.title,
            cleanup_input=job.cleanup_input, fps=fps, duration=duration, width=width, height=height,
            target_height=ckpt_key_height, chunk_duration=chunk_duration, ttl_seconds=ttl_seconds,
        )
        source_path = str(manifest["source_path"])
        chunks_dir = str(ckpt_dir / "chunks")
        enhanced_dir_root = str(ckpt_dir / "enhanced")
        scratch_root = str(ckpt_dir / "scratch")
        for d in (chunks_dir, enhanced_dir_root, scratch_root):
            os.makedirs(d, exist_ok=True)

        with _lock:
            job.input_path = source_path
            job.checkpoint_key = checkpoint_key
            job.checkpoint_dir = str(ckpt_dir)
            job.resumable = True
            job.expires_at = manifest["expires_at"]
            job.phase = "splitting"
            job.progress = 1

        if job.cleanup_input and orig_input_path and orig_input_path != source_path:
            cleanup_paths([orig_input_path])

        audio_path = str(ckpt_dir / "audio.m4a")
        audio_state = manifest.get("audio_state", "pending")
        if audio_state == "ready" and os.path.isfile(audio_path) and os.path.getsize(audio_path) > 0:
            has_audio = True
            logger.info(f"[{job_id}] Reusing checkpointed audio track")
        elif audio_state == "none":
            has_audio = False
        else:
            has_audio = _prepare_audio_track(
                job_id, input_path=source_path, tmp_base=scratch_root, audio_path=audio_path,
                ffmpeg_exe=ffmpeg_exe, python_executable=backends["real_esrgan_python"] or backends["seedvr2_python"],
                restore_audio=settings.enhance_audio_restore,
            )
            update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, audio_state="ready" if has_audio else "none")
            with _lock:
                job.expires_at = manifest["expires_at"]

        video_for_chunks, width, height = _prepare_cropped_video(
            job_id, ckpt_dir=ckpt_dir, manifest=manifest, source_path=source_path,
            width=width, height=height, duration=duration, ffmpeg_exe=ffmpeg_exe, settings=settings,
        )
        target_height = _target_enhance_height(height, strategy=strategy)
        chunk_files = _split_source_chunks(
            job_id, ckpt_dir=ckpt_dir, manifest=manifest, chunks_dir=chunks_dir,
            video_for_chunks=video_for_chunks, chunk_duration=chunk_duration,
            ffmpeg_exe=ffmpeg_exe, ttl_seconds=ttl_seconds,
        )
        ordered_chunks = _execute_pending_chunks(
            job, strategy=strategy, backends=backends, settings=settings,
            ckpt_dir=ckpt_dir, manifest=manifest, chunk_files=chunk_files,
            enhanced_dir_root=enhanced_dir_root, scratch_root=scratch_root,
            ffmpeg_exe=ffmpeg_exe, fps=fps, width=width, height=height, target_height=target_height,
        )
        _assemble_and_save_output(
            job, ordered_chunks=ordered_chunks, scratch_root=scratch_root, ffmpeg_exe=ffmpeg_exe,
            has_audio=has_audio, audio_path=audio_path, tmp_out_path=tmp_out_path,
            out_path=out_path, out_filename=out_filename, duration=duration,
            strategy=strategy, settings=settings,
        )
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
                update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=ttl_seconds, status="failed", error=str(e))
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
        if getattr(job, "cleanup_input", True):
            paths_to_clean = [orig_input_path] if orig_input_path else []
            if ckpt_dir is not None and (not ckpt_dir.exists() or job.status in ("done", "cancelled")):
                if job.input_path:
                    paths_to_clean.append(job.input_path)
            cleanup_paths(list(dict.fromkeys(paths_to_clean)))
