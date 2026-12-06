"""Unit and API tests for unbounded recording caps and resumable recording checkpoints."""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import imageio_ffmpeg

from app.services.checkpoint_store import (
    cleanup_stale_storage,
    read_manifest,
    update_checkpoint_manifest,
)
from app.services.scraper.recording_checkpoint import (
    DEFAULT_RECORD_SEGMENT_SECONDS,
    append_recording_segment,
    compute_recording_checkpoint_key,
    compute_recording_progress,
    finalize_recording_segments,
    prepare_recording_checkpoint,
    resolve_recording_cap,
    should_enable_recording_checkpoint,
)

AUTH = {"Authorization": "Bearer test-token"}


def _make_sample_mp4(dest: Path, duration_s: float = 2.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe, "-y",
        "-f", "lavfi", "-i", f"testsrc2=s=640x360:d={duration_s}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(dest),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return dest


def test_thirty_minute_checkpoint_increment_and_threshold():
    assert DEFAULT_RECORD_SEGMENT_SECONDS == 1800
    assert should_enable_recording_checkpoint(1800.0) is False
    assert should_enable_recording_checkpoint(600.0) is False
    assert should_enable_recording_checkpoint(1801.0) is True
    assert should_enable_recording_checkpoint(14400.0) is True
    assert should_enable_recording_checkpoint(None) is True


def test_resolve_recording_cap_unbounded_for_four_hour_video():
    assert resolve_recording_cap(14459.2, None) == 14462
    assert resolve_recording_cap(None, None) is None
    assert resolve_recording_cap(14459.2, 22) == 22
    assert resolve_recording_cap(None, 30) == 30


def test_compute_recording_progress_combines_prior_checkpoint_duration():
    assert compute_recording_progress(3600.0, 3600.0, 14400.0, None) == 50
    assert compute_recording_progress(0.0, 22.0, 22.0, 22) == 99
    assert compute_recording_progress(7200.0, 7200.0, None, None) == 95


def test_recording_checkpoint_persists_across_cleanup_and_concatenates(tmp_path):
    storage = tmp_path / "temp_storage"
    storage.mkdir()
    now = time.time()
    url = "https://stream.example/watch/feature-4h"

    ckpt_dir, manifest, resumed = prepare_recording_checkpoint(
        temp_storage_dir=str(storage),
        url=url,
        job_id="rec-job-1",
        ttl_seconds=3600,
        category="archive",
        now=now - 120,
    )
    assert resumed is False
    assert manifest["kind"] == "recording"

    seg0 = _make_sample_mp4(ckpt_dir / "segments" / "seg_0000.mp4", duration_s=2.0)
    seg1 = _make_sample_mp4(ckpt_dir / "segments" / "seg_0001.mp4", duration_s=2.0)
    append_recording_segment(
        ckpt_dir, manifest, segment_path=seg0, start_s=0.0, end_s=2.0, duration_s=2.0, ttl_seconds=3600, duration_hint_s=14400.0, now=now - 60
    )
    append_recording_segment(
        ckpt_dir, manifest, segment_path=seg1, start_s=2.0, end_s=4.0, duration_s=2.0, ttl_seconds=3600, duration_hint_s=14400.0, now=now - 30
    )

    report = cleanup_stale_storage(
        str(storage),
        checkpoint_ttl_seconds=3600,
        temp_storage_ttl_seconds=3600,
        now=now,
    )
    assert len(report.resumable_manifests) == 1
    assert report.resumable_manifests[0]["kind"] == "recording"
    assert report.resumable_manifests[0]["status"] == "interrupted"
    assert report.resumable_manifests[0]["last_media_time_s"] == 4.0

    ckpt_dir2, manifest2, resumed2 = prepare_recording_checkpoint(
        temp_storage_dir=str(storage),
        url=url + "#frag",
        job_id="rec-job-2",
        ttl_seconds=3600,
        now=now + 10,
    )
    assert resumed2 is True
    assert ckpt_dir2 == ckpt_dir
    assert len(manifest2["segments"]) == 2

    out_url = finalize_recording_segments(ckpt_dir2, manifest2, str(storage))
    assert out_url and out_url.endswith(".mp4")
    out_file = storage / out_url.rsplit("/", 1)[-1]
    assert out_file.is_file() and out_file.stat().st_size > 10_000


def test_queue_reconcile_and_resume_endpoint(client, tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import queue as queue_module

    settings = get_settings()
    orig_temp = settings.temp_storage_dir
    settings.temp_storage_dir = str(tmp_path)
    try:
        url = "https://media.example/video/long-feature"
        ckpt_dir, manifest, _ = prepare_recording_checkpoint(
            temp_storage_dir=str(tmp_path),
            url=url,
            job_id="job-resume-1",
            ttl_seconds=3600,
            category="test",
            title_hint="Long Feature",
        )
        seg0 = _make_sample_mp4(ckpt_dir / "segments" / "seg_0000.mp4", duration_s=2.0)
        append_recording_segment(
            ckpt_dir, manifest, segment_path=seg0, start_s=0.0, end_s=2.0, duration_s=2.0, ttl_seconds=3600, duration_hint_s=14400.0
        )
        update_checkpoint_manifest(ckpt_dir, manifest, ttl_seconds=3600, status="failed", error="Network drop")

        q = queue_module.VideoQueue(max_workers=1)
        monkeypatch.setattr("app.routers.video._get_queue", lambda: q)
        started = []
        monkeypatch.setattr(q, "_process", lambda job, thread_index=0: started.append(job.job_id))

        restored = q.reconcile_checkpoints_on_startup()
        assert restored == 1
        job = q.get("job-resume-1")
        assert job is not None
        assert job.status == queue_module.JobStatus.INTERRUPTED
        assert job.resumable is True
        assert job.last_media_time_s == 2.0

        list_resp = client.get("/queue", headers=AUTH)
        assert list_resp.status_code == 200
        assert any(j["job_id"] == "job-resume-1" and j["resumable"] is True for j in list_resp.json())

        resume_resp = client.post("/queue/job-resume-1/resume", headers=AUTH)
        assert resume_resp.status_code == 200
        assert resume_resp.json()["last_media_time_s"] == 2.0
        deadline = time.time() + 2
        while time.time() < deadline and "job-resume-1" not in started:
            time.sleep(0.01)
        assert "job-resume-1" in started

        updated_manifest = read_manifest(ckpt_dir)
        assert updated_manifest is not None
        assert updated_manifest["checkpoint_key"] == compute_recording_checkpoint_key(url)
    finally:
        settings.temp_storage_dir = orig_temp


def test_deferred_checkpoint_writes_nothing_until_segment_saved(tmp_path):
    storage = tmp_path / "temp_storage"
    storage.mkdir()
    url = "https://stream.example/watch/long-deferred"
    ckpt_dir, manifest, resumed = prepare_recording_checkpoint(
        temp_storage_dir=str(storage),
        url=url,
        job_id="job-defer-1",
        ttl_seconds=3600,
        create_if_missing=False,
    )
    assert resumed is False
    assert not ckpt_dir.exists()

    seg0 = _make_sample_mp4(ckpt_dir / "segments" / "seg_0000.mp4", duration_s=2.0)
    append_recording_segment(
        ckpt_dir, manifest, segment_path=seg0, start_s=0.0, end_s=1800.0, duration_s=1800.0, ttl_seconds=3600
    )
    assert (ckpt_dir / "manifest.json").is_file()
