"""Modal on-demand GPU worker app for SeedVR2 3B video restoration.

Deploy once from `backend/` via:
    .venv/bin/modal deploy modal_seedvr2_app.py
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import modal

APP_NAME = "vidq-seedvr2"
MODEL_VOLUME_NAME = "vidq-seedvr2-models"
SEEDVR2_REPO_DIR = "/opt/seedvr2"
MODELS_MOUNT_DIR = "/models"
DEFAULT_VAE_MODEL = "ema_vae_fp16.safetensors"

seedvr2_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("git", "ffmpeg", "libgl1", "libglib2.0-0")
    .pip_install(
        "torch",
        "torchvision",
        "safetensors",
        "numpy",
        "tqdm",
        "psutil",
        "einops",
        "omegaconf>=2.3.0",
        "diffusers>=0.33.1",
        "peft>=0.17.0",
        "rotary_embedding_torch>=0.5.3",
        "opencv-python-headless",
        "gguf",
        "matplotlib",
        "huggingface-hub",
    )
    .run_commands(
        f"git clone --depth 1 https://github.com/numz/ComfyUI-SeedVR2_VideoUpscaler.git {SEEDVR2_REPO_DIR}"
    )
    .add_local_file(str(Path(__file__).resolve()), "/root/modal_seedvr2_app.py")
)

model_volume = modal.Volume.from_name(MODEL_VOLUME_NAME, create_if_missing=True)
app = modal.App(APP_NAME, image=seedvr2_image, include_source=False)


def _ensure_models_cached(dit_model: str, vae_model: str = DEFAULT_VAE_MODEL) -> None:
    from huggingface_hub import hf_hub_download

    os.makedirs(MODELS_MOUNT_DIR, exist_ok=True)
    needed = [
        fn
        for fn in (dit_model, vae_model)
        if not os.path.isfile(os.path.join(MODELS_MOUNT_DIR, fn))
        or os.path.getsize(os.path.join(MODELS_MOUNT_DIR, fn)) == 0
    ]
    if not needed:
        return

    for fn in needed:
        hf_hub_download(
            repo_id="numz/SeedVR2_comfyUI",
            filename=fn,
            local_dir=MODELS_MOUNT_DIR,
        )
    model_volume.commit()


@app.function(
    gpu=os.getenv("SEEDVR2_MODAL_GPU", "A100-80GB"),
    volumes={MODELS_MOUNT_DIR: model_volume},
    timeout=1800,
    scaledown_window=120,
)
def restore_chunk_bytes(
    chunk_bytes: bytes,
    *,
    target_height: int = 720,
    dit_model: str = "seedvr2_ema_3b_fp16.safetensors",
    batch_size: int = 17,
    vae_tiled: bool = False,
) -> bytes:
    """Restore a single video chunk via SeedVR2 on an on-demand Modal GPU."""
    _ensure_models_cached(dit_model)

    with tempfile.TemporaryDirectory(prefix="seedvr2_chunk_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        in_path = tmp_path / "input.mp4"
        out_path = tmp_path / "output.mp4"
        in_path.write_bytes(chunk_bytes)

        cmd = [
            "python3",
            f"{SEEDVR2_REPO_DIR}/inference_cli.py",
            str(in_path),
            "--output", str(out_path),
            "--output_format", "mp4",
            "--video_backend", "ffmpeg",
            "--model_dir", MODELS_MOUNT_DIR,
            "--dit_model", dit_model,
            "--resolution", str(target_height),
            "--batch_size", str(batch_size),
            "--uniform_batch_size",
            "--color_correction", "lab",
            "--cuda_device", "0",
        ]
        if vae_tiled:
            cmd.extend(["--vae_encode_tiled", "--vae_decode_tiled"])

        proc = subprocess.run(
            cmd,
            cwd=SEEDVR2_REPO_DIR,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            tail = (proc.stderr or proc.stdout or "")[-1000:]
            raise RuntimeError(f"SeedVR2 Modal inference failed (rc={proc.returncode}): {tail}")

        return out_path.read_bytes()
