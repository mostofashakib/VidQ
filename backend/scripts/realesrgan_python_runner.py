"""Spandrel-based video restoration runner supporting zero-PNG ffmpeg piping and directory mode."""
from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

import cv2
import numpy as np
import spandrel
import torch


def _select_device() -> torch.device:
    if torch.backends.mps.is_available():
        return torch.device("mps")
    if torch.cuda.is_available():
        return torch.device("cuda")
    return torch.device("cpu")


def _load_model(model_path: str, device: torch.device) -> spandrel.ImageModelDescriptor:
    descriptor = spandrel.ModelLoader(device=device).load_from_file(model_path)
    if not isinstance(descriptor, spandrel.ImageModelDescriptor):
        raise RuntimeError(f"Unsupported Spandrel model type: {type(descriptor).__name__}")
    descriptor.eval()
    return descriptor


def _infer_tiled(
    model: spandrel.ImageModelDescriptor,
    tensor: torch.Tensor,
    tile: int,
    tile_pad: int = 16,
) -> torch.Tensor:
    """Run inference over spatial tiles to bound VRAM / unified memory usage."""
    batch, channels, height, width = tensor.shape
    scale = model.scale
    output = tensor.new_empty((batch, channels, height * scale, width * scale))

    tiles_x = (width + tile - 1) // tile
    tiles_y = (height + tile - 1) // tile

    for y in range(tiles_y):
        for x in range(tiles_x):
            ofs_x = x * tile
            ofs_y = y * tile
            in_start_x = max(ofs_x - tile_pad, 0)
            in_end_x = min(ofs_x + tile + tile_pad, width)
            in_start_y = max(ofs_y - tile_pad, 0)
            in_end_y = min(ofs_y + tile + tile_pad, height)

            patch = tensor[:, :, in_start_y:in_end_y, in_start_x:in_end_x]
            out_patch = model(patch)

            out_start_x = (ofs_x - in_start_x) * scale
            out_end_x = out_start_x + min(tile, width - ofs_x) * scale
            out_start_y = (ofs_y - in_start_y) * scale
            out_end_y = out_start_y + min(tile, height - ofs_y) * scale

            dst_start_x = ofs_x * scale
            dst_end_x = min(ofs_x + tile, width) * scale
            dst_start_y = ofs_y * scale
            dst_end_y = min(ofs_y + tile, height) * scale

            output[:, :, dst_start_y:dst_end_y, dst_start_x:dst_end_x] = out_patch[
                :, :, out_start_y:out_end_y, out_start_x:out_end_x
            ]
    return output


def _infer_batch(
    model: spandrel.ImageModelDescriptor,
    rgb_frames: list[np.ndarray],
    device: torch.device,
    tile: int,
) -> np.ndarray:
    arr = np.stack(rgb_frames, axis=0)
    with torch.inference_mode():
        tensor = torch.from_numpy(arr).permute(0, 3, 1, 2).float().div(255.0).to(device)
        if tile > 0:
            out = _infer_tiled(model, tensor, tile=tile)
        else:
            out = model(tensor)
        return out.clamp(0.0, 1.0).mul(255.0).byte().permute(0, 2, 3, 1).cpu().numpy()


def _infer_batch_with_fallback(
    model: spandrel.ImageModelDescriptor,
    rgb_frames: list[np.ndarray],
    device: torch.device,
    tile: int,
) -> np.ndarray:
    """Retry single-frame and tiled inference if batched inference hits OOM."""
    try:
        return _infer_batch(model, rgb_frames, device, tile)
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "out of memory" not in msg and "buffer size" not in msg:
            raise
        if device.type == "mps":
            torch.mps.empty_cache()
        elif device.type == "cuda":
            torch.cuda.empty_cache()
        fallback_tile = tile if tile > 0 else 512
        results = [
            _infer_batch(model, [frame], device, fallback_tile)[0]
            for frame in rgb_frames
        ]
        return np.stack(results, axis=0)


def _decoded_dimensions(input_video: str, fallback_w: int, fallback_h: int) -> tuple[int, int]:
    """Return auto-rotated decoded frame dimensions so rawvideo reshaping matches ffmpeg output."""
    cap = cv2.VideoCapture(input_video)
    try:
        if cap.isOpened():
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            if w > 0 and h > 0:
                return w, h
    finally:
        cap.release()
    return fallback_w, fallback_h


