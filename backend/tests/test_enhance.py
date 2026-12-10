# backend/tests/test_enhance.py
"""Tests for enhance video endpoints and worker."""
import io
import os
import shutil
import subprocess
import threading
import time
import pytest
from unittest.mock import patch

import imageio_ffmpeg

from app.config import get_settings
from app.services.global_semaphore import global_job_semaphore

AUTH = {"Authorization": "Bearer test-token"}


def _fake_mp4() -> bytes:
    return b"\x00\x00\x00\x14ftypisom\x00\x00\x02\x00isom\x00\x00\x00\x10moov\x00\x00\x00\x08mvhd\x00\x00\x07\xdcmdat" + b"\x00" * 2004


def _make_smart_popen():
    """FakePopen that creates expected output files based on command content."""

    def fake_popen_fn(cmd, stdout=None, stderr=None, **kwargs):
        cmd_list = list(cmd)

        class FP:
            def __init__(self):
                self.stdout = iter([])
                self.stderr = iter([])
                self.returncode = 0

            def wait(self):
                return 0

            def kill(self):
                pass

        # realesrgan: copy frames from -i dir to -o dir
        if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
            i_idx = cmd_list.index("-i")
            o_idx = cmd_list.index("-o")
            in_dir = cmd_list[i_idx + 1]
            out_dir = cmd_list[o_idx + 1]
            os.makedirs(out_dir, exist_ok=True)
            if os.path.isdir(in_dir):
                for fn in os.listdir(in_dir):
                    shutil.copy(os.path.join(in_dir, fn), os.path.join(out_dir, fn))

        # segment split: create one chunk file
        elif "-segment_time" in cmd_list:
            pat = cmd_list[-1]  # e.g. /path/chunks/chunk_%04d.mp4
            chunk_dir = os.path.dirname(pat)
            os.makedirs(chunk_dir, exist_ok=True)
            with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                f.write(b"fake-chunk" * 200)

        # frame extraction: write one PNG into frames dir
        elif str(cmd_list[-1]).endswith("%08d.png"):
            pat = cmd_list[-1]  # e.g. /path/frames_0000/%08d.png
            frames_dir = os.path.dirname(pat)
            os.makedirs(frames_dir, exist_ok=True)
            with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                f.write(b"fake-png" * 200)

        else:
            # Generic ffmpeg: write fake data to last arg if it looks like a file
            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        return FP()

    return fake_popen_fn


def _wait_for_enhance_job(client, job_id: str, timeout: int = 15) -> dict:
    deadline = time.time() + timeout
    result = {}
    while time.time() < deadline:
        response = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
        result = response.json()
        if result["status"] in ("done", "failed"):
            break
        time.sleep(0.1)
    return result


