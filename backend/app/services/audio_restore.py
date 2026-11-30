"""Shared audio quality probing and LavaSR v2 restoration helpers."""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

import imageio_ffmpeg

from app.logging_utils import log_suppressed

logger = logging.getLogger("AudioRestore")

AUDIO_MIN_SAMPLE_RATE = 44100
AUDIO_MIN_BITRATE_BPS = 96_000


def resolve_enhance_python(configured_path: str = "") -> Optional[str]:
    """Return the executable path for the Enhance Python venv if present."""
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    candidates.extend([
        str(backend_dir / ".realesrgan-venv" / "bin" / "python"),
        str(backend_dir / ".venv" / "bin" / "python"),
    ])

    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def lavasr_audio_runner_path() -> str:
    backend_dir = Path(__file__).resolve().parent.parent.parent
    return str(backend_dir / "scripts" / "lavasr_audio_runner.py")


def probe_audio_quality(video_path: str) -> tuple[Optional[int], Optional[int]] | None:
    """Return (sample_rate_hz, bit_rate_bps) for the first audio stream, or None if absent/unreadable."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-i", video_path],
            capture_output=True,
            text=True,
        )
        for line in result.stderr.splitlines():
            if ": Audio:" not in line:
                continue
            sr_match = re.search(r"(\d+)\s*Hz", line)
            br_match = re.search(r"(\d+)\s*kb/s", line)
            sample_rate = int(sr_match.group(1)) if sr_match else None
            bit_rate = int(br_match.group(1)) * 1000 if br_match else None
            return sample_rate, bit_rate
    except Exception as exc:
        log_suppressed(logger, f"Could not probe audio quality for {os.path.basename(video_path)}", exc)
    return None


def is_low_quality_audio(audio_info: tuple[Optional[int], Optional[int]] | None) -> bool:
    """True when an audio stream exists and falls below standard quality (<44.1kHz or <96kbps)."""
    if audio_info is None:
        return False
    sample_rate, bit_rate = audio_info
    if sample_rate is not None and sample_rate < AUDIO_MIN_SAMPLE_RATE:
        return True
    if bit_rate is not None and 0 < bit_rate < AUDIO_MIN_BITRATE_BPS:
        return True
    return False


def _default_run(cmd: list[str], cwd: Optional[str] = None) -> tuple[int, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=env)
    return res.returncode, res.stderr or ""


def restore_audio_to_m4a(
    input_path: str,
    output_m4a: str,
    work_dir: str,
    *,
    python_executable: Optional[str] = None,
    restore_with_lavasr: bool = True,
    ffmpeg_exe: Optional[str] = None,
    run_cmd: Optional[Callable[[list[str], Optional[str]], tuple[int, str]]] = None,
) -> bool:
    """Extract audio, restore speech/bandwidth via LavaSR v2 when enabled, and encode to 48 kHz AAC."""
    ffmpeg = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    runner = run_cmd or _default_run
    backend_dir = str(Path(__file__).resolve().parent.parent.parent)
    runner_script = lavasr_audio_runner_path()

    if not restore_with_lavasr or not python_executable or not os.path.isfile(runner_script):
        rc, _ = runner([
            ffmpeg, "-y", "-i", input_path,
            "-vn", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            output_m4a,
        ], None)
        return rc == 0 and os.path.exists(output_m4a) and os.path.getsize(output_m4a) > 0

    raw_wav = os.path.join(work_dir, "audio_raw.wav")
    restored_wav = os.path.join(work_dir, "audio_restored.wav")

    rc, _ = runner([
        ffmpeg, "-y", "-i", input_path,
        "-vn", "-acodec", "pcm_s16le",
        raw_wav,
    ], None)
    if rc != 0 or not os.path.exists(raw_wav) or os.path.getsize(raw_wav) == 0:
        return False

    audio_source = raw_wav
    try:
        rc, stderr = runner([
            python_executable,
            runner_script,
            "--input", raw_wav,
            "--output", restored_wav,
        ], backend_dir)
        if rc == 0 and os.path.exists(restored_wav) and os.path.getsize(restored_wav) > 0:
            audio_source = restored_wav
            logger.info("Restored low-quality audio via LavaSR v2 (48 kHz)")
        else:
            logger.warning(f"LavaSR audio restoration failed (rc={rc}); falling back to 48kHz AAC: {stderr[-200:]}")
    except Exception as exc:
        logger.warning(f"LavaSR audio restoration error; falling back to 48kHz AAC: {exc}")

    rc, _ = runner([
        ffmpeg, "-y", "-i", audio_source,
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        output_m4a,
    ], None)
    return rc == 0 and os.path.exists(output_m4a) and os.path.getsize(output_m4a) > 0


def remux_video_with_audio(
    video_path: str,
    audio_m4a: str,
    output_path: str,
    *,
    ffmpeg_exe: Optional[str] = None,
) -> bool:
    """Mux existing video stream (stream-copy) with replacement audio track."""
    ffmpeg = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    res = subprocess.run(
        [
            ffmpeg, "-y",
            "-i", video_path,
            "-i", audio_m4a,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy",
            "-movflags", "+faststart",
            output_path,
        ],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 10_000
