"""Tests for MediaManager: /upload/image, /upload/mask, /view, S3 sync, and XSS guards."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import aiohttp
from aiohttp import web
from PIL import Image

from comfyui_remote.config import RemoteConfig, ServerConfig, VolumeS3Config
from comfyui_remote.media import MediaManager
from comfyui_remote.storage import LocalVolumeStorage
from tests.conftest import make_png_bytes


def _build_media_app(tmp_path: Path) -> tuple[web.Application, LocalVolumeStorage, RemoteConfig]:
    vol_dir = tmp_path / "volume"
    cfg = RemoteConfig(
        volume=VolumeS3Config(local_volume_root=str(vol_dir)),
        server=ServerConfig(data_dir=tmp_path / "data"),
    )
    cfg.server.ensure_directories()
    storage = LocalVolumeStorage(vol_dir)
    media = MediaManager(cfg, storage)

    async def _up_img(req: web.Request) -> web.Response:
        return await media.handle_upload_image(req, mask_mode=False)

    async def _up_mask(req: web.Request) -> web.Response:
        return await media.handle_upload_image(req, mask_mode=True)

    app = web.Application()
    app.router.add_post("/upload/image", _up_img)
    app.router.add_post("/upload/mask", _up_mask)
    app.router.add_get("/view", media.handle_view)
    return app, storage, cfg


async def test_upload_image_dedup_numbering_and_s3_sync(aiohttp_client, tmp_path: Path) -> None:
    app, storage, cfg = _build_media_app(tmp_path)
    client = await aiohttp_client(app)

    png1 = make_png_bytes(color=(10, 20, 30, 255))
    png2 = make_png_bytes(color=(200, 100, 50, 255))

    # First upload
    form = aiohttp.FormData()
    form.add_field("image", png1, filename="photo.png", content_type="image/png")
    resp = await client.post("/upload/image", data=form)
    assert resp.status == 200
    assert await resp.json() == {"name": "photo.png", "subfolder": "", "type": "input"}
    assert await storage.get_bytes("input/photo.png") == png1

    # Uploading exact same bytes deduplicates to same filename
    form2 = aiohttp.FormData()
    form2.add_field("image", png1, filename="photo.png", content_type="image/png")
    resp2 = await client.post("/upload/image", data=form2)
    assert await resp2.json() == {"name": "photo.png", "subfolder": "", "type": "input"}

    # Uploading different bytes with same name auto-numbers to 'photo (1).png'
    form3 = aiohttp.FormData()
    form3.add_field("image", png2, filename="photo.png", content_type="image/png")
    resp3 = await client.post("/upload/image", data=form3)
    assert await resp3.json() == {"name": "photo (1).png", "subfolder": "", "type": "input"}
    assert await storage.get_bytes("input/photo (1).png") == png2


async def test_upload_mask_merges_alpha_from_volume(aiohttp_client, tmp_path: Path) -> None:
    app, storage, _ = _build_media_app(tmp_path)
    client = await aiohttp_client(app)

    # Original lives ONLY on remote volume (not cached locally yet)
    orig = make_png_bytes(16, 16, color=(100, 150, 200, 255), metadata={"prompt": '{"1": {}}'})
    await storage.put_bytes("output/render.png", orig)

    mask = make_png_bytes(16, 16, color=(0, 0, 0, 64))
    form = aiohttp.FormData()
    form.add_field("image", mask, filename="masked.png", content_type="image/png")
    form.add_field(
        "original_ref",
        json.dumps({"filename": "render.png", "type": "output", "subfolder": ""}),
    )
    resp = await client.post("/upload/mask", data=form)
    assert resp.status == 200
    info = await resp.json()
    assert info["name"] == "masked.png"

    merged_bytes = await storage.get_bytes("input/masked.png")
    with Image.open(BytesIO(merged_bytes)) as img:
        assert img.mode == "RGBA"
        assert img.getpixel((0, 0)) == (100, 150, 200, 64)
        assert img.text.get("prompt") == '{"1": {}}'


async def test_view_s3_cache_miss_preview_channels_and_xss(aiohttp_client, tmp_path: Path) -> None:
    app, storage, _ = _build_media_app(tmp_path)
    client = await aiohttp_client(app)

    # Seed image only on remote volume
    out_png = make_png_bytes(24, 24, color=(20, 40, 60, 128))
    await storage.put_bytes("output/gen_0001.png", out_png)

    # Fetch pulls from volume automatically
    resp = await client.get("/view?filename=gen_0001.png&type=output")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/png"
    assert await resp.read() == out_png

    # WebP preview conversion
    resp = await client.get("/view?filename=gen_0001.png&type=output&preview=webp;80")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/webp"

    # RGB & alpha channel extraction
    resp_rgb = await client.get("/view?filename=gen_0001.png&type=output&channel=rgb")
    assert resp_rgb.status == 200
    with Image.open(BytesIO(await resp_rgb.read())) as rgb_img:
        assert rgb_img.mode == "RGB"

    resp_a = await client.get("/view?filename=gen_0001.png&type=output&channel=a")
    assert resp_a.status == 200
    with Image.open(BytesIO(await resp_a.read())) as a_img:
        assert a_img.getpixel((0, 0))[3] == 128

    # blake3 hash returns 404 (assets disabled)
    resp_b3 = await client.get("/view?filename=blake3:abcdef1234")
    assert resp_b3.status == 404

    # Dangerous SVG forced to attachment on document navigation, allowed on Sec-Fetch-Dest: image
    await storage.put_bytes("output/icon.svg", b"<svg></svg>")
    resp_svg_doc = await client.get("/view?filename=icon.svg&type=output")
    assert resp_svg_doc.status == 200
    assert resp_svg_doc.headers["Content-Type"] == "application/octet-stream"
    assert "attachment" in resp_svg_doc.headers["Content-Disposition"]

    resp_svg_img = await client.get(
        "/view?filename=icon.svg&type=output", headers={"Sec-Fetch-Dest": "image"}
    )
    assert resp_svg_img.status == 200
    assert resp_svg_img.headers["Content-Type"] == "image/svg+xml"
    assert "attachment" not in resp_svg_img.headers["Content-Disposition"]

    # Path traversal blocked
    resp_bad = await client.get("/view?filename=../../etc/passwd&type=output")
    assert resp_bad.status == 400
