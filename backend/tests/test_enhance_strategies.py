"""Unit tests for pure enhance strategy planning and shared media builders."""
from __future__ import annotations

import signal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.enhance_strategies import (
    ChunkExecutionPlan,
    flashvsr_target_dimensions,
    format_subprocess_failure,
    is_invalid_tilesize_error,
    is_process_segfault,
    normalize_strategy,
    resolve_execution_plan,
    resolve_strategy_chunk_duration,
    target_enhance_height,
)
from app.services.ffmpeg_utils import build_concat_mux_command, probe_video_summary
from app.services.video_utils import build_spandrel_pipe_command


def test_normalize_strategy_handles_defaults_and_rejects_unknown():
    assert normalize_strategy(None, default="flashvsr") == "flashvsr"
    assert normalize_strategy("  SeedVR2 ", default="flashvsr") == "seedvr2"
    assert normalize_strategy("REALESRGAN", default="flashvsr") == "realesrgan"
    with pytest.raises(ValueError, match="Unsupported enhance strategy"):
        normalize_strategy("unknown", default="flashvsr")


def test_flashvsr_target_dimensions_aligns_to_128_preserving_aspect():
    assert flashvsr_target_dimensions(960, 544, 720) == (1408, 768)
    assert flashvsr_target_dimensions(640, 480, 720) == (1024, 768)
    assert flashvsr_target_dimensions(540, 960, 1080) == (512, 1024)
    assert target_enhance_height(541, "flashvsr") == 720


def test_resolve_strategy_chunk_duration_and_execution_plan():
    fake_settings = SimpleNamespace(
        flashvsr_chunk_duration=20,
        flashvsr_modal_max_workers=4,
        seedvr2_chunk_duration=10,
        seedvr2_modal_max_workers=4,
        seedvr2_modal_batch_size=17,
        seedvr2_modal_vae_tiled=False,
        seedvr2_batch_size=5,
        seedvr2_vae_tiled=True,
    )
    assert resolve_strategy_chunk_duration("flashvsr", fake_settings, fallback_duration=60) == 20
    assert resolve_strategy_chunk_duration("seedvr2", fake_settings, fallback_duration=60) == 10
    assert resolve_strategy_chunk_duration("realesrgan", fake_settings, fallback_duration=60) == 60

    flash_plan = resolve_execution_plan(
        "flashvsr", seedvr2_runner="modal", pending_count=2, settings=fake_settings, max_local_workers=5
    )
    assert flash_plan == ChunkExecutionPlan(chunk_workers=2, seedvr2_batch_size=5, seedvr2_vae_tiled=True)

    seed_modal_plan = resolve_execution_plan(
        "seedvr2", seedvr2_runner="modal", pending_count=8, settings=fake_settings, max_local_workers=5
    )
    assert seed_modal_plan == ChunkExecutionPlan(chunk_workers=4, seedvr2_batch_size=17, seedvr2_vae_tiled=False)

    seed_local_plan = resolve_execution_plan(
        "seedvr2", seedvr2_runner="local", pending_count=8, settings=fake_settings, max_local_workers=5
    )
    assert seed_local_plan == ChunkExecutionPlan(chunk_workers=1, seedvr2_batch_size=5, seedvr2_vae_tiled=True)


def test_subprocess_failure_helpers():
    assert is_process_segfault(-signal.SIGSEGV) is True
    assert is_process_segfault(1) is False
    assert is_invalid_tilesize_error("Invalid tilesize argument") is True
    assert "SIGSEGV" in format_subprocess_failure(-signal.SIGSEGV, "boom")
    assert format_subprocess_failure(2, "error detail") == "Subprocess failed (rc=2): error detail"


def test_shared_command_builders_and_summary_probe():
    cmd = build_spandrel_pipe_command(
        python_executable="/tmp/py",
        runner_path="/tmp/runner.py",
        input_path="/tmp/in.mp4",
        output_path="/tmp/out.mp4",
        model_path="/tmp/model.pth",
        width=640,
        height=360,
        fps=24.0,
        target_height=720,
        ffmpeg_exe="ffmpeg",
    )
    assert cmd[:4] == ["/tmp/py", "/tmp/runner.py", "--pipe", "--input"]
    assert "--target-height" in cmd and cmd[cmd.index("--target-height") + 1] == "720"

    mux_audio = build_concat_mux_command(
        ffmpeg_exe="ffmpeg", concat_list_path="list.txt", output_path="out.mp4", audio_path="a.m4a"
    )
    assert "-map" in mux_audio and "a.m4a" in mux_audio

    mux_silent = build_concat_mux_command(
        ffmpeg_exe="ffmpeg", concat_list_path="list.txt", output_path="out.mp4", audio_path=None
    )
    assert "-map" not in mux_silent and mux_silent[-1] == "out.mp4"

    fake_stderr = "Duration: 00:01:30.50, start: 0.0\nStream #0:0: Video: h264, 1280x720, 24 fps\n"
    with patch("app.services.ffmpeg_utils._probe_output", return_value=fake_stderr):
        assert probe_video_summary("fake.mp4") == (24.0, 90.5, 1280, 720)
