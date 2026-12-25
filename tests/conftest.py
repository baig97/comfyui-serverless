"""Shared test helpers and fixtures for ComfyUI Remote."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image
from PIL.PngImagePlugin import PngInfo


def make_png_bytes(
    width: int = 32,
    height: int = 32,
    color: tuple[int, int, int, int] = (255, 0, 128, 255),
    metadata: dict[str, str] | None = None,
) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = BytesIO()
    pnginfo = None
    if metadata:
        pnginfo = PngInfo()
        for k, v in metadata.items():
            pnginfo.add_text(k, v)
    img.save(buf, format="PNG", pnginfo=pnginfo)
    return buf.getvalue()


def seed_sample_volume(volume_root: Path) -> None:
    """Populate a mock RunPod Network Volume with realistic model directories."""
    files = {
        "models/checkpoints/sdxl/juggernaut_v9.safetensors": b"fake-ckpt-1",
        "models/checkpoints/flux1-dev.safetensors": b"fake-ckpt-2",
        "models/checkpoints/readme.txt": b"ignored non-model file",
        "models/loras/detail_tweaker.safetensors": b"fake-lora",
        "models/vae/sdxl_vae.safetensors": b"fake-vae",
        "models/unet/flux_unet.gguf": b"fake-unet",
        "models/clip/t5xxl_fp8.safetensors": b"fake-clip",
        "models/embeddings/bad_hands.pt": b"fake-emb",
        "models/controlnet/canny_v2.safetensors": b"fake-cn",
        "models/upscale_models/4x-UltraSharp.pth": b"fake-up",
    }
    for rel, data in files.items():
        p = volume_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
