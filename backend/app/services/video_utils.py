import logging
import os
import re
import subprocess
import tempfile

import imageio_ffmpeg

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


def probe_video_dimensions(video_path: str) -> tuple[int, int] | None:
    """Return (width, height) via ffmpeg -i probe, or None if unable."""
    try:
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, "-i", video_path],
            capture_output=True, text=True,
        )
        match = re.search(r'Video:.*?(\d{2,5})x(\d{2,5})', result.stderr)
        if match:
            return int(match.group(1)), int(match.group(2))
    except Exception as exc:
        log_suppressed(logger, f"Could not probe dimensions for {os.path.basename(video_path)}", exc)
    return None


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