def _make_dummy_video_bytes(tmp_path) -> bytes:
    video_path = tmp_path / "dummy.mp4"
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run(
        [
            ffmpeg_exe, "-y",
            "-f", "lavfi",
            "-i", "testsrc=size=64x64:rate=2",
            "-t", "1",
            "-pix_fmt", "yuv420p",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return video_path.read_bytes()


def _write_fake_realesrgan(tmp_path) -> str:
    binary_path = tmp_path / "realesrgan-ncnn-vulkan"
    binary_path.write_text(
        """#!/usr/bin/env python3
import os
import shutil
import sys

args = sys.argv[1:]
input_dir = args[args.index("-i") + 1]
output_dir = args[args.index("-o") + 1]
os.makedirs(output_dir, exist_ok=True)
for name in sorted(os.listdir(input_dir)):
    source = os.path.join(input_dir, name)
    if os.path.isfile(source):
        shutil.copy2(source, os.path.join(output_dir, name))
""",
        encoding="utf-8",
    )
    binary_path.chmod(0o755)
    return str(binary_path)


# ── Route-level tests ──────────────────────────────────────────────────────

def test_enhance_creates_job(client):
    r = client.post(
        "/enhance-video",
        files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
        headers=AUTH,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "queued"
    assert "job_id" in data
    assert data["phase"] == "queued"
    assert data["progress"] == 0


def test_enhance_job_not_found(client):
    r = client.get("/enhance-jobs/nonexistent-id", headers=AUTH)
    assert r.status_code == 404


def test_enhance_video_by_id_not_found(client):
    r = client.post("/videos/99999/enhance", headers=AUTH)
    assert r.status_code == 404


def test_enhance_video_by_id_success(client, db_session):
    from unittest.mock import patch
    from app.config import get_settings
    from app.db import Video
    settings = get_settings()
    test_file = os.path.join(settings.temp_storage_dir, "test_enhance_video.mp4")
    with open(test_file, "wb") as f:
        f.write(_fake_mp4())

    v = Video(
        url=f"{settings.base_url}/temp_storage/test_enhance_video.mp4",
        title="Sample Video",
        category="download",
    )
    db_session.add(v)
    db_session.commit()
    db_session.refresh(v)

    with patch("app.routers.enhance.start_enhance_job", return_value="mock-job-id") as mock_start:
        r = client.post(f"/videos/{v.id}/enhance", headers=AUTH)
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "queued"
        assert data["job_id"] == "mock-job-id"
        mock_start.assert_called_once_with(test_file, title="Sample Video", cleanup_input=False)



def test_cancel_enhance_job_not_found(client):
    r = client.delete("/enhance-jobs/nonexistent-id", headers=AUTH)
    assert r.status_code == 404


def test_enhance_status_returns_phase(client):
    r = client.post(
        "/enhance-video",
        files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
        headers=AUTH,
    )
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    r2 = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
    assert r2.status_code == 200
    assert "phase" in r2.json()


def test_enhance_route_processes_dummy_video_end_to_end(client, tmp_path):
    """Route saves a real video, runs ffmpeg, calls Real-ESRGAN, and returns output."""
    dummy_video = _make_dummy_video_bytes(tmp_path)
    fake_realesrgan = _write_fake_realesrgan(tmp_path)

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value=fake_realesrgan):
        response = client.post(
            "/enhance-video",
            files=[("file", ("dummy.mp4", io.BytesIO(dummy_video), "video/mp4"))],
            headers=AUTH,
        )
        assert response.status_code == 200
        job_id = response.json()["job_id"]
        result = _wait_for_enhance_job(client, job_id, timeout=30)

    assert result["status"] == "done", result
    assert result["progress"] == 100
    output_name = result["result_url"].rsplit("/", 1)[-1]
    output_path = os.path.join(get_settings().temp_storage_dir, output_name)
    assert os.path.exists(output_path)
    assert os.path.getsize(output_path) > 1000


# ── Worker tests ───────────────────────────────────────────────────────────

def test_enhance_missing_backend_marks_failed(client):
    """If no Real-ESRGAN backend is ready, job fails with a clear error."""
    with patch("app.services.enhance_worker._resolve_real_esrgan_bin", return_value=None):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value=None):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path", return_value=None):
                r = client.post(
                    "/enhance-video",
                    files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                    headers=AUTH,
                )
                assert r.status_code == 200
                job_id = r.json()["job_id"]

                result = _wait_for_enhance_job(client, job_id, timeout=10)

    assert result["status"] == "failed"
    assert "Real-ESRGAN" in (result.get("error") or "")
    assert "brew install" not in (result.get("error") or "")


def test_enhance_prefers_piped_spandrel_and_lavasr_in_auto_mode(client):
    """Auto mode should prefer piped Spandrel video + LavaSR audio restoration without PNG extraction."""
    video_invocations: list[dict] = []
    audio_invocations: list[dict] = []
    ncnn_invocations: list[list[str]] = []

    class PipedSpandrelAndLavaPopen:
        def __init__(self, cmd, stdout=None, stderr=None, cwd=None, env=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
                ncnn_invocations.append(cmd_list)
                self.returncode = -11
                return

            if str(cmd_list[0]) == "/tmp/realesrgan-python":
                script = str(cmd_list[1])
                in_path = cmd_list[cmd_list.index("--input") + 1]
                out_path = cmd_list[cmd_list.index("--output") + 1]
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"fake-restored" * 200)
                if script.endswith("lavasr_audio_runner.py"):
                    audio_invocations.append({"cmd": cmd_list, "cwd": cwd, "env": env, "in": in_path})
                else:
                    video_invocations.append({"cmd": cmd_list, "cwd": cwd, "env": env, "in": in_path})
                return

            if "-segment_time" in cmd_list:
                pat = cmd_list[-1]
                chunk_dir = os.path.dirname(pat)
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python",
                   return_value="/tmp/realesrgan-python"):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path",
                       return_value="/tmp/2xNomosUni_compact_multijpg_ldl.safetensors"):
                with patch("app.services.enhance_worker._probe_video",
                           return_value=(30.0, 5.0, 640, 360)):
                    with patch("app.services.enhance_worker.subprocess.Popen",
                               PipedSpandrelAndLavaPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"Expected piped Spandrel completion, got: {result}"
    assert result["result_url"] is not None
    assert not ncnn_invocations
    assert video_invocations and "--pipe" in video_invocations[0]["cmd"]
    assert video_invocations[0]["cwd"].endswith("/backend")
    assert "PYTHONPATH" not in video_invocations[0]["env"]
    assert "backend/app/services" not in video_invocations[0]["cmd"][1]
    assert audio_invocations
    assert audio_invocations[0]["cmd"][1].endswith("lavasr_audio_runner.py")


def test_enhance_fails_when_ncnn_crashes_and_python_backend_missing(client):
    """If ncnn crashes and Python fallback is missing, job explains how to fix setup."""

    class CrashingNcnnPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
                self.returncode = -11
                return

            if str(cmd_list[0]) == "/tmp/realesrgan-python":
                self.returncode = -11
                return

            if "-segment_time" in cmd_list:
                pat = cmd_list[-1]
                chunk_dir = os.path.dirname(pat)
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            if str(cmd_list[-1]).endswith("%08d.png"):
                pat = cmd_list[-1]
                frames_dir = os.path.dirname(pat)
                os.makedirs(frames_dir, exist_ok=True)
                with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                    f.write(b"fake-png" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value=None):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path", return_value=None):
                with patch("app.services.enhance_worker._probe_video",
                           return_value=(30.0, 5.0, 640, 480)):
                    with patch("app.services.enhance_worker.subprocess.Popen", CrashingNcnnPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "failed"
    assert "Python backend is not ready" in (result.get("error") or "")
    assert "setup.sh" in (result.get("error") or "")


def test_enhance_job_completes(client):
    """Full pipeline with mocked subprocess produces done status and result_url."""
    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._probe_video",
                   return_value=(30.0, 5.0, 640, 480)):
            with patch("app.services.enhance_worker.subprocess.Popen",
                       side_effect=_make_smart_popen()):
                r = client.post(
                    "/enhance-video",
                    files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                    headers=AUTH,
                )
                assert r.status_code == 200
                job_id = r.json()["job_id"]

                deadline = time.time() + 15
                result = {}
                while time.time() < deadline:
                    r2 = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
                    result = r2.json()
                    if result["status"] in ("done", "failed"):
                        break
                    time.sleep(0.1)

    assert result["status"] == "done", f"Expected done, got: {result}"
    assert result["result_url"] is not None
    assert result["progress"] == 100


def test_enhance_processes_chunks_in_parallel(client):
    """Chunk workers should draw from the shared global semaphore capacity."""
    active_count = 0
    max_active_count = 0
    active_lock = threading.Lock()

    def fake_popen(cmd, stdout=None, stderr=None, **kwargs):
        cmd_list = list(cmd)

        class FP:
            def __init__(self):
                self.stdout = iter([])
                self.stderr = iter([])
                self.returncode = 0

            def wait(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        if "-segment_time" in cmd_list:
            pattern = cmd_list[-1]
            chunk_dir = os.path.dirname(pattern)
            os.makedirs(chunk_dir, exist_ok=True)
            for chunk_index in range(5):
                with open(os.path.join(chunk_dir, f"chunk_{chunk_index:04d}.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
        elif str(cmd_list[-1]).endswith("%08d.png"):
            frames_dir = os.path.dirname(cmd_list[-1])
            os.makedirs(frames_dir, exist_ok=True)
            with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                f.write(b"fake-png" * 200)
        else:
            output_path = cmd_list[-1]
            if not output_path.startswith("-") and "%" not in output_path and not output_path.endswith(".txt"):
                parent = os.path.dirname(output_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(output_path, "wb") as f:
                    f.write(b"fake-data" * 200)

        return FP()

    def fake_real_esrgan(*args, **kwargs):
        nonlocal active_count, max_active_count
        with active_lock:
            active_count += 1
            max_active_count = max(max_active_count, active_count)

        try:
            time.sleep(0.1)
            frames_dir = kwargs["frames_dir"]
            enhanced_dir = kwargs["enhanced_dir"]
            os.makedirs(enhanced_dir, exist_ok=True)
            for frame_name in os.listdir(frames_dir):
                shutil.copy(
                    os.path.join(frames_dir, frame_name),
                    os.path.join(enhanced_dir, frame_name),
                )
        finally:
            with active_lock:
                active_count -= 1

    reserved_slots = 2
    for _ in range(reserved_slots):
        global_job_semaphore.acquire()
    try:
        with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
                   return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
            with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value=None):
                with patch("app.services.enhance_worker._probe_video",
                           return_value=(30.0, 305.0, 640, 480)):
                    with patch("app.services.enhance_worker.subprocess.Popen", fake_popen):
                        with patch("app.services.enhance_worker._run_real_esrgan",
                                   side_effect=fake_real_esrgan):
                            r = client.post(
                                "/enhance-video",
                                files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                                headers=AUTH,
                            )
                            assert r.status_code == 200
                            result = _wait_for_enhance_job(client, r.json()["job_id"])
    finally:
        for _ in range(reserved_slots):
            global_job_semaphore.release()

    assert result["status"] == "done", f"Expected done, got: {result}"
    assert max_active_count > 1
    assert max_active_count <= 3


def test_enhance_retries_frame_by_frame_when_realesrgan_directory_mode_crashes(client):
    """Directory mode can crash on some GPUs; frame mode should still use Real-ESRGAN."""

    class DirectoryCrashPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
                i_idx = cmd_list.index("-i")
                o_idx = cmd_list.index("-o")
                in_path = cmd_list[i_idx + 1]
                out_path = cmd_list[o_idx + 1]

                if os.path.isdir(in_path):
                    self.returncode = -11
                    return

                out_dir = os.path.dirname(out_path)
                os.makedirs(out_dir, exist_ok=True)
                shutil.copy(in_path, out_path)
                return

            if "-segment_time" in cmd_list:
                pat = cmd_list[-1]
                chunk_dir = os.path.dirname(pat)
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            if str(cmd_list[-1]).endswith("%08d.png"):
                pat = cmd_list[-1]
                frames_dir = os.path.dirname(pat)
                os.makedirs(frames_dir, exist_ok=True)
                with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                    f.write(b"fake-png" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value=None):
            with patch("app.services.enhance_worker._probe_video",
                       return_value=(30.0, 5.0, 640, 480)):
                with patch("app.services.enhance_worker.subprocess.Popen", DirectoryCrashPopen):
                    r = client.post(
                        "/enhance-video",
                        files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                        headers=AUTH,
                    )
                    assert r.status_code == 200
                    result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"Expected frame retry completion, got: {result}"
    assert result["result_url"] is not None


def test_enhance_subprocess_failure_marks_failed(client):
    """If any subprocess exits non-zero, job is marked failed."""

    class FailingPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter(["error\n"])
            self.returncode = 1

        def wait(self):
            return 1

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._probe_video",
                   return_value=(30.0, 5.0, 640, 480)):
            with patch("app.services.enhance_worker.subprocess.Popen", FailingPopen):
                r = client.post(
                    "/enhance-video",
                    files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                    headers=AUTH,
                )
                assert r.status_code == 200
                job_id = r.json()["job_id"]

                deadline = time.time() + 10
                result = {}
                while time.time() < deadline:
                    r2 = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
                    result = r2.json()
                    if result["status"] in ("done", "failed"):
                        break
                    time.sleep(0.1)

    assert result["status"] == "failed"


def test_enhance_fails_when_realesrgan_crashes_in_directory_and_frame_modes(client):
    """If Real-ESRGAN cannot run, the job should fail instead of pretending AI worked."""

    class CrashingRealEsrganPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
                self.returncode = -11
                return

            if str(cmd_list[0]) == "/tmp/realesrgan-python":
                self.returncode = -11
                return

            if "-segment_time" in cmd_list:
                pat = cmd_list[-1]
                chunk_dir = os.path.dirname(pat)
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            if str(cmd_list[-1]).endswith("%08d.png"):
                pat = cmd_list[-1]
                frames_dir = os.path.dirname(pat)
                os.makedirs(frames_dir, exist_ok=True)
                with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                    f.write(b"fake-png" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python",
                   return_value="/tmp/realesrgan-python"):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path",
                       return_value="/tmp/RealESRGAN_x4plus.pth"):
                with patch("app.services.enhance_worker._probe_video",
                           return_value=(30.0, 5.0, 640, 480)):
                    with patch("app.services.enhance_worker.subprocess.Popen", CrashingRealEsrganPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        job_id = r.json()["job_id"]

                        deadline = time.time() + 15
                        result = {}
                        while time.time() < deadline:
                            r2 = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
                            result = r2.json()
                            if result["status"] in ("done", "failed"):
                                break
                            time.sleep(0.1)

    assert result["status"] == "failed", f"Expected Real-ESRGAN failure, got: {result}"
    assert "SIGSEGV" in (result.get("error") or "")


def test_enhance_cancel_job(client):
    """Cancelling a job marks it cancelled."""
    r = client.post(
        "/enhance-video",
        files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
        headers=AUTH,
    )
    assert r.status_code == 200
    job_id = r.json()["job_id"]

    r2 = client.delete(f"/enhance-jobs/{job_id}", headers=AUTH)
    # 204 = cancelled; 404 = worker finished before cancel (race)
    assert r2.status_code in (204, 404)

    if r2.status_code == 204:
        r3 = client.get(f"/enhance-jobs/{job_id}", headers=AUTH)
        assert r3.json()["status"] == "cancelled"


def test_enhance_falls_back_to_original_audio_when_lavasr_fails(client):
    """Optional LavaSR audio restoration failure should fall back to original audio without failing the job."""

    class LavaFailPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if str(cmd_list[0]) == "/tmp/realesrgan-python":
                if str(cmd_list[1]).endswith("lavasr_audio_runner.py"):
                    self.returncode = 1
                    self.stderr = iter(["lavasr error\n"])
                    return
                if "--output" in cmd_list:
                    out_path = cmd_list[cmd_list.index("--output") + 1]
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    with open(out_path, "wb") as f:
                        f.write(b"fake-pipe" * 200)
                    return

            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin", return_value=None):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value="/tmp/realesrgan-python"):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path",
                       return_value="/tmp/2xNomosUni_compact_multijpg_ldl.safetensors"):
                with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 2.0, 640, 360)):
                    with patch("app.services.enhance_worker.subprocess.Popen", LavaFailPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"Expected fallback completion, got: {result}"
    assert result["result_url"] is not None


def test_enhance_falls_back_to_ncnn_when_spandrel_pipe_fails(client):
    """If Spandrel piped mode fails in auto mode and ncnn is available, ncnn fallback should run."""
    ncnn_calls: list[list[str]] = []

    class SpandrelFailNcnnSuccessPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if str(cmd_list[0]) == "/tmp/realesrgan-python":
                self.returncode = 1
                return

            if any(str(part).endswith("realesrgan-ncnn-vulkan") for part in cmd_list):
                ncnn_calls.append(cmd_list)
                in_dir = cmd_list[cmd_list.index("-i") + 1]
                out_dir = cmd_list[cmd_list.index("-o") + 1]
                os.makedirs(out_dir, exist_ok=True)
                for fn in os.listdir(in_dir):
                    shutil.copy(os.path.join(in_dir, fn), os.path.join(out_dir, fn))
                return

            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"fake-chunk" * 200)
                return

            if str(cmd_list[-1]).endswith("%08d.png"):
                frames_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(frames_dir, exist_ok=True)
                with open(os.path.join(frames_dir, "00000001.png"), "wb") as f:
                    f.write(b"fake-png" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    with patch("app.services.enhance_worker._resolve_real_esrgan_bin",
               return_value="/usr/local/bin/realesrgan-ncnn-vulkan"):
        with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value="/tmp/realesrgan-python"):
            with patch("app.services.enhance_worker._resolve_real_esrgan_model_path",
                       return_value="/tmp/2xNomosUni_compact_multijpg_ldl.safetensors"):
                with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 2.0, 640, 360)):
                    with patch("app.services.enhance_worker.subprocess.Popen", SpandrelFailNcnnSuccessPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"Expected ncnn fallback completion, got: {result}"
    assert ncnn_calls


def test_enhance_rejects_invalid_strategy(client):
    r = client.post(
        "/enhance-video",
        files=[("file", ("video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
        data={"strategy": "unknown-model"},
        headers=AUTH,
    )
    assert r.status_code == 422


def test_enhance_seedvr2_strategy_runs_cli_and_cleans_checkpoint(client, tmp_path):
    """strategy=seedvr2 invokes SeedVR2 CLI cleanly and clears completed checkpoint artifacts."""
    from app.services.checkpoint_store import checkpoints_root

    seedvr2_calls: list[list[str]] = []
    model_dir = tmp_path / "seedvr2_models"
    model_dir.mkdir()
    cli_path = tmp_path / "inference_cli.py"
    cli_path.write_text("# mock cli\n")

    class SeedVR2Popen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if str(cmd_list[0]) == "/tmp/seedvr2-python":
                seedvr2_calls.append(cmd_list)
                out_path = cmd_list[cmd_list.index("--output") + 1]
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"seedvr2-chunk" * 200)
                return

            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"src-chunk" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    imageio_ffmpeg.get_ffmpeg_exe()
    with patch("app.services.enhance_worker._resolve_seedvr2_python", return_value="/tmp/seedvr2-python"):
        with patch("app.services.enhance_worker._resolve_seedvr2_cli_path", return_value=str(cli_path)):
            with patch("app.services.enhance_worker._resolve_seedvr2_model_dir", return_value=str(model_dir)):
                with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 4.0, 1276, 720)):
                    with patch("app.services.enhance_worker.subprocess.Popen", SeedVR2Popen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("old_cam.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            data={"strategy": "seedvr2"},
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        assert r.json()["strategy"] == "seedvr2"
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"SeedVR2 failed: {result}"
    assert result["strategy"] == "seedvr2"
    assert result["resumable"] is False
    assert len(seedvr2_calls) == 1
    assert "--resolution" in seedvr2_calls[0]
    assert seedvr2_calls[0][seedvr2_calls[0].index("--resolution") + 1] == "720"
    from app.services.enhance_worker import get_job
    finished_job = get_job(r.json()["job_id"])
    assert finished_job is not None and finished_job.checkpoint_dir is not None
    assert not os.path.exists(finished_job.checkpoint_dir)


def test_enhance_checkpoint_saves_progress_and_resumes_remaining_chunks(client, tmp_path):
    """A mid-job failure retains completed chunks and resumes only unfinished chunks."""
    processed_chunks: list[str] = []
    audio_extract_calls: list[list[str]] = []
    should_fail_chunk_1 = {"value": True}

    class PartialFailPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if str(cmd_list[0]) == "/tmp/realesrgan-python" and "--pipe" in cmd_list:
                inp = cmd_list[cmd_list.index("--input") + 1]
                out_path = cmd_list[cmd_list.index("--output") + 1]
                chunk_name = os.path.basename(inp)
                processed_chunks.append(chunk_name)
                if chunk_name == "chunk_0001.mp4" and should_fail_chunk_1["value"]:
                    self.returncode = 1
                    self.stderr = iter(["simulated transient GPU failure\n"])
                    return
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"enhanced-chunk" * 200)
                return

            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                for idx in range(2):
                    with open(os.path.join(chunk_dir, f"chunk_{idx:04d}.mp4"), "wb") as f:
                        f.write(f"src-chunk-{idx}".encode() * 200)
                return

            if "pcm_s16le" in cmd_list or "aac" in cmd_list and "-vn" in cmd_list:
                audio_extract_calls.append(cmd_list)

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    imageio_ffmpeg.get_ffmpeg_exe()
    with patch("app.services.enhance_worker.MAX_CHUNK_WORKERS", 1):
        with patch("app.services.enhance_worker._resolve_real_esrgan_bin", return_value=None):
            with patch("app.services.enhance_worker._resolve_real_esrgan_python", return_value="/tmp/realesrgan-python"):
                with patch("app.services.enhance_worker._resolve_real_esrgan_model_path", return_value="/tmp/RealESRGAN_x2plus.pth"):
                    with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 90.0, 640, 360)):
                        with patch("app.services.enhance_worker.subprocess.Popen", PartialFailPopen):
                            r = client.post(
                                "/enhance-video",
                                files=[("file", ("long_video.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                                headers=AUTH,
                            )
                            assert r.status_code == 200
                            job_id = r.json()["job_id"]
                            first_run = _wait_for_enhance_job(client, job_id)

                            assert first_run["status"] == "failed"
                            assert first_run["resumable"] is True
                            assert first_run["completed_chunks"] == 1
                            assert first_run["total_chunks"] == 2
                            assert processed_chunks == ["chunk_0000.mp4", "chunk_0001.mp4"]

                            listed = client.get("/enhance-jobs", headers=AUTH)
                            assert listed.status_code == 200
                            assert any(j["job_id"] == job_id and j["resumable"] for j in listed.json())

                            # Now allow chunk 1 to succeed and resume
                            should_fail_chunk_1["value"] = False
                            audio_calls_before_resume = len(audio_extract_calls)
                            resumed = client.post(f"/enhance-jobs/{job_id}/resume", headers=AUTH)
                            assert resumed.status_code == 200
                            second_run = _wait_for_enhance_job(client, job_id)

    assert second_run["status"] == "done", f"Resume failed: {second_run}"
    assert second_run["resumed_chunks"] == 1
    # Chunk 0 and audio extraction must NOT be re-run after resume!
    assert processed_chunks == ["chunk_0000.mp4", "chunk_0001.mp4", "chunk_0001.mp4"]
    assert len(audio_extract_calls) == audio_calls_before_resume


def test_enhance_startup_reconciliation_loads_non_stale_and_purges_expired(tmp_path):
    """reconcile_checkpoints_on_startup prunes expired checkpoints and exposes valid ones as interrupted."""
    from app.services.checkpoint_store import prepare_checkpoint, update_checkpoint_manifest
    from app.services.enhance_worker import _jobs, _lock, get_job, reconcile_checkpoints_on_startup

    settings = get_settings()
    storage = settings.temp_storage_dir
    now = time.time()
    ttl = settings.enhance_checkpoint_ttl_seconds

    valid_src = tmp_path / "valid_src.mp4"
    valid_src.write_bytes(b"valid-video" * 100)
    stale_src = tmp_path / "stale_src.mp4"
    stale_src.write_bytes(b"stale-video" * 100)

    ckpt_dir, manifest, _ = prepare_checkpoint(
        temp_storage_dir=storage,
        checkpoint_key="1234567890abcdef",
        job_id="reconciled-valid-job",
        input_path=str(valid_src),
        strategy="seedvr2",
        title="Valid Resume",
        cleanup_input=False,
        fps=24.0,
        duration=10.0,
        width=640,
        height=480,
        target_height=960,
        chunk_duration=5,
        ttl_seconds=ttl,
        now=now - 30,
    )
    (ckpt_dir / "enhanced" / "enhanced_chunk_0000.mp4").write_bytes(b"chunk0")
    update_checkpoint_manifest(
        ckpt_dir,
        manifest,
        ttl_seconds=ttl,
        now=now - 10,
        split_done=True,
        total_chunks=2,
        completed_chunks=[0],
    )

    prepare_checkpoint(
        temp_storage_dir=storage,
        checkpoint_key="fedcba0987654321",
        job_id="reconciled-stale-job",
        input_path=str(stale_src),
        strategy="realesrgan",
        title="Expired Job",
        cleanup_input=False,
        fps=24.0,
        duration=10.0,
        width=640,
        height=480,
        target_height=960,
        chunk_duration=60,
        ttl_seconds=ttl,
        now=now - ttl - 100,
    )

    with _lock:
        _jobs.pop("reconciled-valid-job", None)
        _jobs.pop("reconciled-stale-job", None)

    report = reconcile_checkpoints_on_startup(now=now)
    assert "fedcba0987654321" in report.removed_checkpoints
    assert get_job("reconciled-stale-job") is None
    restored = get_job("reconciled-valid-job")
    assert restored is not None
    assert restored.status == "interrupted"
    assert restored.resumable is True
    assert restored.strategy == "seedvr2"
    assert restored.completed_chunks == 1
    assert restored.total_chunks == 2

    # Clean up test entry cleanly
    with _lock:
        _jobs.pop("reconciled-valid-job", None)
    shutil.rmtree(ckpt_dir, ignore_errors=True)


def test_target_enhance_height_targets_720p_on_sd_videos():
    from app.services.enhance_worker import _flashvsr_target_dimensions, _target_enhance_height

    # SD videos (<720p) target 720p across strategies (avoiding 2.25x 1080p cost)
    assert _target_enhance_height(360, "realesrgan") == 720
    assert _target_enhance_height(480, "realesrgan") == 720
    assert _target_enhance_height(542, "realesrgan") == 720
    assert _target_enhance_height(480, "seedvr2") == 720
    assert _target_enhance_height(542, "seedvr2") == 720
    assert _target_enhance_height(720, "seedvr2") == 720
    assert _target_enhance_height(1080, "seedvr2") == 1080
    assert _target_enhance_height(480, "flashvsr") == 720
    assert _target_enhance_height(1080, "flashvsr") == 1080
    assert _target_enhance_height(720, "realesrgan") == 1440
    assert _flashvsr_target_dimensions(960, 544, 720) == (1408, 768)
    assert _flashvsr_target_dimensions(640, 480, 720) == (1024, 768)


def test_enhance_auto_crops_letterbox_before_seedvr2(client, tmp_path):
    """Detected black letterbox borders are cropped before splitting and SeedVR2 targets 720p."""
    crop_cmds: list[list[str]] = []
    seedvr2_calls: list[list[str]] = []
    model_dir = tmp_path / "seedvr2_models"
    model_dir.mkdir()
    cli_path = tmp_path / "inference_cli.py"
    cli_path.write_text("# mock cli\n")

    class CropAndSeedVR2Popen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)

            if "cropdetect=limit=24:round=2:reset=0" in cmd_list:
                self.stderr = iter([
                    "[Parsed_cropdetect_0 @ 0x1] x1:157 x2:1119 y1:87 y2:629 w:962 h:542 x:158 y:88 crop=962:542:158:88\n"
                ])
                return

            if "-vf" in cmd_list and cmd_list[cmd_list.index("-vf") + 1].startswith("crop="):
                crop_cmds.append(cmd_list)
                out_path = cmd_list[-1]
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"cropped-video" * 200)
                return

            if str(cmd_list[0]) == "/tmp/seedvr2-python":
                seedvr2_calls.append(cmd_list)
                out_path = cmd_list[cmd_list.index("--output") + 1]
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(b"seedvr2-cropped-chunk" * 200)
                return

            if "-segment_time" in cmd_list:
                # Verify segment receives the cropped video rather than uncropped original
                assert cmd_list[cmd_list.index("-i") + 1].endswith("source_cropped.mp4")
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"src-cropped-chunk" * 200)
                return

            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"fake-data" * 200)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    imageio_ffmpeg.get_ffmpeg_exe()
    with patch("app.services.enhance_worker._resolve_seedvr2_python", return_value="/tmp/seedvr2-python"):
        with patch("app.services.enhance_worker._resolve_seedvr2_cli_path", return_value=str(cli_path)):
            with patch("app.services.enhance_worker._resolve_seedvr2_model_dir", return_value=str(model_dir)):
                with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 4.0, 1276, 720)):
                    with patch("app.services.enhance_worker.subprocess.Popen", CropAndSeedVR2Popen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("letterboxed.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            data={"strategy": "seedvr2"},
                            headers=AUTH,
                        )
                        assert r.status_code == 200
                        result = _wait_for_enhance_job(client, r.json()["job_id"])

    assert result["status"] == "done", f"Auto-crop + SeedVR2 failed: {result}"
    assert len(crop_cmds) == 1
    assert crop_cmds[0][crop_cmds[0].index("-vf") + 1] == "crop=962:542:158:88"
    assert len(seedvr2_calls) == 1
    assert seedvr2_calls[0][seedvr2_calls[0].index("--resolution") + 1] == "720"
