import logging
import os
import re
import subprocess
import tempfile

import imageio_ffmpeg

from pathlib import Path
from typing import Callable, Optional

from app.config import get_settings
from app.logging_utils import log_suppressed
from app.services.audio_restore import (
    is_low_quality_audio,
    probe_audio_quality,
    remux_video_with_audio,
    resolve_enhance_python,
    restore_audio_to_m4a,
)

logger = logging.getLogger("VideoUtils")

FFMPEG_RESIZE_TIMEOUT_SECS = 600  # 10 min; large 4K source files can be slow


def resolve_enhance_model_path(configured_path: str = "") -> Optional[str]:
    """Return path to the Spandrel/Real-ESRGAN restoration model if present."""
    candidates = []
    if configured_path:
        candidates.append(str(Path(configured_path).expanduser()))

    backend_dir = Path(__file__).resolve().parent.parent.parent
    models_dir = backend_dir / "models" / "realesrgan"
    candidates.extend([
        str(models_dir / "RealESRGAN_x2plus.pth"),
        str(models_dir / "2xNomosUni_compact_multijpg_ldl.safetensors"),
        str(models_dir / "RealESRGAN_x4plus.pth"),
    ])

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def spandrel_runner_path() -> str:
    backend_dir = Path(__file__).resolve().parent.parent.parent
    return str(backend_dir / "scripts" / "realesrgan_python_runner.py")


def build_spandrel_pipe_command(
    *,
    python_executable: str,
    input_path: str,
    output_path: str,
    model_path: str,
    width: int,
    height: int,
    fps: float,
    target_height: int,
    ffmpeg_exe: str,
    batch_size: int = 4,
    runner_path: Optional[str] = None,
) -> list[str]:
    """Build the piped Spandrel video upscale subprocess command."""
    return [
        python_executable,
        runner_path or spandrel_runner_path(),
        "--pipe",
        "--input", input_path,
        "--width", str(width),
        "--height", str(height),
        "--fps", str(fps),
        "--target-height", str(target_height),
        "--model", model_path,
        "--batch-size", str(batch_size),
        "--ffmpeg", ffmpeg_exe,
        "--output", output_path,
    ]


