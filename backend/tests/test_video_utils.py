"""Tests for post-download video/audio quality normalization in video_utils."""
from __future__ import annotations

import os
from types import SimpleNamespace

from app.services import audio_restore, video_utils


def test_is_low_quality_audio_thresholds():
    assert audio_restore.is_low_quality_audio(None) is False
    assert audio_restore.is_low_quality_audio((24000, 128_000)) is True
    assert audio_restore.is_low_quality_audio((16000, None)) is True
    assert audio_restore.is_low_quality_audio((44100, 64_000)) is True
    assert audio_restore.is_low_quality_audio((44100, 96_000)) is False
    assert audio_restore.is_low_quality_audio((48000, 192_000)) is False
    assert audio_restore.is_low_quality_audio((48000, None)) is False


def test_probe_audio_quality_parses_ffmpeg_header(monkeypatch):
    sample_stderr = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'clip.mp4':\n"
        "  Stream #0:0: Video: h264, yuv420p, 1280x720, 1500 kb/s, 30 fps\n"
        "  Stream #0:1: Audio: aac (LC), 24000 Hz, stereo, fltp, 64 kb/s\n"
    )
    monkeypatch.setattr(audio_restore.imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(
        audio_restore.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stderr=sample_stderr, returncode=1),
    )

    assert audio_restore.probe_audio_quality("clip.mp4") == (24000, 64_000)


def test_ensure_min_quality_keeps_low_res_native_without_lanczos(tmp_path, monkeypatch):
    video = tmp_path / "lowres.mp4"
    video.write_bytes(b"orig-360p" * 2000)
    ffmpeg_calls = []

    monkeypatch.setattr(video_utils, "probe_video_dimensions", lambda _: (640, 360))
    monkeypatch.setattr(video_utils, "probe_audio_quality", lambda _: (48000, 128_000))
    monkeypatch.setattr(
        video_utils.subprocess,
        "run",
        lambda cmd, **kwargs: ffmpeg_calls.append(cmd) or SimpleNamespace(returncode=0, stderr=""),
    )

    result = video_utils.ensure_min_quality(str(video))
    assert result == str(video)
    assert video.exists()
    assert not ffmpeg_calls


def test_ensure_min_quality_fixes_low_quality_audio_on_low_res_video(tmp_path, monkeypatch):
    video = tmp_path / "lowres_bad_audio.mp4"
    video.write_bytes(b"orig-360p-audio" * 2000)
    restore_calls = []

    def fake_restore(input_path, output_m4a, work_dir, **kwargs):
        restore_calls.append(input_path)
        with open(output_m4a, "wb") as f:
            f.write(b"restored-48k" * 500)
        return True

    def fake_remux(video_path, audio_m4a, out_path, **kwargs):
        with open(out_path, "wb") as f:
            f.write(b"remuxed-360p-fixed-audio" * 2000)
        return True

    monkeypatch.setattr(video_utils, "probe_video_dimensions", lambda _: (640, 360))
    monkeypatch.setattr(video_utils, "probe_audio_quality", lambda _: (24000, 48_000))
    monkeypatch.setattr(video_utils, "restore_audio_to_m4a", fake_restore)
    monkeypatch.setattr(video_utils, "remux_video_with_audio", fake_remux)

    result = video_utils.ensure_min_quality(str(video))
    assert result == str(video)
    assert restore_calls == [str(video)]
    assert video.read_bytes().startswith(b"remuxed-360p-fixed-audio")


def test_ensure_min_quality_keeps_original_when_downscaled_720p_is_larger(tmp_path, monkeypatch):
    video = tmp_path / "highres_compact.mp4"
    video.write_bytes(b"a" * 20_000)
    downscaled_path = tmp_path / "highres_compact_720p.mp4"

    monkeypatch.setattr(video_utils, "probe_video_dimensions", lambda _: (1920, 1080))
    monkeypatch.setattr(video_utils, "probe_audio_quality", lambda _: (48000, 192_000))
    monkeypatch.setattr(video_utils.imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")

    def fake_run(cmd, **kwargs):
        # Simulate CRF 18 downscale producing a larger file (30 KB > 20 KB original)
        with open(cmd[-1], "wb") as f:
            f.write(b"b" * 30_000)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(video_utils.subprocess, "run", fake_run)

    result = video_utils.ensure_min_quality(str(video))
    assert result == str(video)
    assert video.exists()
    assert video.stat().st_size == 20_000
    assert not downscaled_path.exists()


def test_ensure_min_quality_keeps_downscaled_720p_when_smaller(tmp_path, monkeypatch):
    video = tmp_path / "highres_huge.mp4"
    video.write_bytes(b"a" * 50_000)
    downscaled_path = tmp_path / "highres_huge_720p.mp4"

    monkeypatch.setattr(video_utils, "probe_video_dimensions", lambda _: (1920, 1080))
    monkeypatch.setattr(video_utils, "probe_audio_quality", lambda _: (48000, 192_000))
    monkeypatch.setattr(video_utils.imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")

    def fake_run(cmd, **kwargs):
        with open(cmd[-1], "wb") as f:
            f.write(b"b" * 25_000)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(video_utils.subprocess, "run", fake_run)

    result = video_utils.ensure_min_quality(str(video))
    assert result == str(downscaled_path)
    assert downscaled_path.exists()
    assert not video.exists()
