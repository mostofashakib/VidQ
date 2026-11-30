"""LavaSR v2 audio restoration runner (denoising + 48 kHz bandwidth extension)."""
from __future__ import annotations

import argparse

import numpy as np
import soundfile as sf
import torch
from LavaSR.model import LavaEnhance2

TARGET_SR = 48000
CHUNK_SECONDS = 30
CROSSFADE_SECONDS = 0.05


def _crossfade_append(chunks: list[np.ndarray], fade_samples: int) -> np.ndarray:
    """Concatenate restored audio chunks with a short linear crossfade to avoid clicks."""
    if len(chunks) == 1:
        return chunks[0]

    out = chunks[0]
    for nxt in chunks[1:]:
        fade = min(fade_samples, len(out), len(nxt))
        if fade <= 0:
            out = np.concatenate([out, nxt])
            continue
        w_out = np.linspace(1.0, 0.0, fade, dtype=np.float32)
        w_in = 1.0 - w_out
        blended = out[-fade:] * w_out + nxt[:fade] * w_in
        out = np.concatenate([out[:-fade], blended, nxt[fade:]])
    return out


def restore_audio(
    input_wav: str,
    output_wav: str,
    input_sr: int = 16000,
    *,
    denoise: bool = False,
) -> None:
    model = LavaEnhance2("YatharthS/LavaSR", device="cpu")
    wav, sr = model.load_audio(input_wav, input_sr=input_sr)
    wav_1d = wav.reshape(-1)

    chunk_len = CHUNK_SECONDS * sr
    overlap = int(CROSSFADE_SECONDS * sr)
    step = max(1, chunk_len - overlap)

    if wav_1d.numel() <= chunk_len:
        with torch.inference_mode():
            restored = model.enhance(wav_1d.unsqueeze(0), enhance=True, denoise=denoise, batch=False)
        out_np = restored.detach().cpu().numpy().astype(np.float32)
    else:
        restored_chunks: list[np.ndarray] = []
        pos = 0
        total = wav_1d.numel()
        while pos < total:
            end = min(pos + chunk_len, total)
            seg = wav_1d[pos:end].unsqueeze(0)
            with torch.inference_mode():
                out_seg = model.enhance(seg, enhance=True, denoise=denoise, batch=False)
            restored_chunks.append(out_seg.detach().cpu().numpy().astype(np.float32))
            if end == total:
                break
            pos += step
        out_np = _crossfade_append(restored_chunks, int(CROSSFADE_SECONDS * TARGET_SR))

    sf.write(output_wav, out_np, TARGET_SR)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--input-sr", type=int, default=16000)
    parser.add_argument("--denoise", action="store_true", help="Enable aggressive LavaSR speech denoiser (disabled by default to preserve clarity and loudness)")
    args = parser.parse_args()
    restore_audio(args.input, args.output, input_sr=args.input_sr, denoise=args.denoise)


if __name__ == "__main__":
    main()
