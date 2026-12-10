from fastapi import APIRouter, Depends, HTTPException, Body
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.orm import Session
from app.db import get_db, Video, create_video_record
from app.models import VideoCreate, VideoOut, DEFAULT_CATEGORY, FORBIDDEN_URL_MSG
from app.routers.auth import verify_token
from app.services.file_security import preflight_requests_media_stream, scan_file_for_threats
from app.services.url_safety import is_safe_url, filename_from_url
from app.logging_utils import get_logger, log_suppressed
from typing import List, Optional
import os
import requests
from bs4 import BeautifulSoup
from app.services.llm_manager import FallbackLLMManager
from app.services.scraper import USER_AGENTS
from app.services.scraper.album import fetch_album
import random
from app.config import get_settings
from urllib.parse import urlparse

logger = get_logger("VideoRouter")

METADATA_FETCH_TIMEOUT_SECS = 8   # quick head-request for title/duration
PROXY_DOWNLOAD_TIMEOUT_SECS = 30  # streaming proxy to browser

router = APIRouter()

# Lazy import singletons to avoid circular imports at module load time
def _get_llm_manager() -> FallbackLLMManager:
    from app.state import llm_manager
    return llm_manager

def _get_queue():
    from app.services.queue import video_queue
    return video_queue

def extract_title_and_duration(url: str) -> tuple[str, Optional[float]]:
    try:
        resp = requests.get(url, timeout=METADATA_FETCH_TIMEOUT_SECS, headers={"User-Agent": random.choice(USER_AGENTS)})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        # Title
        title = None
        og = soup.find("meta", property="og:title", content=True)
        if og:
            title = og["content"]
        else:
            t = soup.find("title")
            title = t.text.strip() if t else url
        # Duration
        duration = None
        # Try <video duration>
        video_tag = soup.find("video")
        if video_tag and video_tag.has_attr("duration"):
            try:
                duration = float(video_tag["duration"])
            except (ValueError, TypeError) as exc:
                log_suppressed(logger, "Could not parse <video duration>", exc, level="debug")
        # Try og:video:duration
        ogd = soup.find("meta", property="og:video:duration", content=True)
        if ogd:
            try:
                duration = float(ogd["content"])
            except (ValueError, TypeError) as exc:
                log_suppressed(logger, "Could not parse og:video:duration", exc, level="debug")
        # Try <meta name="duration">
        meta_dur = soup.find("meta", attrs={"name": "duration"}, content=True)
        if meta_dur:
            try:
                duration = float(meta_dur["content"])
            except (ValueError, TypeError) as exc:
                log_suppressed(logger, "Could not parse meta[name=duration]", exc, level="debug")
        return title, duration
    except Exception as exc:
        log_suppressed(logger, f"Could not fetch metadata for {url}", exc, level="warning")
        return url, None

@router.post("/videos", response_model=VideoOut)
def add_video(video: VideoCreate, db: Session = Depends(get_db), token: str = Depends(verify_token)):
    if not is_safe_url(video.url):
        raise HTTPException(status_code=400, detail=FORBIDDEN_URL_MSG)
        
    # Prevent duplicate videos by URL (normalize URL)
    norm_url = video.url.strip().lower()
    existing = db.query(Video).filter(Video.url == norm_url).first()
    
    # Also actively deduplicate by exact title (highly useful for temp Blob streams)
    if not existing and video.title and video.title.strip() not in ["", "Untitled Video", "Video"]:
        existing = db.query(Video).filter(Video.title == video.title.strip()).first()
        
    if existing:
        raise HTTPException(status_code=409, detail="Video already exists")
        
    # Fetch title and duration if not provided
    title = video.title
    duration = video.duration
    if not title or duration is None:
        scraped_title, scraped_duration = extract_title_and_duration(video.url)
        if not title:
            title = scraped_title
        if duration is None:
            duration = scraped_duration
    return create_video_record(
        db,
        norm_url,
        category=video.category or DEFAULT_CATEGORY,
        title=title,
        duration=duration,
        source="url",
    )

@router.get("/videos", response_model=List[VideoOut])
def list_videos(category: Optional[str] = None, skip: int = 0, limit: int = 20, db: Session = Depends(get_db), token: str = Depends(verify_token)):
    query = db.query(Video).filter(Video.source == "url")
    if category:
        query = query.filter(Video.category == category)
    return query.order_by(Video.created_at.desc()).offset(skip).limit(limit).all()

