"""Tests for Modal FlashVSR+ / SeedVR2 client runners and default strategy routing."""
from __future__ import annotations

import io
import os
from unittest.mock import patch

from app.config import Settings, get_settings
from app.services.modal_flashvsr import run_modal_flashvsr_chunk
from app.services.modal_seedvr2 import run_modal_seedvr2_chunk


def test_settings_default_strategy_is_flashvsr_and_modal_gpu_a100(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./test.db")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:3000")
    monkeypatch.delenv("ENHANCE_DEFAULT_STRATEGY", raising=False)
    monkeypatch.delenv("FLASHVSR_MODE", raising=False)
    monkeypatch.delenv("FLASHVSR_MODAL_GPU", raising=False)
    monkeypatch.delenv("SEEDVR2_RUNNER", raising=False)
    monkeypatch.delenv("SEEDVR2_MODAL_GPU", raising=False)

    s = Settings()
    assert s.enhance_default_strategy == "flashvsr"
    assert s.flashvsr_mode == "base"
    assert s.flashvsr_modal_gpu == "A100-80GB"
    assert s.flashvsr_chunk_duration == 20
    assert s.seedvr2_runner == "auto"
    assert s.seedvr2_modal_gpu == "A100-80GB"
    assert s.seedvr2_modal_vae_tiled is False


def test_run_modal_flashvsr_chunk_writes_atomic_output(tmp_path):
    src = tmp_path / "chunk_0000.mp4"
    src.write_bytes(b"flash-src")
    dest = tmp_path / "enhanced_chunk_0000.mp4"

    spawn_kwargs: dict = {}
    with_options_calls: list[dict] = []

    class FakeCall:
        def get(self, timeout=None):
            return b"modal-flashvsr-mp4"

        def cancel(self):
            pass

    class FakeFn:
        def with_options(self, **kwargs):
            with_options_calls.append(kwargs)
            return self

        def spawn(self, chunk_bytes, **kwargs):
            spawn_kwargs["chunk_bytes"] = chunk_bytes
            spawn_kwargs.update(kwargs)
            return FakeCall()

    with patch("modal.Function.from_name", return_value=FakeFn()) as mock_from_name:
        run_modal_flashvsr_chunk(
            chunk_path=str(src),
            enhanced_chunk=str(dest),
            app_name="vidq-flashvsr",
            function_name="restore_chunk_bytes",
            gpu="A100-80GB",
            width=1408,
            height=768,
            mode="base",
            temporal_compression=4,
            color_correction=False,
            is_cancelled=lambda: False,
        )

    mock_from_name.assert_called_once_with("vidq-flashvsr", "restore_chunk_bytes")
    assert with_options_calls == [{"gpu": "A100-80GB"}]
    assert spawn_kwargs["chunk_bytes"] == b"flash-src"
    assert spawn_kwargs["width"] == 1408
    assert spawn_kwargs["height"] == 768
    assert spawn_kwargs["mode"] == "base"
    assert dest.read_bytes() == b"modal-flashvsr-mp4"
    assert not (tmp_path / "enhanced_chunk_0000.mp4.tmp.mp4").exists()