def enhance_pipe(
    *,
    input_video: str,
    output_video: str,
    width: int,
    height: int,
    fps: float,
    target_height: int,
    model_path: str,
    ffmpeg_exe: str,
    batch_size: int = 4,
    tile: int = 0,
) -> None:
    """Stream raw RGB frames from ffmpeg through Spandrel and back to ffmpeg without PNG disk I/O."""
    device = _select_device()
    model = _load_model(model_path, device)
    width, height = _decoded_dimensions(input_video, width, height)
    out_w = width * model.scale
    out_h = height * model.scale

    decode_cmd = [
        ffmpeg_exe, "-y", "-loglevel", "error", "-i", input_video,
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    encode_cmd = [
        ffmpeg_exe, "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{out_w}x{out_h}", "-r", str(fps),
        "-i", "-",
        "-vf", f"scale=-2:{target_height}:flags=lanczos",
        "-c:v", "libx264", "-crf", "18", "-preset", "slow",
        "-pix_fmt", "yuv420p",
        output_video,
    ]

    dec = subprocess.Popen(decode_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    enc = subprocess.Popen(encode_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    frame_bytes = width * height * 3
    batch: list[np.ndarray] = []

    try:
        assert dec.stdout is not None and enc.stdin is not None
        while True:
            raw = dec.stdout.read(frame_bytes)
            if len(raw) < frame_bytes:
                break
            frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
            batch.append(frame)
            if len(batch) >= batch_size:
                out_np = _infer_batch_with_fallback(model, batch, device, tile)
                for f in out_np:
                    enc.stdin.write(f.tobytes())
                batch.clear()

        if batch:
            out_np = _infer_batch_with_fallback(model, batch, device, tile)
            for f in out_np:
                enc.stdin.write(f.tobytes())

        enc.stdin.close()
        dec_stderr = dec.stderr.read().decode(errors="replace") if dec.stderr else ""
        enc_stderr = enc.stderr.read().decode(errors="replace") if enc.stderr else ""
        dec_rc = dec.wait()
        enc_rc = enc.wait()
        if dec_rc != 0:
            raise RuntimeError(f"ffmpeg decode failed (rc={dec_rc}): {dec_stderr[-300:]}")
        if enc_rc != 0:
            raise RuntimeError(f"ffmpeg encode failed (rc={enc_rc}): {enc_stderr[-300:]}")
    except Exception:
        dec.kill()
        enc.kill()
        raise
    finally:
        for stream in (dec.stdout, dec.stderr, enc.stdin, enc.stderr):
            if stream and not stream.closed:
                try:
                    stream.close()
                except Exception:
                    pass


def _iter_frames(input_dir: str) -> list[Path]:
    supported = {".jpg", ".jpeg", ".png", ".webp"}
    return sorted(
        path for path in Path(input_dir).iterdir()
        if path.is_file() and path.suffix.lower() in supported
    )


def enhance_frames(input_dir: str, output_dir: str, model_path: str, tile: int) -> None:
    """Directory-based fallback mode for pre-extracted image frames."""
    frames = _iter_frames(input_dir)
    if not frames:
        raise RuntimeError(f"No supported frames found in {input_dir}")

    os.makedirs(output_dir, exist_ok=True)
    device = _select_device()
    model = _load_model(model_path, device)

    for frame_path in frames:
        image = cv2.imread(str(frame_path), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"Could not read frame: {frame_path}")
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        out_rgb = _infer_batch_with_fallback(model, [rgb], device, tile)[0]
        out_bgr = cv2.cvtColor(out_rgb, cv2.COLOR_RGB2BGR)
        output_path = Path(output_dir) / f"{frame_path.stem}.png"
        if not cv2.imwrite(str(output_path), out_bgr):
            raise RuntimeError(f"Could not write enhanced frame: {output_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pipe", action="store_true")
    parser.add_argument("--input")
    parser.add_argument("--output")
    parser.add_argument("--model", required=True)
    parser.add_argument("--tile", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--width", type=int, default=0)
    parser.add_argument("--height", type=int, default=0)
    parser.add_argument("--fps", type=float, default=30.0)
    parser.add_argument("--target-height", type=int, default=720)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    args = parser.parse_args()

    if args.pipe:
        if not args.input or not args.output or args.width <= 0 or args.height <= 0:
            raise SystemExit("--pipe requires --input, --output, --width, and --height")
        enhance_pipe(
            input_video=args.input,
            output_video=args.output,
            width=args.width,
            height=args.height,
            fps=args.fps,
            target_height=args.target_height,
            model_path=args.model,
            ffmpeg_exe=args.ffmpeg,
            batch_size=max(1, args.batch_size),
            tile=args.tile,
        )
    else:
        if not args.input or not args.output:
            raise SystemExit("--input and --output are required")
        enhance_frames(args.input, args.output, args.model, args.tile)


if __name__ == "__main__":
    main()
