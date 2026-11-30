"""Modal on-demand GPU worker app for FlashVSR+ video restoration.

Deploy once from `backend/` via:
    .venv/bin/modal deploy modal_flashvsr_app.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import modal

APP_NAME = "vidq-flashvsr"
MODEL_VOLUME_NAME = "vidq-flashvsr-models"
FLASHVSR_REPO_DIR = "/opt/flashvsr_plus"
MODELS_MOUNT_DIR = "/models"
HF_REPO_ID = "ruchangyao/FlashVSR_plus"
VALID_MODES = ("base", "turbo", "v1")

flashvsr_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("git", "ffmpeg", "libgl1", "libglib2.0-0")
    .pip_install(
        "torch>=2.5,<2.8",
        "einops>=0.8",
        "imageio>=2.37",
        "imageio-ffmpeg>=0.6",
        "numpy>=2.0",
        "opencv-python-headless>=4.10",
        "Pillow>=10.0",
        "safetensors>=0.5",
        "tqdm>=4.66",
        "huggingface_hub>=0.28",
    )
    .run_commands(
        f"git clone --depth 1 https://github.com/OpenImagingLab/FlashVSR_Plus.git {FLASHVSR_REPO_DIR}",
        (
            f"cd {FLASHVSR_REPO_DIR} && "
            "pip install -e . --no-deps && "
            "pip install -e operators/flashvsr_attn --no-build-isolation --no-deps"
        ),
    )
    .add_local_file(str(Path(__file__).resolve()), "/root/modal_flashvsr_app.py")
)

model_volume = modal.Volume.from_name(MODEL_VOLUME_NAME, create_if_missing=True)
app = modal.App(APP_NAME, image=flashvsr_image, include_source=False)


def _align_128(value: int) -> int:
    return max(128, int(round(value / 128.0) * 128))


def _ensure_models_cached(mode: str) -> None:
    from huggingface_hub import hf_hub_download

    os.makedirs(MODELS_MOUNT_DIR, exist_ok=True)
    needed = [
        "TCDecoder.ckpt",
        f"{mode}/dit.safetensors",
        f"{mode}/lq_proj_in.safetensors",
    ]
    missing = [
        rel
        for rel in needed
        if not os.path.isfile(os.path.join(MODELS_MOUNT_DIR, rel))
        or os.path.getsize(os.path.join(MODELS_MOUNT_DIR, rel)) == 0
    ]
    if not missing:
        return

    for rel in missing:
        hf_hub_download(
            repo_id=HF_REPO_ID,
            filename=rel,
            local_dir=MODELS_MOUNT_DIR,
        )
    model_volume.commit()


def _mount_ckpts_symlink() -> None:
    repo_ckpts = Path(FLASHVSR_REPO_DIR) / "ckpts"
    if repo_ckpts.is_symlink():
        if os.readlink(repo_ckpts) == MODELS_MOUNT_DIR:
            return
        repo_ckpts.unlink()
    elif repo_ckpts.exists():
        shutil.rmtree(repo_ckpts)
    os.symlink(MODELS_MOUNT_DIR, str(repo_ckpts))


@app.function(
    gpu=os.getenv("FLASHVSR_MODAL_GPU", "A100-80GB"),
    volumes={MODELS_MOUNT_DIR: model_volume},
    timeout=1800,
    scaledown_window=120,
)
def restore_chunk_bytes(
    chunk_bytes: bytes,
    *,
    width: int = 1280,
    height: int = 768,
    mode: str = "base",
    temporal_compression: int = 4,
    color_correction: bool = False,
) -> bytes:
    """Restore a single video chunk via FlashVSR+ on an on-demand Modal GPU."""
    normalized_mode = mode.lower().strip()
    if normalized_mode not in VALID_MODES:
        raise ValueError(f"Unsupported FlashVSR+ mode {mode!r}; expected one of {VALID_MODES}")

    target_w = _align_128(width)
    target_h = _align_128(height)
    _ensure_models_cached(normalized_mode)
    _mount_ckpts_symlink()

    with tempfile.TemporaryDirectory(prefix="flashvsr_chunk_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        in_path = tmp_path / "input.mp4"
        out_path = tmp_path / "output.mp4"
        in_path.write_bytes(chunk_bytes)

        cmd = [
            "python3",
            "-m",
            "inference.run_stream",
            "--input",
            str(in_path),
            "--mode",
            normalized_mode,
            "--output",
            str(out_path),
            "--width",
            str(target_w),
            "--height",
            str(target_h),
            "--temporal-compression",
            str(temporal_compression if temporal_compression in (1, 2, 4) else 4),
            "--attn-kernel",
            "triton_block_sparse",
            "--video-preset",
            "fast",
        ]
        if color_correction:
            cmd.append("--cf")

        proc = subprocess.run(
            cmd,
            cwd=FLASHVSR_REPO_DIR,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            tail = (proc.stderr or proc.stdout or "")[-1200:]
            raise RuntimeError(f"FlashVSR+ Modal inference failed (rc={proc.returncode}): {tail}")

        return out_path.read_bytes()
