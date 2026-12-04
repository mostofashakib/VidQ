"""
Async video recording queue.

Jobs are enqueued and processed by per-job background threads capped at five
active downloads. Overflow jobs remain queued until an active thread exits.
The API returns immediately with a job_id so the client can poll
/queue/{job_id} for status, or DELETE it to cancel.
"""
import asyncio
import os
import threading
import time
import uuid
import logging
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse, unquote
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger("VideoQueue")

MAX_DOWNLOAD_WORKERS = 5


def _fallback_title(url: str) -> str:
    """Create a stable title when LLM metadata extraction is unavailable."""
    parsed = urlparse(url)
    path_name = unquote(parsed.path.rstrip("/").split("/")[-1])
    if path_name:
        base_name = path_name.rsplit(".", 1)[0]
        cleaned = base_name.replace("_", " ").replace("-", " ").strip()
        if cleaned:
            return cleaned[:120]
    if parsed.netloc:
        return parsed.netloc
    return url[:120] or "Video"


class JobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    INTERRUPTED = "interrupted"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class RecordingJob:
    job_id: str
    url: str
    category: str
    token: str
    status: JobStatus = JobStatus.QUEUED
    result: Optional[dict] = None
    error: Optional[str] = None
    phase: Optional[str] = None               # current pipeline phase
    started_at: Optional[float] = None        # time.time() when processing began
    recording_started_at: Optional[float] = None  # time.time() when MediaRecorder fired
    download_progress: int = 0                # 0-100, ffmpeg / screencast percentage
    recording_duration: Optional[int] = None  # progress target; detected video duration
    resumable: bool = False
    recorded_seconds: float = 0.0
    last_media_time_s: float = 0.0
    checkpoint_segments: int = 0
    checkpoint_key: Optional[str] = None
    checkpoint_dir: Optional[str] = None
    expires_at: Optional[float] = None
    # Set for videos expanded from an album page: the page (sent as Referer)
    # and the album's title and poster for this video.
    referer: Optional[str] = None
    title_hint: Optional[str] = None
    thumbnail_hint: Optional[str] = None
    # Per-job cancellation flag checked during the recording sleep
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)


def _video_payload(video) -> dict:
    return {
        "id": video.id,
        "url": video.url,
        "category": video.category,
        "title": video.title,
        "duration": video.duration,
        "thumbnail": video.thumbnail,
        "source": video.source,
        "created_at": video.created_at.isoformat() if video.created_at else None,
    }


def _save_video_to_db(job: "RecordingJob", result: dict, temp_video_url: Optional[str]) -> dict:
    """Persist the downloaded video to the database and return the enriched result dict."""
    from app.db import SessionLocal, Video, create_video_record

    video_url = result.get("video_url") or job.url
    title = result.get("title")
    duration = result.get("duration")
    thumbnail = result.get("thumbnail")

    db = SessionLocal()
    try:
        existing = db.query(Video).filter(Video.url == video_url.strip().lower()).first()
        if not existing and title and title.strip() not in ("", "Untitled Video", "Video"):
            existing = db.query(Video).filter(Video.title == title.strip()).first()

        if not existing:
            v = create_video_record(
                db,
                video_url,
                category=job.category,
                title=title,
                duration=duration,
                thumbnail=thumbnail,
            )
            result["db_id"] = v.id
            result["video"] = _video_payload(v)
            logger.info(f"Job {job.job_id} saved video id={v.id}")
        else:
            result["db_id"] = existing.id
            result["video"] = _video_payload(existing)
            logger.info(f"Job {job.job_id} — video already exists.")
    finally:
        db.close()

    return result