def test_run_modal_seedvr2_chunk_writes_atomic_output_and_cancels(tmp_path):
    src = tmp_path / "chunk_0000.mp4"
    src.write_bytes(b"src-bytes")
    dest = tmp_path / "enhanced_chunk_0000.mp4"

    spawn_kwargs: dict = {}
    with_options_calls: list[dict] = []

    class FakeCall:
        def __init__(self):
            self.calls = 0
            self.cancelled = False

        def get(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError()
            return b"modal-restored-mp4"

        def cancel(self):
            self.cancelled = True

    fake_call = FakeCall()

    class FakeFn:
        def with_options(self, **kwargs):
            with_options_calls.append(kwargs)
            return self

        def spawn(self, chunk_bytes, **kwargs):
            spawn_kwargs["chunk_bytes"] = chunk_bytes
            spawn_kwargs.update(kwargs)
            return fake_call

    with patch("modal.Function.from_name", return_value=FakeFn()) as mock_from_name:
        run_modal_seedvr2_chunk(
            chunk_path=str(src),
            enhanced_chunk=str(dest),
            app_name="vidq-seedvr2",
            function_name="restore_chunk_bytes",
            gpu="A100-80GB",
            target_height=720,
            dit_model="seedvr2_ema_3b_fp16.safetensors",
            batch_size=17,
            vae_tiled=False,
            is_cancelled=lambda: False,
        )

    mock_from_name.assert_called_once_with("vidq-seedvr2", "restore_chunk_bytes")
    assert with_options_calls == [{"gpu": "A100-80GB"}]
    assert spawn_kwargs["chunk_bytes"] == b"src-bytes"
    assert spawn_kwargs["target_height"] == 720
    assert spawn_kwargs["batch_size"] == 17
    assert spawn_kwargs["vae_tiled"] is False
    assert dest.read_bytes() == b"modal-restored-mp4"
    assert not (tmp_path / "enhanced_chunk_0000.mp4.tmp.mp4").exists()


def test_enhance_routes_default_to_seedvr2_modal_when_available(client, tmp_path):
    """When default strategy is seedvr2 and runner=modal, parallel Modal GPU calls run and assemble cleanly."""
    from tests.test_enhance import _fake_mp4, _wait_for_enhance_job
    import imageio_ffmpeg

    settings = get_settings()
    modal_calls: list[dict] = []

    def fake_modal_chunk(**kwargs):
        modal_calls.append(kwargs)
        with open(kwargs["enhanced_chunk"], "wb") as f:
            f.write(b"modal-chunk" * 200)

    class SegmentAndMuxPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)
            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                for idx in range(2):
                    with open(os.path.join(chunk_dir, f"chunk_{idx:04d}.mp4"), "wb") as f:
                        f.write(b"chunk" * 200)
                return
            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"assembled" * 200)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    imageio_ffmpeg.get_ffmpeg_exe()
    with patch.object(settings, "enhance_default_strategy", "seedvr2"):
        with patch.object(settings, "seedvr2_runner", "modal"):
            with patch("app.services.enhance_worker._modal_seedvr2_available", return_value=True):
                with patch("app.services.enhance_worker.run_modal_seedvr2_chunk", side_effect=fake_modal_chunk):
                    with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 20.0, 962, 542)):
                        with patch("app.services.enhance_worker.subprocess.Popen", SegmentAndMuxPopen):
                            r = client.post(
                                "/enhance-video",
                                files=[("file", ("sd_cam.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                                headers={"Authorization": "Bearer test-token"},
                            )
                            assert r.status_code == 200
                            assert r.json()["strategy"] == "seedvr2"
                            res = _wait_for_enhance_job(client, r.json()["job_id"])

    assert res["status"] == "done", res
    assert res["strategy"] == "seedvr2"
    assert len(modal_calls) == 2
    assert all(c["target_height"] == 720 for c in modal_calls)
    assert all(c["gpu"] == "A100-80GB" for c in modal_calls)


def test_enhance_routes_default_to_flashvsr_modal_when_available(client, tmp_path):
    """Default strategy is flashvsr (Base) and computes 128-aligned dimensions cleanly."""
    from tests.test_enhance import _fake_mp4, _wait_for_enhance_job
    import imageio_ffmpeg

    settings = get_settings()
    modal_calls: list[dict] = []

    def fake_flashvsr_chunk(**kwargs):
        modal_calls.append(kwargs)
        with open(kwargs["enhanced_chunk"], "wb") as f:
            f.write(b"flash-chunk" * 200)

    class SegmentAndMuxPopen:
        def __init__(self, cmd, stdout=None, stderr=None, **kwargs):
            self.stdout = iter([])
            self.stderr = iter([])
            self.returncode = 0
            cmd_list = list(cmd)
            if "-segment_time" in cmd_list:
                chunk_dir = os.path.dirname(cmd_list[-1])
                os.makedirs(chunk_dir, exist_ok=True)
                with open(os.path.join(chunk_dir, "chunk_0000.mp4"), "wb") as f:
                    f.write(b"chunk" * 200)
                return
            out = cmd_list[-1]
            if not out.startswith("-") and "%" not in out and not out.endswith(".txt"):
                parent = os.path.dirname(out)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out, "wb") as f:
                    f.write(b"assembled" * 200)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wait(self):
            return self.returncode

        def kill(self):
            pass

    imageio_ffmpeg.get_ffmpeg_exe()
    with patch.object(settings, "enhance_default_strategy", "flashvsr"):
        with patch("app.services.enhance_worker._modal_flashvsr_available", return_value=True):
            with patch("app.services.enhance_worker.run_modal_flashvsr_chunk", side_effect=fake_flashvsr_chunk):
                with patch("app.services.enhance_worker._probe_video", return_value=(24.0, 20.0, 960, 544)):
                    with patch("app.services.enhance_worker.subprocess.Popen", SegmentAndMuxPopen):
                        r = client.post(
                            "/enhance-video",
                            files=[("file", ("sd_cam.mp4", io.BytesIO(_fake_mp4()), "video/mp4"))],
                            headers={"Authorization": "Bearer test-token"},
                        )
                        assert r.status_code == 200
                        assert r.json()["strategy"] == "flashvsr"
                        res = _wait_for_enhance_job(client, r.json()["job_id"])

    assert res["status"] == "done", res
    assert res["strategy"] == "flashvsr"
    assert len(modal_calls) == 1
    assert modal_calls[0]["mode"] == "base"
    assert modal_calls[0]["width"] == 1408
    assert modal_calls[0]["height"] == 768
    assert modal_calls[0]["gpu"] == "A100-80GB"