def probe_video_details(video_path: str) -> tuple[int, int, float, str] | None:
    """Return (width, height, fps, codec_name) via ffmpeg -i probe, or None if unable."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-i", video_path],
            capture_output=True, text=True,
        )
        for line in result.stderr.splitlines():
            if ": Video:" not in line:
                continue
            dim_match = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if not dim_match:
                continue
            fps_match = re.search(r"(\d+(?:\.\d+)?)\s*fps", line)
            codec_match = re.search(r": Video:\s*([a-zA-Z0-9_]+)", line)
            width = int(dim_match.group(1))
            height = int(dim_match.group(2))
            fps = float(fps_match.group(1)) if fps_match else 30.0
            codec = codec_match.group(1).lower() if codec_match else ""
            return width, height, fps, codec
    except Exception as exc:
        log_suppressed(logger, f"Could not probe video details for {os.path.basename(video_path)}", exc)
    return None


def probe_video_dimensions(video_path: str) -> tuple[int, int] | None:
    """Return (width, height) via ffmpeg -i probe, or None if unable."""
    details = probe_video_details(video_path)
    if details is None:
        return None
    return details[0], details[1]


def _replace_with_remuxed_audio(video_path: str, audio_m4a: str, temp_dir: str) -> bool:
    """Stream-copy video with restored audio into a temp file and atomically replace video_path."""
    ext = os.path.splitext(video_path)[1] or ".mp4"
    remuxed = os.path.join(temp_dir, f"remuxed{ext}")
    if not remux_video_with_audio(video_path, audio_m4a, remuxed):
        return False
    os.replace(remuxed, video_path)
    return True


def ensure_min_quality(video_path: str, min_height: int = 720) -> str:
    """Normalize downloaded video & audio quality in place.

    - Non-standard / low-quality audio (< 44.1 kHz or < 96 kbps) is automatically
      restored with LavaSR v2 (48 kHz AAC) when enabled.
    - Videos below `min_height` (e.g. 360p/480p) are kept at native resolution so
      the library card presents the AI "Upscale to 720p" option instead of naive
      Lanczos stretching.
    - Videos above `min_height` are downscaled to `min_height` only if the
      downscaled file is strictly smaller than the higher-quality original.
    """
    settings = get_settings()
    dims = probe_video_dimensions(video_path)
    audio_info = probe_audio_quality(video_path)

    with tempfile.TemporaryDirectory(prefix="vidq_norm_") as tmp_dir:
        fixed_audio_m4a: str | None = None
        if settings.enhance_audio_restore and is_low_quality_audio(audio_info):
            candidate_m4a = os.path.join(tmp_dir, "restored_audio.m4a")
            python_exe = resolve_enhance_python(settings.real_esrgan_python)
            logger.info(
                f"Low-quality audio detected ({audio_info}) for {os.path.basename(video_path)} — restoring"
            )
            if restore_audio_to_m4a(
                video_path,
                candidate_m4a,
                tmp_dir,
                python_executable=python_exe,
                restore_with_lavasr=True,
            ):
                fixed_audio_m4a = candidate_m4a

        if dims is None:
            logger.warning(f"Could not probe {os.path.basename(video_path)} — skipping resize")
            if fixed_audio_m4a:
                _replace_with_remuxed_audio(video_path, fixed_audio_m4a, tmp_dir)
            return video_path

        width, height = dims
        if height <= min_height:
            if height < min_height:
                logger.info(
                    f"Video is {width}x{height} (< {min_height}p) — keeping native resolution for AI upscale option"
                )
            else:
                logger.info(f"Video {width}x{height} — already at {min_height}p")
            if fixed_audio_m4a:
                _replace_with_remuxed_audio(video_path, fixed_audio_m4a, tmp_dir)
            return video_path

        # height > min_height: downscale to 720p, but keep the original if 720p ends up larger.
        ext = os.path.splitext(video_path)[1] or ".mp4"
        source_for_compare = video_path
        if fixed_audio_m4a:
            remuxed_src = os.path.join(tmp_dir, f"src_fixed_audio{ext}")
            if remux_video_with_audio(video_path, fixed_audio_m4a, remuxed_src):
                source_for_compare = remuxed_src

        logger.info(f"Video is {width}x{height} — attempting downscale to {min_height}p with Lanczos")
        base, orig_ext = os.path.splitext(video_path)
        out_path = f"{base}_{min_height}p{orig_ext}"
        try:
            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            cmd = [
                ffmpeg_exe, "-y",
                "-i", source_for_compare,
                "-vf", f"scale=-2:{min_height}:flags=lanczos",
                "-c:v", "libx264",
                "-crf", "18",
                "-preset", "slow",
                "-c:a", "copy",
                out_path,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_RESIZE_TIMEOUT_SECS)
            if result.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                downscaled_size = os.path.getsize(out_path)
                original_size = os.path.getsize(source_for_compare)
                if downscaled_size >= original_size:
                    os.remove(out_path)
                    logger.info(
                        f"Downscaled {min_height}p ({downscaled_size // 1024}KB) >= original "
                        f"({original_size // 1024}KB) — keeping better-quality original"
                    )
                    if source_for_compare != video_path:
                        os.replace(source_for_compare, video_path)
                    return video_path

                os.remove(video_path)
                logger.info(
                    f"Downscaled to {min_height}p: {os.path.basename(out_path)} "
                    f"({downscaled_size // 1024}KB < {original_size // 1024}KB)"
                )
                return out_path
            logger.error(f"Downscale failed (rc={result.returncode}): {result.stderr[-300:]}")
        except subprocess.TimeoutExpired:
            logger.error(f"Downscale timed out for {os.path.basename(video_path)}")
        except Exception as e:
            logger.error(f"Downscale error: {e}")

        if os.path.exists(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        if source_for_compare != video_path and os.path.exists(source_for_compare):
            os.replace(source_for_compare, video_path)
        return video_path


_CROP_LINE_RE = re.compile(r"\bcrop=(\d+):(\d+):(\d+):(\d+)\b")
_MIN_CROP_AREA_SAVINGS = 0.08  # Skip cropping if < 8% black border area
_MIN_CROP_BORDER_PX = 16
_MIN_CROP_DIM_RATIO = 0.35


def _cropdetect_sample_timestamps(duration: float) -> list[float]:
    if duration <= 2.0:
        return [0.0]
    if duration <= 12.0:
        return [round(duration * 0.25, 2), round(duration * 0.65, 2)]
    return [round(duration * 0.15, 2), round(duration * 0.5, 2), round(duration * 0.85, 2)]


def parse_cropdetect_union(
    stderr_text: str,
    frame_width: int,
    frame_height: int,
) -> Optional[tuple[int, int, int, int]]:
    """Compute a conservative even-aligned union (w, h, x, y) crop box from ffmpeg cropdetect logs."""
    if frame_width < 32 or frame_height < 32:
        return None

    boxes: list[tuple[int, int, int, int]] = []
    for match in _CROP_LINE_RE.finditer(stderr_text or ""):
        w, h, x, y = (int(match.group(i)) for i in range(1, 5))
        if w <= 0 or h <= 0:
            continue
        x2 = min(frame_width, x + w)
        y2 = min(frame_height, y + h)
        x = max(0, x)
        y = max(0, y)
        if x2 > x and y2 > y:
            boxes.append((x, y, x2, y2))

    if not boxes:
        return None

    min_x = min(b[0] for b in boxes) & ~1
    min_y = min(b[1] for b in boxes) & ~1
    max_x2 = min(frame_width, (max(b[2] for b in boxes) + 1) & ~1)
    max_y2 = min(frame_height, (max(b[3] for b in boxes) + 1) & ~1)
    crop_w = (max_x2 - min_x) & ~1
    crop_h = (max_y2 - min_y) & ~1

    if crop_w < frame_width * _MIN_CROP_DIM_RATIO or crop_h < frame_height * _MIN_CROP_DIM_RATIO:
        return None
    if (frame_width - crop_w) < _MIN_CROP_BORDER_PX and (frame_height - crop_h) < _MIN_CROP_BORDER_PX:
        return None

    orig_area = frame_width * frame_height
    crop_area = crop_w * crop_h
    if crop_area <= 0 or (1.0 - (crop_area / orig_area)) < _MIN_CROP_AREA_SAVINGS:
        return None

    return crop_w, crop_h, min_x, min_y


def detect_letterbox_crop(
    video_path: str,
    width: int,
    height: int,
    *,
    duration: float = 0.0,
    ffmpeg_exe: Optional[str] = None,
    run_cmd: Optional[Callable[[list[str]], tuple[int, str]]] = None,
) -> Optional[tuple[int, int, int, int]]:
    """Probe sample frames with ffmpeg cropdetect to detect significant black borders."""
    ffmpeg = ffmpeg_exe or imageio_ffmpeg.get_ffmpeg_exe()
    stderr_chunks: list[str] = []

    def _default_probe(cmd: list[str]) -> tuple[int, str]:
        res = subprocess.run(cmd, capture_output=True, text=True)
        return res.returncode, res.stderr or ""

    probe = run_cmd or _default_probe
    for ts in _cropdetect_sample_timestamps(duration):
        cmd = [ffmpeg, "-v", "info"]
        if ts > 0:
            cmd.extend(["-ss", f"{ts:.2f}"])
        cmd.extend([
            "-i", video_path,
            "-vframes", "8",
            "-vf", "cropdetect=limit=24:round=2:reset=0",
            "-f", "null", "-",
        ])
        try:
            rc, stderr = probe(cmd)
            if rc == 0 and stderr:
                stderr_chunks.append(stderr)
        except Exception as exc:
            log_suppressed(logger, f"cropdetect probe failed at t={ts}", exc, level="debug")

    return parse_cropdetect_union("\n".join(stderr_chunks), width, height)
