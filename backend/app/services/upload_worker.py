import os
import queue
import subprocess
import tempfile
import threading
import logging
from pathlib import Path
from typing import Optional

import imageio_ffmpeg

from app.config import get_settings
from app.db import SessionLocal, create_video_record
from app.services.audio_restore import (
    is_low_quality_audio,
    probe_audio_quality,
    remux_video_with_audio,
    resolve_enhance_python,
    restore_audio_to_m4a,
)
from app.services.ffmpeg_utils import (
    TARGET_PIX_FMT,
    TARGET_SAMPLE_RATE,
    build_normalize_command,
    output_file_is_valid,
    probe_duration,
    run_progress_process,
)
from app.services.video_utils import (
    probe_video_details,
    resolve_enhance_model_path,
    spandrel_runner_path,
)
from app.services.worker_runtime import (
    WorkerPoolState,
    cancel_registered_job,
    cleanup_paths,
    enqueue_registered_job,
    ensure_worker_pool,
    get_registered_job,
    new_job_id,
    process_queued_job,
)

logger = logging.getLogger("UploadWorker")

MAX_WORKERS = 5

_jobs: dict[str, "UploadJob"] = {}
_lock = threading.Lock()
_task_queue: queue.Queue = queue.Queue()

# Pool workers are started once and live for the process lifetime.
_pool_state = WorkerPoolState()


class UploadJob:
    def __init__(self, job_id: str, filename: str):
        self.job_id = job_id
        self.filename = filename
        self.status = "queued"  # queued | processing | done | failed | cancelled
        self.video_id: Optional[int] = None
        self.error: Optional[str] = None
        self.scale_progress: int = 0  # 0-100, updated during ffmpeg scaling
        self._proc: Optional[subprocess.Popen] = None


# ---------------------------------------------------------------------------
# Pool management
# ---------------------------------------------------------------------------

def _ensure_pool() -> None:
    ensure_worker_pool(
        _pool_state,
        max_workers=MAX_WORKERS,
        target=_worker_loop,
        name_prefix="upload-worker",
        logger=logger,
        label="Upload",
    )


def _worker_loop() -> None:
    """One persistent worker: pull jobs from the queue and process them sequentially."""
    while True:
        job_id, file_path, original_name = _task_queue.get()
        try:
            process_queued_job(
                job_id=job_id,
                jobs=_jobs,
                lock=_lock,
                logger=logger,
                cleanup_cancelled=lambda job: cleanup_paths([file_path]),
                picked_message=lambda job: f"[{job.job_id}] Worker picked up {original_name}",
                process=lambda job: _process_job(job.job_id, file_path, original_name),
            )
        except Exception as e:
            logger.error(f"Worker loop error for {job_id}: {e}", exc_info=True)
        finally:
            _task_queue.task_done()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get_job(job_id: str) -> Optional[UploadJob]:
    return get_registered_job(_jobs, _lock, job_id)


def cancel_job(job_id: str) -> bool:
    """Cancel a queued or processing job. Returns True if cancelled."""
    return cancel_registered_job(_jobs, _lock, job_id)


def start_upload_job(file_path: str, original_name: str) -> str:
    """Save job metadata, enqueue it, return the job_id immediately."""
    _ensure_pool()
    job_id = new_job_id()
    job = UploadJob(job_id=job_id, filename=original_name)
    enqueue_registered_job(_jobs, _lock, _task_queue, job, (job_id, file_path, original_name))
    logger.info(f"[{job_id}] Queued: {original_name} (queue depth: {_task_queue.qsize()})")
    return job_id


# ---------------------------------------------------------------------------
# Internal processing
# ---------------------------------------------------------------------------

def _set_progress(job: UploadJob, pct: int) -> None:
    with _lock:
        job.scale_progress = max(0, min(100, pct))


def _maybe_restore_upload_audio(file_path: str, tmp_dir: str, settings) -> Optional[str]:
    """Restore low-quality audio to a 48 kHz AAC track in tmp_dir if needed."""
    if not settings.enhance_audio_restore:
        return None
    audio_info = probe_audio_quality(file_path)
    if not is_low_quality_audio(audio_info):
        return None
    python_exe = resolve_enhance_python(settings.real_esrgan_python)
    if not python_exe:
        return None
    restored_m4a = os.path.join(tmp_dir, "restored_audio.m4a")
    if restore_audio_to_m4a(
        file_path,
        restored_m4a,
        tmp_dir,
        python_executable=python_exe,
        restore_with_lavasr=True,
    ):
        return restored_m4a
    return None