class VideoQueue:
    """Thread-safe queue backed by capped per-job daemon threads."""

    def __init__(self, max_workers: int = MAX_DOWNLOAD_WORKERS):
        self._jobs: dict[str, RecordingJob] = {}
        self._queue: list[str] = []
        self._max_workers = max(1, max_workers)
        self._active_count = 0
        self._thread_counter = 0
        self._lock = threading.RLock()
        logger.info(
            f"VideoQueue initialized with capped per-job threads "
            f"(max active downloads: {self._max_workers})."
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def enqueue(
        self,
        url: str,
        category: str,
        token: str,
        referer: Optional[str] = None,
        title_hint: Optional[str] = None,
        thumbnail_hint: Optional[str] = None,
    ) -> RecordingJob:
        job = RecordingJob(
            job_id=uuid.uuid4().hex, url=url, category=category, token=token,
            referer=referer, title_hint=title_hint, thumbnail_hint=thumbnail_hint,
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._queue.append(job.job_id)
            queue_position = self._queue.index(job.job_id)
            self._start_available_jobs_locked()
        logger.info(
            f"Enqueued job {job.job_id} for URL: {url} "
            f"(pending position: {queue_position})"
        )
        return job

    def get(self, job_id: str) -> Optional[RecordingJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def position(self, job_id: str) -> int:
        """Return 0-indexed queue position. -1 if not pending."""
        with self._lock:
            try:
                return self._queue.index(job_id)
            except ValueError:
                return -1

    def cancel(self, job_id: str) -> bool:
        """
        Cancel a job.
        - QUEUED jobs are removed from the queue immediately.
        - INTERRUPTED / resumable FAILED jobs clear their checkpoint and mark cancelled.
        - PROCESSING jobs receive a cancel_event signal; the recording
          loop will stop at the next 1-second tick.
        Returns True if the job existed and was cancellable.
        """
        from app.services.checkpoint_store import remove_checkpoint

        ckpt_to_remove: Optional[str] = None
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            if job.status == JobStatus.QUEUED:
                if job_id in self._queue:
                    self._queue.remove(job_id)
                ckpt_to_remove = job.checkpoint_dir
                job.resumable = False
                job.status = JobStatus.CANCELLED
                logger.info(f"Job {job_id} cancelled while queued.")
            elif job.status == JobStatus.INTERRUPTED or (job.status == JobStatus.FAILED and job.resumable):
                ckpt_to_remove = job.checkpoint_dir
                job.resumable = False
                job.status = JobStatus.CANCELLED
                logger.info(f"Idle checkpoint job {job_id} cancelled and cleaned up.")
            elif job.status == JobStatus.PROCESSING:
                job.cancel_event.set()
                logger.info(f"Cancel signal sent to processing job {job_id}.")
                return True
            else:
                return False
        if ckpt_to_remove:
            remove_checkpoint(Path(ckpt_to_remove))
        return True

    def active_checkpoint_keys(self) -> set[str]:
        with self._lock:
            return {
                job.checkpoint_key
                for job in self._jobs.values()
                if job.checkpoint_key and job.status in (JobStatus.QUEUED, JobStatus.PROCESSING)
            }

    def list_jobs(self) -> list[RecordingJob]:
        with self._lock:
            return list(self._jobs.values())

    def resume(self, job_id: str) -> RecordingJob:
        """Re-queue an interrupted or failed recording job from its saved checkpoint."""
        from app.config import get_settings
        from app.services.checkpoint_store import (
            is_manifest_stale,
            read_manifest,
            remove_checkpoint,
            update_checkpoint_manifest,
            valid_recording_segments,
        )

        settings = get_settings()
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError("Job not found")
            if job.status in (JobStatus.QUEUED, JobStatus.PROCESSING):
                return job
            if job.status not in (JobStatus.INTERRUPTED, JobStatus.FAILED) or not job.resumable or not job.checkpoint_dir:
                raise ValueError("Job has no active checkpoint to resume")

            ckpt_dir = Path(job.checkpoint_dir)
            manifest = read_manifest(ckpt_dir)
            now = time.time()
            ttl = settings.enhance_checkpoint_ttl_seconds
            if not manifest or is_manifest_stale(manifest, now=now, ttl_seconds=ttl):
                job.resumable = False
                remove_checkpoint(ckpt_dir)
                raise ValueError("Checkpoint has expired or is missing")
            segs = valid_recording_segments(ckpt_dir, manifest.get("segments"))
            if not segs:
                job.resumable = False
                remove_checkpoint(ckpt_dir)
                raise ValueError("Checkpoint contains no valid recorded segments")

            update_checkpoint_manifest(
                ckpt_dir,
                manifest,
                ttl_seconds=ttl,
                now=now,
                job_id=job.job_id,
                status="in_progress",
                error=None,
            )
            job.cancel_event.clear()
            job.error = None
            job.phase = "queued"
            job.status = JobStatus.QUEUED
            job.recorded_seconds = round(sum(float(s.get("duration_s") or 0.0) for s in segs), 3)
            job.last_media_time_s = max([float(s.get("end_s") or 0.0) for s in segs], default=0.0)
            job.checkpoint_segments = len(segs)
            job.expires_at = manifest.get("expires_at")
            self._queue.append(job.job_id)
            self._start_available_jobs_locked()
            return job

    def reconcile_checkpoints_on_startup(self, now: Optional[float] = None) -> int:
        """Restore valid incomplete recording checkpoints as INTERRUPTED jobs after restart."""
        from app.config import get_settings
        from app.services.checkpoint_store import (
            checkpoint_dir_for,
            cleanup_stale_storage,
            collect_protected_filenames,
            valid_recording_segments,
        )

        settings = get_settings()
        os.makedirs(settings.temp_storage_dir, exist_ok=True)
        report = cleanup_stale_storage(
            settings.temp_storage_dir,
            checkpoint_ttl_seconds=settings.enhance_checkpoint_ttl_seconds,
            temp_storage_ttl_seconds=settings.temp_storage_ttl_seconds,
            now=now,
            protected_filenames=collect_protected_filenames(),
            active_checkpoint_keys=self.active_checkpoint_keys(),
            remove_orphan_work_dirs=False,
        )
        restored = 0
        with self._lock:
            for manifest in report.resumable_manifests:
                if str(manifest.get("kind") or "").lower() != "recording":
                    continue
                job_id = str(manifest.get("job_id") or uuid.uuid4().hex)
                existing = self._jobs.get(job_id)
                if existing and existing.status in (JobStatus.QUEUED, JobStatus.PROCESSING):
                    continue
                ckpt_key = str(manifest["checkpoint_key"])
                ckpt_dir = checkpoint_dir_for(settings.temp_storage_dir, ckpt_key)
                segs = valid_recording_segments(ckpt_dir, manifest.get("segments"))
                if not segs:
                    continue
                dur = manifest.get("duration_s")
                rec_s = round(sum(float(s.get("duration_s") or 0.0) for s in segs), 3)
                pct = min(99, max(0, int((rec_s / float(dur)) * 100))) if dur and float(dur) > 0 else 0
                job = RecordingJob(
                    job_id=job_id,
                    url=str(manifest.get("url") or ""),
                    category=str(manifest.get("category") or "general"),
                    token="",
                    status=JobStatus.INTERRUPTED,
                    error=manifest.get("error"),
                    phase="interrupted",
                    download_progress=pct,
                    recording_duration=int(dur) if dur else None,
                    resumable=True,
                    recorded_seconds=rec_s,
                    last_media_time_s=float(manifest.get("last_media_time_s") or 0.0),
                    checkpoint_segments=len(segs),
                    checkpoint_key=ckpt_key,
                    checkpoint_dir=str(ckpt_dir),
                    expires_at=manifest.get("expires_at"),
                    referer=manifest.get("referer"),
                    title_hint=manifest.get("title_hint"),
                    thumbnail_hint=manifest.get("thumbnail_hint"),
                )
                self._jobs[job.job_id] = job
                restored += 1
        if restored:
            logger.info(f"Startup recording checkpoint recovery: restored {restored} resumable download(s).")
        return restored

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    def _start_available_jobs_locked(self) -> None:
        """
        Start one independent daemon thread per pending job until the cap is hit.
        Caller must hold self._lock.
        """
        while self._active_count < self._max_workers and self._queue:
            job_id = self._queue.pop(0)
            job = self._jobs.get(job_id)
            if not job:
                logger.warning(f"Missing queued job {job_id}, skipping.")
                continue
            if job.status == JobStatus.CANCELLED:
                logger.info(f"Skipping cancelled queued job {job_id}.")
                continue

            self._active_count += 1
            self._thread_counter += 1
            thread_index = self._thread_counter
            thread = threading.Thread(
                target=self._thread_entry,
                args=(job, thread_index),
                name=f"video-download-job-{job.job_id[:8]}",
                daemon=True,
            )
            logger.info(
                f"Starting isolated download thread {thread.name} "
                f"({self._active_count}/{self._max_workers} active)."
            )
            thread.start()

    def _thread_entry(self, job: RecordingJob, thread_index: int) -> None:
        from app.services.global_semaphore import global_job_semaphore
        # Block here (job stays "queued") until a global slot is available.
        global_job_semaphore.acquire()
        try:
            self._process(job, thread_index=thread_index)
        finally:
            global_job_semaphore.release()
            with self._lock:
                self._active_count = max(0, self._active_count - 1)
                logger.info(
                    f"Download thread finished for job {job.job_id}; "
                    f"{self._active_count}/{self._max_workers} active."
                )
                self._start_available_jobs_locked()

    def _process(self, job: RecordingJob, thread_index: int = 0):
        if job.status == JobStatus.CANCELLED:
            logger.info(f"Skipping cancelled job {job.job_id}.")
            return

        logger.info(
            f"Thread {thread_index} processing isolated download job "
            f"{job.job_id} — {job.url}"
        )
        with self._lock:
            if job.status == JobStatus.CANCELLED:
                logger.info(f"Skipping cancelled job {job.job_id}.")
                return
            job.status = JobStatus.PROCESSING
            job.started_at = time.time()

        def _set_phase(phase: str, recording_duration: int | None = None) -> None:
            with self._lock:
                job.phase = phase
                if phase == "heavy_pass_recording":
                    job.recording_started_at = time.time()
                    if recording_duration is not None:
                        job.recording_duration = recording_duration

        def _on_progress(pct: int) -> None:
            with self._lock:
                job.download_progress = pct

        def _on_checkpoint(manifest: dict[str, Any]) -> None:
            from app.config import get_settings
            from app.services.checkpoint_store import checkpoint_dir_for

            settings = get_settings()
            ckpt_key = manifest.get("checkpoint_key")
            segs = manifest.get("segments") or []
            with self._lock:
                job.checkpoint_key = ckpt_key
                if ckpt_key:
                    job.checkpoint_dir = str(checkpoint_dir_for(settings.temp_storage_dir, ckpt_key))
                job.recorded_seconds = float(manifest.get("recorded_seconds") or 0.0)
                job.last_media_time_s = float(manifest.get("last_media_time_s") or 0.0)
                job.checkpoint_segments = len(segs)
                job.expires_at = manifest.get("expires_at")
                job.resumable = bool(segs)

        async def _actual_work():
            from app.services.scraper import run_extraction, USER_AGENTS
            from app.state import llm_manager
            from app.services.scraper.metadata import video_metadata
            import random

            user_agent = random.choice(USER_AGENTS)
            html, _screenshot, network_video_urls, thumbnail_url, temp_video_url = await run_extraction(
                url=job.url,
                user_agent=user_agent,
                llm_manager=llm_manager,
                max_record_seconds=None,
                cancel_event=job.cancel_event,
                phase_callback=_set_phase,
                progress_callback=_on_progress,
                referer=job.referer,
                job_id=job.job_id,
                category=job.category,
                title_hint=job.title_hint,
                thumbnail_hint=job.thumbnail_hint,
                checkpoint_callback=_on_checkpoint,
            )

            fallback_url = network_video_urls[0] if network_video_urls else job.url
            result = await video_metadata(llm_manager, html, job.url, temp_video_url or fallback_url)
            result["title"] = result["title"] or _fallback_title(job.url)
            result["thumbnail"] = result["thumbnail"] or thumbnail_url
            if job.title_hint:
                result["title"] = job.title_hint
            result["thumbnail"] = result.get("thumbnail") or job.thumbnail_hint
            return result, temp_video_url

        async def _run_with_cancel_watcher():
            """
            Runs _actual_work as an asyncio Task while a watcher task polls
            cancel_event every 300 ms and cancels the main task if it fires.
            This makes cancel_event effective at ANY await point inside the job
            (LLM calls, Playwright navigation, recording sleep, etc.).
            """
            main_task = asyncio.create_task(_actual_work())

            async def _watch():
                while not main_task.done():
                    if job.cancel_event.is_set():
                        main_task.cancel()
                        return
                    await asyncio.sleep(0.3)

            watch_task = asyncio.create_task(_watch())
            try:
                return await main_task
            finally:
                watch_task.cancel()
                try:
                    await watch_task
                except (asyncio.CancelledError, Exception):
                    pass

        try:
            result, temp_video_url = asyncio.run(_run_with_cancel_watcher())

            if job.cancel_event.is_set():
                with self._lock:
                    job.status = JobStatus.CANCELLED
                logger.info(f"Job {job.job_id} marked cancelled after processing.")
                return

            result = _save_video_to_db(job, result, temp_video_url)

            with self._lock:
                job.result = result
                job.status = JobStatus.DONE
            logger.info(f"Job {job.job_id} completed successfully.")

        except asyncio.CancelledError:
            with self._lock:
                job.status = JobStatus.CANCELLED
            logger.info(f"Job {job.job_id} cancelled.")
        except Exception as e:
            logger.error(f"Job {job.job_id} failed: {e}", exc_info=True)
            with self._lock:
                job.status = JobStatus.FAILED
                job.error = str(e)


# Module-level singleton
video_queue = VideoQueue()