@router.get("/videos/categories", response_model=List[str])
def list_categories(db: Session = Depends(get_db), token: str = Depends(verify_token)):
    categories = db.query(Video.category).filter(Video.source == "url").distinct().all()
    return [c[0] for c in categories]

@router.delete("/videos/{video_id}", status_code=204)
def delete_video(video_id: int, db: Session = Depends(get_db), token: str = Depends(verify_token)):
    video = db.query(Video).filter(Video.id == video_id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    if video.source == "upload":
        settings = get_settings()
        filename = filename_from_url(video.url)
        filepath = os.path.join(settings.temp_storage_dir, filename)
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except Exception:
                logger.warning(f"Could not delete upload file: {filepath}")

    db.delete(video)
    db.commit()
    return None


def _safe_title(title: str, video_id: int) -> str:
    return ''.join(
        c if (c.isalnum() or c in ' _-.') else '_'
        for c in (title or f"video-{video_id}")
    )[:80].strip().replace(' ', '_')


@router.get("/videos/{video_id}/download")
def download_video(video_id: int, db: Session = Depends(get_db), token: str = Depends(verify_token)):
    """Download a video — serves local files directly, proxies external URLs."""
    video = db.query(Video).filter(Video.id == video_id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")

    video_url = video.url
    settings = get_settings()
    title = _safe_title(video.title or "", video_id)

    # Local uploaded file — use URL parsing instead of substring matching
    _parsed = urlparse(video_url)
    if _parsed.path.startswith("/temp_storage/") and _parsed.hostname in ("localhost", "127.0.0.1", "0.0.0.0"):
        filename = filename_from_url(video_url)
        filepath = os.path.join(settings.temp_storage_dir, filename)
        if os.path.exists(filepath):
            scan = scan_file_for_threats(filepath, expected_kind="media")
            if not scan.safe:
                raise HTTPException(status_code=403, detail=f"Blocked unsafe file: {scan.reason}")
            ext = filename.rsplit(".", 1)[-1] if "." in filename else "mp4"
            return FileResponse(
                filepath,
                media_type=f"video/{ext}",
                filename=f"{title}.{ext}",
            )

    # External URL: proxy so the browser receives Content-Disposition: attachment
    if is_safe_url(video_url):
        ext_filename = filename_from_url(video_url)
        ext = ext_filename.rsplit(".", 1)[-1] if "." in ext_filename else "mp4"

        try:
            r = requests.get(
                video_url, stream=True, timeout=PROXY_DOWNLOAD_TIMEOUT_SECS,
                headers={"User-Agent": random.choice(USER_AGENTS)},
            )
            r.raise_for_status()
        except Exception as exc:
            logger.error(f"Proxy download error for video {video_id}: {exc}")
            raise HTTPException(status_code=502, detail=f"Failed to fetch upstream video: {exc}")

        try:
            first_bytes, chunk_iter = preflight_requests_media_stream(r, chunk_size=65536)
        except ValueError as sec_err:
            r.close()
            raise HTTPException(status_code=400, detail=f"Blocked unsafe upstream payload: {sec_err}")

        def _stream():
            try:
                if first_bytes:
                    yield first_bytes
                for chunk in chunk_iter:
                    if chunk:
                        yield chunk
            except Exception as exc:
                logger.error(f"Proxy download stream error for video {video_id}: {exc}")
            finally:
                r.close()

        return StreamingResponse(
            _stream(),
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{title}.{ext}"'},
        )

    raise HTTPException(status_code=404, detail="No downloadable source for this video")


@router.delete("/videos", status_code=204)
def delete_all_videos(db: Session = Depends(get_db), token: str = Depends(verify_token)):
    """Delete every URL-sourced video."""
    db.query(Video).filter(Video.source == "url").delete(synchronize_session=False)
    db.commit()
    return None

def _enqueue_link(url: str, category: str, token: str) -> list:
    """
    Enqueue one job for a regular link, or one job per video for an album
    page. Album videos keep the page as Referer, plus a title and poster.
    """
    queue = _get_queue()
    album = fetch_album(url, random.choice(USER_AGENTS))
    items = [item for item in album.items if is_safe_url(item.url)] if album else []
    if album and len(items) < len(album.items):
        logger.warning(f"Skipped {len(album.items) - len(items)} album videos on unsafe hosts: {url}")
    if not items:
        return [queue.enqueue(url=url, category=category, token=token)]

    logger.info(f"Album link expanded into {len(items)} video jobs: {url}")
    return [
        queue.enqueue(
            url=item.url, category=category, token=token, referer=album.page_url,
            title_hint=item.title, thumbnail_hint=item.thumbnail or None,
        )
        for item in items
    ]


def _queued_jobs_payload(jobs: list) -> dict:
    """The first job's fields (for older clients) plus every queued job."""
    queue = _get_queue()
    listed = [
        {
            "job_id": job.job_id,
            "status": job.status,
            "queue_position": queue.position(job.job_id),
            "title": job.title_hint,
            "url": job.url,
        }
        for job in jobs
    ]
    first = listed[0]
    return {
        "job_id": first["job_id"],
        "status": first["status"],
        "queue_position": first["queue_position"],
        "jobs": listed,
    }


@router.post("/extract-video")
def extract_video_llm(data: dict = Body(...), token: str = Depends(verify_token)):
    """
    Enqueue a video extraction/download job and return immediately.
    The frontend polls GET /queue/{job_id} for real-time status (phase, progress %, etc.)
    and the worker adds the video to the DB when done.
    """
    url = data.get("url")
    category = data.get("category", DEFAULT_CATEGORY)
    logger.info(f"Received video extraction request for URL: {url}")
    if not url:
        raise HTTPException(status_code=400, detail="Missing url")
    if not is_safe_url(url):
        raise HTTPException(status_code=400, detail=FORBIDDEN_URL_MSG)

    jobs = _enqueue_link(url, category, token)
    return {"message": "Video queued for processing.", **_queued_jobs_payload(jobs)}


@router.post("/queue", status_code=200)
def enqueue_video(data: dict = Body(...), token: str = Depends(verify_token)):
    """Enqueue a long-running video recording job (up to 2h). Returns immediately."""
    url = data.get("url")
    category = data.get("category", DEFAULT_CATEGORY)
    if not url:
        raise HTTPException(status_code=400, detail="Missing url")
    if not is_safe_url(url):
        raise HTTPException(status_code=400, detail=FORBIDDEN_URL_MSG)

    jobs = _enqueue_link(url, category, token)
    return {
        "message": "Video queued for processing. It will be available once recording is complete.",
        **_queued_jobs_payload(jobs),
    }


def _recording_job_payload(job, queue) -> dict:
    """Format a RecordingJob cleanly for queue list, status, and resume responses."""
    response = {
        "job_id": job.job_id,
        "url": job.url,
        "title": job.title_hint,
        "status": job.status.value if hasattr(job.status, "value") else job.status,
        "resumable": bool(job.resumable),
        "recorded_seconds": round(float(job.recorded_seconds or 0.0), 1),
        "last_media_time_s": round(float(job.last_media_time_s or 0.0), 1),
        "checkpoint_segments": int(job.checkpoint_segments or 0),
    }
    if job.expires_at is not None:
        response["expires_at"] = job.expires_at
    status_val = response["status"]
    if status_val == "queued":
        response["queue_position"] = queue.position(job.job_id)
    elif status_val in ("processing", "interrupted"):
        response["phase"] = job.phase
        response["recording_started_at"] = job.recording_started_at
        response["download_progress"] = job.download_progress
        response["recording_duration"] = job.recording_duration
        if job.error:
            response["error"] = job.error
    elif status_val == "done":
        response["result"] = job.result
    elif status_val == "failed":
        response["error"] = job.error
    return response


@router.get("/queue")
def list_queue_jobs(token: str = Depends(verify_token)):
    """List active and resumable video recording jobs."""
    queue = _get_queue()
    return [
        _recording_job_payload(job, queue)
        for job in queue.list_jobs()
        if (job.status.value if hasattr(job.status, "value") else job.status) != "cancelled"
    ]


@router.get("/queue/{job_id}")
def get_queue_status(job_id: str, token: str = Depends(verify_token)):
    """Poll job status. Returns status, and result/error/checkpoint state."""
    queue = _get_queue()
    job = queue.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _recording_job_payload(job, queue)


@router.post("/queue/{job_id}/resume", status_code=200)
def resume_queue_job(job_id: str, token: str = Depends(verify_token)):
    """Resume an interrupted or failed recording job from its saved checkpoint."""
    queue = _get_queue()
    try:
        job = queue.resume(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Job not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return _recording_job_payload(job, queue)


@router.delete("/queue/{job_id}", status_code=200)
def cancel_queue_job(job_id: str, token: str = Depends(verify_token)):
    """Cancel a queued, interrupted, or processing job."""
    queue = _get_queue()
    job = queue.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    cancelled = queue.cancel(job_id)
    if not cancelled:
        raise HTTPException(status_code=409, detail=f"Job cannot be cancelled (status: {job.status})")
    return {"job_id": job_id, "status": "cancelled"}
