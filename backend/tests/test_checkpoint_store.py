"""Tests for TTL-bounded checkpoint storage and startup stale cleanup."""
from __future__ import annotations

import os
import time
from pathlib import Path

from app.services.checkpoint_store import (
    checkpoints_root,
    cleanup_stale_storage,
    compute_checkpoint_key,
    is_manifest_stale,
    prepare_checkpoint,
    read_manifest,
    update_checkpoint_manifest,
    valid_completed_chunks,
    write_manifest_atomic,
)


def _touch_file(path: Path, content: bytes, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_checkpoint_key_distinguishes_strategy_and_content(tmp_path):
    f1 = _touch_file(tmp_path / "a.mp4", b"video-bytes-1" * 100)
    f2 = _touch_file(tmp_path / "b.mp4", b"video-bytes-2" * 100)

    k1_fast = compute_checkpoint_key(str(f1), strategy="realesrgan", target_height=1080, restore_audio=True, chunk_duration=60)
    k1_fast_again = compute_checkpoint_key(str(f1), strategy="realesrgan", target_height=1080, restore_audio=True, chunk_duration=60)
    k1_seed = compute_checkpoint_key(str(f1), strategy="seedvr2", target_height=1080, restore_audio=True, chunk_duration=5)
    k2_fast = compute_checkpoint_key(str(f2), strategy="realesrgan", target_height=1080, restore_audio=True, chunk_duration=60)

    assert k1_fast == k1_fast_again
    assert k1_fast != k1_seed
    assert k1_fast != k2_fast


def test_is_manifest_stale_rules():
    now = 1_000_000.0
    ttl = 3600
    assert is_manifest_stale(None, now=now, ttl_seconds=ttl) is True
    assert is_manifest_stale({"status": "done", "updated_at": now, "expires_at": now + ttl}, now=now, ttl_seconds=ttl) is True
    assert is_manifest_stale({"status": "cancelled", "updated_at": now, "expires_at": now + ttl}, now=now, ttl_seconds=ttl) is True
    assert is_manifest_stale({"status": "in_progress", "updated_at": now - 10, "expires_at": now - 1}, now=now, ttl_seconds=ttl) is True
    assert is_manifest_stale({"status": "in_progress", "updated_at": now - 4000, "expires_at": now + 100}, now=now, ttl_seconds=ttl) is True
    assert is_manifest_stale({"status": "in_progress", "updated_at": now - 100, "expires_at": now + 3500}, now=now, ttl_seconds=ttl) is False


def test_cleanup_stale_storage_on_startup(tmp_path):
    storage = tmp_path / "temp_storage"
    storage.mkdir()
    now = time.time()
    ttl = 3600

    # 1. Protected DB library video (even if old, must stay!)
    lib_video = _touch_file(storage / "library_keep.mp4", b"library-video", mtime=now - 10 * ttl)

    # 2. Stale unreferenced temp video & fresh unreferenced temp video
    stale_temp = _touch_file(storage / "stale_orphan.mp4", b"stale-temp", mtime=now - ttl - 10)
    fresh_temp = _touch_file(storage / "fresh_upload.mp4", b"fresh-temp", mtime=now - 60)

    # 3. Orphaned *_work directory on startup -> always cleaned when remove_orphan_work_dirs=True
    orphan_work = storage / "deadjob_work"
    _touch_file(orphan_work / "partial.mp4", b"orphan-work", mtime=now - 10)

    # 4. Valid fresh resumable checkpoint (was in_progress -> becomes interrupted, keeps valid chunks only)
    src_valid = _touch_file(storage / "resumable_src.mp4", b"source-data" * 50, mtime=now - 30)
    ckpt_dir, manifest, resumed = prepare_checkpoint(
        temp_storage_dir=str(storage),
        checkpoint_key="aaaa1111bbbb2222",
        job_id="job-valid",
        input_path=str(src_valid),
        strategy="seedvr2",
        title="Old Home Movie",
        cleanup_input=False,
        fps=24.0,
        duration=10.0,
        width=640,
        height=480,
        target_height=960,
        chunk_duration=5,
        ttl_seconds=ttl,
        now=now - 100,
    )
    assert resumed is False
    _touch_file(ckpt_dir / "enhanced" / "enhanced_chunk_0000.mp4", b"good-chunk-0")
    _touch_file(ckpt_dir / "enhanced" / "enhanced_chunk_0001.mp4", b"")  # 0-byte crashed chunk -> ignored
    update_checkpoint_manifest(
        ckpt_dir,
        manifest,
        ttl_seconds=ttl,
        now=now - 50,
        split_done=True,
        total_chunks=2,
        completed_chunks=[0, 1],
    )

    # 5. Expired checkpoint -> must be removed on startup
    expired_dir = checkpoints_root(str(storage)) / "cccc3333dddd4444"
    _touch_file(expired_dir / "dummy.mp4", b"old")
    write_manifest_atomic(
        expired_dir,
        {
            "job_id": "job-expired",
            "checkpoint_key": "cccc3333dddd4444",
            "source_path": str(src_valid),
            "status": "in_progress",
            "updated_at": now - ttl - 100,
            "expires_at": now - 10,
        },
    )

    # 6. Corrupt checkpoint (no valid manifest.json) -> must be removed on startup
    corrupt_dir = checkpoints_root(str(storage)) / "eeee5555ffff6666"
    _touch_file(corrupt_dir / "manifest.json", b"{not-json")

    report = cleanup_stale_storage(
        str(storage),
        checkpoint_ttl_seconds=ttl,
        temp_storage_ttl_seconds=ttl,
        now=now,
        protected_filenames={lib_video.name},
        remove_orphan_work_dirs=True,
    )

    # Assertions
    assert lib_video.exists()
    assert fresh_temp.exists()
    assert not stale_temp.exists()
    assert not orphan_work.exists()
    assert not expired_dir.exists()
    assert not corrupt_dir.exists()
    assert set(report.removed_checkpoints) == {"cccc3333dddd4444", "eeee5555ffff6666"}
    assert set(report.removed_temp_entries) == {"stale_orphan.mp4", "deadjob_work"}

    assert len(report.resumable_manifests) == 1
    kept = report.resumable_manifests[0]
    assert kept["job_id"] == "job-valid"
    assert kept["status"] == "interrupted"
    assert kept["completed_chunks"] == [0]
    assert valid_completed_chunks(ckpt_dir, 2, [0, 1]) == [0]
    reloaded = read_manifest(ckpt_dir)
    assert reloaded is not None and reloaded["status"] == "interrupted"