def _run_ffmpeg_normalize(
    job: UploadJob,
    *,
    input_path: str,
    output_path: str,
    total_duration_s: Optional[float],
    audio_override: Optional[str] = None,
    native_resolution: bool = False,
) -> bool:
    """Run ffmpeg conversion/scaling with progress updates; returns True on success."""
    if not audio_override and not native_resolution:
        cmd = build_normalize_command(input_path=input_path, output_path=output_path)
    else:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [ffmpeg_exe, "-y", "-i", input_path]
        if audio_override:
            cmd.extend(["-i", audio_override, "-map", "0:v:0", "-map", "1:a:0"])
        if native_resolution:
            cmd.extend(["-vf", f"scale=trunc(iw/2)*2:trunc(ih/2)*2,format={TARGET_PIX_FMT}"])
        else:
            cmd.extend([
                "-vf",
                f"scale=1280:720:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format={TARGET_PIX_FMT}",
            ])
        cmd.extend(["-c:v", "libx264", "-crf", "18", "-preset", "slow"])
        if audio_override:
            cmd.extend(["-c:a", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", str(TARGET_SAMPLE_RATE), "-ac", "2"])
        cmd.extend(["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", output_path])

    def update_progress(current_s: float) -> None:
        if not total_duration_s or total_duration_s <= 0:
            return
        _set_progress(job, min(99, int(current_s / total_duration_s * 100)))

    result = run_progress_process(
        cmd=cmd,
        job=job,
        lock=_lock,
        popen=subprocess.Popen,
        on_progress=update_progress,
    )

    if result.cancelled:
        cleanup_paths([output_path])
        return False

    if result.returncode != 0 or not output_file_is_valid(output_path):
        logger.error(f"[{job.job_id}] ffmpeg failed: {result.stderr[-200:]}")
        with _lock:
            job.status = "failed"
            job.error = "Video conversion failed"
        cleanup_paths([output_path])
        return False

    return True


def _try_spandrel_upscale(
    job: UploadJob,
    *,
    input_path: str,
    output_path: str,
    tmp_dir: str,
    width: int,
    height: int,
    fps: float,
    audio_override: Optional[str],
    settings,
) -> tuple[bool, bool]:
    """Upscale <720p upload to 720p via Spandrel 2x pipe. Returns (succeeded, cancelled)."""
    python_exe = resolve_enhance_python(settings.real_esrgan_python)
    model_path = resolve_enhance_model_path(settings.real_esrgan_model_path)
    runner_path = spandrel_runner_path()
    if not python_exe or not model_path or not os.path.isfile(runner_path):
        return False, False

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    upscaled_video = os.path.join(tmp_dir, "spandrel_720p.mp4")

    _set_progress(job, 15)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = run_progress_process(
        cmd=[
            python_exe,
            runner_path,
            "--pipe",
            "--input", input_path,
            "--width", str(width),
            "--height", str(height),
            "--fps", str(fps),
            "--target-height", "720",
            "--model", model_path,
            "--batch-size", "4",
            "--ffmpeg", ffmpeg_exe,
            "--output", upscaled_video,
        ],
        job=job,
        lock=_lock,
        popen=subprocess.Popen,
        cwd=backend_dir,
        env=env,
    )
    if result.cancelled:
        cleanup_paths([upscaled_video])
        return False, True

    if result.returncode != 0 or not output_file_is_valid(upscaled_video):
        logger.warning(f"[{job.job_id}] Spandrel upscale failed (rc={result.returncode}); falling back to ffmpeg")
        cleanup_paths([upscaled_video])
        return False, False

    _set_progress(job, 90)
    mux_cmd = [ffmpeg_exe, "-y", "-i", upscaled_video]
    if audio_override:
        mux_cmd.extend(["-i", audio_override, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy"])
    else:
        mux_cmd.extend([
            "-i", input_path,
            "-map", "0:v:0", "-map", "1:a?",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", str(TARGET_SAMPLE_RATE), "-ac", "2",
        ])
    mux_cmd.extend(["-movflags", "+faststart", output_path])
    mux_res = run_progress_process(cmd=mux_cmd, job=job, lock=_lock, popen=subprocess.Popen)
    if mux_res.cancelled:
        cleanup_paths([upscaled_video, output_path])
        return False, True
    if mux_res.returncode != 0 or not output_file_is_valid(output_path):
        cleanup_paths([upscaled_video, output_path])
        return False, False
    return True, False


def _scale_to_720p(job: UploadJob, file_path: str, total_duration_s: Optional[float] = None) -> Optional[str]:
    """
    Convert and normalize an uploaded video cleanly:
    - Automatically fixes low-quality audio (<44.1kHz or <96kbps) via LavaSR v2.
    - Automatically upscales <720p videos to 720p (Spandrel 2x, falling back to Lanczos).
    - Converts non-MP4 formats (like WebM) to H.264/AAC MP4.
    - Downscales >720p videos to 720p unless the 720p output is larger than the
      higher-quality original, in which case the original is kept.
    """
    settings = get_settings()
    base = os.path.splitext(file_path)[0]
    out_path = f"{base}_converted.mp4"
    is_mp4 = file_path.lower().endswith(".mp4")

    with tempfile.TemporaryDirectory(prefix="vidq_convert_") as tmp_dir:
        audio_override = _maybe_restore_upload_audio(file_path, tmp_dir, settings)
        details = probe_video_details(file_path)

        if details is None:
            logger.info(
                f"[{job.job_id}] Converting to 1280×720 H.264/AAC MP4: "
                f"{os.path.basename(file_path)} → {os.path.basename(out_path)}"
            )
            ok = _run_ffmpeg_normalize(
                job,
                input_path=file_path,
                output_path=out_path,
                total_duration_s=total_duration_s,
                audio_override=audio_override,
            )
            if not ok:
                cleanup_paths([file_path])
                return None
        else:
            width, height, fps, codec = details
            is_h264_mp4 = is_mp4 and codec in ("h264", "avc1")

            if height < 720:
                logger.info(
                    f"[{job.job_id}] Upscaling {width}x{height} (< 720p) to 720p: "
                    f"{os.path.basename(file_path)}"
                )
                upscaled, cancelled = _try_spandrel_upscale(
                    job,
                    input_path=file_path,
                    output_path=out_path,
                    tmp_dir=tmp_dir,
                    width=width,
                    height=height,
                    fps=fps,
                    audio_override=audio_override,
                    settings=settings,
                )
                if cancelled:
                    cleanup_paths([file_path, out_path])
                    return None
                if not upscaled:
                    ok = _run_ffmpeg_normalize(
                        job,
                        input_path=file_path,
                        output_path=out_path,
                        total_duration_s=total_duration_s,
                        audio_override=audio_override,
                    )
                    if not ok:
                        cleanup_paths([file_path])
                        return None

            elif height == 720:
                if is_h264_mp4 and not audio_override:
                    os.replace(file_path, out_path)
                elif is_h264_mp4 and audio_override:
                    if not remux_video_with_audio(file_path, audio_override, out_path):
                        ok = _run_ffmpeg_normalize(
                            job,
                            input_path=file_path,
                            output_path=out_path,
                            total_duration_s=total_duration_s,
                            audio_override=audio_override,
                            native_resolution=True,
                        )
                        if not ok:
                            cleanup_paths([file_path])
                            return None
                else:
                    ok = _run_ffmpeg_normalize(
                        job,
                        input_path=file_path,
                        output_path=out_path,
                        total_duration_s=total_duration_s,
                        audio_override=audio_override,
                        native_resolution=True,
                    )
                    if not ok:
                        cleanup_paths([file_path])
                        return None

            else:
                # height > 720: downscale to 720p, but keep the better-quality original
                # if the downscaled 720p file turns out larger.
                source_for_compare = file_path
                if is_h264_mp4 and audio_override:
                    remuxed_src = os.path.join(tmp_dir, "src_fixed_audio.mp4")
                    if remux_video_with_audio(file_path, audio_override, remuxed_src):
                        source_for_compare = remuxed_src

                ok = _run_ffmpeg_normalize(
                    job,
                    input_path=file_path,
                    output_path=out_path,
                    total_duration_s=total_duration_s,
                    audio_override=audio_override,
                )
                if not ok:
                    cleanup_paths([file_path])
                    return None

                downscaled_size = os.path.getsize(out_path)
                if is_h264_mp4:
                    original_size = os.path.getsize(source_for_compare)
                    if downscaled_size >= original_size:
                        logger.info(
                            f"[{job.job_id}] Downscaled 720p ({downscaled_size // 1024}KB) >= original "
                            f"({original_size // 1024}KB) — keeping better-quality original"
                        )
                        os.replace(source_for_compare, out_path)
                elif downscaled_size >= os.path.getsize(file_path):
                    native_mp4 = os.path.join(tmp_dir, "native_converted.mp4")
                    native_ok = _run_ffmpeg_normalize(
                        job,
                        input_path=file_path,
                        output_path=native_mp4,
                        total_duration_s=total_duration_s,
                        audio_override=audio_override,
                        native_resolution=True,
                    )
                    if native_ok and os.path.getsize(native_mp4) < downscaled_size:
                        logger.info(
                            f"[{job.job_id}] Native MP4 ({os.path.getsize(native_mp4) // 1024}KB) < "
                            f"720p downscale ({downscaled_size // 1024}KB) — keeping original resolution"
                        )
                        os.replace(native_mp4, out_path)

    cleanup_paths([file_path])
    _set_progress(job, 100)
    logger.info(f"[{job.job_id}] Converted → {os.path.basename(out_path)}")
    return out_path


def _process_job(job_id: str, file_path: str, original_name: str) -> None:
    job = _jobs[job_id]
    settings = get_settings()
    title = os.path.splitext(original_name)[0]

    try:
        duration = probe_duration(file_path)
        final_path = _scale_to_720p(job, file_path, total_duration_s=duration)
        if final_path is None:
            return  # cancelled or failed — status already set

        if final_path != file_path:
            duration = probe_duration(final_path) or duration
        final_filename = os.path.basename(final_path)
        video_url = f"{settings.base_url}/temp_storage/{final_filename}"

        db = SessionLocal()
        try:
            db_video = create_video_record(
                db,
                video_url,
                category="uploads",
                title=title,
                duration=duration,
                source="upload",
            )
            with _lock:
                if job.status == "processing":
                    job.status = "done"
                    job.video_id = db_video.id
            logger.info(f"[{job_id}] Done: video_id={db_video.id}")
        finally:
            db.close()

    except Exception as e:
        logger.error(f"[{job_id}] Process error: {e}", exc_info=True)
        with _lock:
            if job.status == "processing":
                job.status = "failed"
                job.error = str(e)
        cleanup_paths([file_path])
