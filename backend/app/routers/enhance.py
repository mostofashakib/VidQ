import logging
from typing import Literal, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import Video, get_db
from app.routers.auth import verify_token
from app.routers.upload_utils import resolve_video_file_path, save_upload_file
from app.services.enhance_worker import (
    EnhanceJob,
    cancel_job,
    get_job,
    list_jobs,
    normalize_strategy,
    resume_enhance_job,
    start_enhance_job,
)

logger = logging.getLogger("EnhanceRouter")

router = APIRouter()


class EnhanceVideoRequest(BaseModel):
    strategy: Optional[Literal["flashvsr", "seedvr2", "realesrgan"]] = None


class EnhanceJobOut(BaseModel):
    job_id: str
    status: str
    phase: str = "queued"
    progress: int = 0
    strategy: str = "flashvsr"
    resumed_chunks: int = 0
    completed_chunks: int = 0
    total_chunks: int = 0
    resumable: bool = False
    expires_at: Optional[float] = None
    filename: Optional[str] = None
    result_url: Optional[str] = None
    error: Optional[str] = None


def _job_to_out(job: EnhanceJob) -> EnhanceJobOut:
    return EnhanceJobOut(
        job_id=job.job_id,
        status=job.status,
        phase=job.phase,
        progress=job.progress,
        strategy=job.strategy,
        resumed_chunks=job.resumed_chunks,
        completed_chunks=job.completed_chunks,
        total_chunks=job.total_chunks,
        resumable=job.resumable,
        expires_at=job.expires_at,
        filename=job.title or None,
        result_url=job.result_url,
        error=job.error,
    )


@router.post("/enhance-video", response_model=EnhanceJobOut)
async def start_enhance(
    file: UploadFile = File(...),
    strategy: Optional[str] = Form(default=None),
    token: str = Depends(verify_token),
):
    try:
        normalized_strategy = normalize_strategy(strategy)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    file_path, _ = save_upload_file(file, prefix="enhance_in_")
    job_id = start_enhance_job(file_path, strategy=normalized_strategy)
    logger.info(f"Enhance queued: job_id={job_id} strategy={normalized_strategy}")
    return EnhanceJobOut(job_id=job_id, status="queued", strategy=normalized_strategy)


@router.post("/videos/{video_id}/enhance", response_model=EnhanceJobOut)
def enhance_video_by_id(
    video_id: int,
    payload: Optional[EnhanceVideoRequest] = Body(default=None),
    db: Session = Depends(get_db),
    token: str = Depends(verify_token),
):
    video = db.query(Video).filter(Video.id == video_id).first()
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    normalized_strategy = normalize_strategy(payload.strategy if payload else None)
    file_path, _ = resolve_video_file_path(video)
    if payload is None or payload.strategy is None:
        job_id = start_enhance_job(file_path, title=video.title, cleanup_input=False)
    else:
        job_id = start_enhance_job(
            file_path,
            title=video.title,
            cleanup_input=False,
            strategy=normalized_strategy,
        )
    logger.info(
        f"Enhance pipeline queued for video {video_id}: job_id={job_id} strategy={normalized_strategy}"
    )
    return EnhanceJobOut(job_id=job_id, status="queued", strategy=normalized_strategy)


@router.get("/enhance-jobs", response_model=list[EnhanceJobOut])
def list_enhance_jobs(token: str = Depends(verify_token)):
    return [_job_to_out(job) for job in list_jobs()]


@router.get("/enhance-jobs/{job_id}", response_model=EnhanceJobOut)
def get_enhance_status(job_id: str, token: str = Depends(verify_token)):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_to_out(job)


@router.post("/enhance-jobs/{job_id}/resume", response_model=EnhanceJobOut)
def resume_enhance_endpoint(job_id: str, token: str = Depends(verify_token)):
    try:
        job = resume_enhance_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _job_to_out(job)


@router.delete("/enhance-jobs/{job_id}", status_code=204)
def cancel_enhance_job(job_id: str, token: str = Depends(verify_token)):
    ok = cancel_job(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Job not found or not cancellable")
    return None
