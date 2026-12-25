"""Media upload, mask composition, and /view serving with Network Volume S3 sync."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
from io import BytesIO
from pathlib import Path
from typing import Any

from aiohttp import web
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from comfyui_remote.config import RemoteConfig
from comfyui_remote.storage import StorageBackend, StorageObjectNotFoundError

logger = logging.getLogger(__name__)

# Matches ComfyUI's folder_paths.py XSS guards
DANGEROUS_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "text/html",
        "text/html-sandboxed",
        "application/xhtml+xml",
        "text/javascript",
        "application/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "text/css",
        "image/svg+xml",
        "application/xml",
        "text/xml",
        "message/rfc822",
    }
)


def is_dangerous_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    normalized = content_type.split(";", 1)[0].strip().lower()
    if normalized in DANGEROUS_CONTENT_TYPES:
        return True
    return normalized.endswith("+xml") or normalized.endswith("/xml")


def renders_safely_as_image(content_type: str | None, sec_fetch_dest: str | None) -> bool:
    if sec_fetch_dest != "image":
        return False
    return (content_type or "").split(";", 1)[0].strip().lower() == "image/svg+xml"


def is_within_directory(directory: Path, target: Path) -> bool:
    try:
        dir_real = os.path.realpath(directory)
        tgt_real = os.path.realpath(target)
        return os.path.commonpath((dir_real, tgt_real)) == dir_real
    except ValueError:
        return False


def parse_annotated_filepath(name: str) -> tuple[str, str | None]:
    """Parse ComfyUI's `'file.png [output]'` annotation convention."""
    if name.endswith(" [output]"):
        return name[:-9], "output"
    if name.endswith(" [input]"):
        return name[:-8], "input"
    if name.endswith(" [temp]"):
        return name[:-7], "temp"
    return name, None


class MediaManager:
    """Handles /upload/image, /upload/mask, and /view with local cache + S3 volume sync."""

    def __init__(
        self,
        config: RemoteConfig,
        storage: StorageBackend,
        on_input_changed: Any = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self._on_input_changed = on_input_changed

    def get_local_dir(self, dir_type: str | None) -> tuple[Path, str] | None:
        resolved = dir_type or "input"
        if resolved == "input":
            return self.config.server.input_dir, "input"
        if resolved == "output":
            return self.config.server.output_dir, "output"
        if resolved == "temp":
            return self.config.server.temp_dir, "temp"
        return None

    def get_volume_prefix(self, dir_type: str) -> str | None:
        if dir_type == "input":
            return self.config.volume.input_prefix
        if dir_type == "output":
            return self.config.volume.output_prefix
        return None

    def volume_key_for(self, dir_type: str, filename: str, subfolder: str = "") -> str | None:
        prefix = self.get_volume_prefix(dir_type)
        if prefix is None:
            return None
        parts = [p for p in (prefix, subfolder.strip("/"), filename.lstrip("/")) if p]
        return "/".join(parts)

    @staticmethod
    def _sha256_bytes(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _same_file_hash(filepath: Path, content: bytes) -> bool:
        if not filepath.is_file():
            return False
        try:
            existing = filepath.read_bytes()
        except OSError:
            return False
        return hashlib.sha256(existing).hexdigest() == hashlib.sha256(content).hexdigest()

    def _safe_resolve_file(
        self, dir_type: str, filename: str, subfolder: str = ""
    ) -> Path | None:
        dir_info = self.get_local_dir(dir_type)
        if dir_info is None:
            return None
        base_dir, _ = dir_info
        if not filename or filename.startswith("/") or ".." in Path(filename).parts:
            return None
        sub = subfolder.strip() if subfolder else ""
        if sub and (sub.startswith("/") or ".." in Path(sub).parts):
            return None
        target_dir = (base_dir / sub).resolve() if sub else base_dir.resolve()
        if not is_within_directory(base_dir, target_dir):
            return None
        target = (target_dir / os.path.basename(filename)).resolve()
        if not is_within_directory(base_dir, target):
            return None
        return target

    async def ensure_local_file(
        self, dir_type: str, filename: str, subfolder: str = ""
    ) -> Path | None:
        """Return local file path, pulling from Network Volume S3 on cache miss."""
        local_path = self._safe_resolve_file(dir_type, filename, subfolder)
        if local_path is None:
            return None
        if local_path.is_file():
            return local_path

        if not self.storage.configured:
            return None

        vol_key = self.volume_key_for(dir_type, os.path.basename(filename), subfolder)
        if not vol_key:
            return None

        try:
            await self.storage.download_file(vol_key, local_path)
            return local_path if local_path.is_file() else None
        except StorageObjectNotFoundError:
            return None
        except Exception as exc:
            logger.warning("Failed fetching %s from storage: %s", vol_key, exc)
            return None

    async def sync_outputs_from_volume(self, outputs: dict[str, Any]) -> int:
        """Download any generated output files referenced in a prompt's UI outputs."""
        if not self.storage.configured or not isinstance(outputs, dict):
            return 0

        tasks: list[tuple[str, str, str]] = []
        for node_out in outputs.values():
            if not isinstance(node_out, dict):
                continue
            for items in node_out.values():
                if not isinstance(items, list):
                    continue
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    fname = entry.get("filename")
                    ftype = entry.get("type", "output")
                    sub = entry.get("subfolder", "") or ""
                    if fname and ftype in ("output", "input"):
                        tasks.append((ftype, fname, sub))

        downloaded = 0
        for ftype, fname, sub in tasks:
            local_path = self._safe_resolve_file(ftype, fname, sub)
            if local_path is None or local_path.is_file():
                continue
            vol_key = self.volume_key_for(ftype, os.path.basename(fname), sub)
            if not vol_key:
                continue
            try:
                await self.storage.download_file(vol_key, local_path)
                downloaded += 1
            except Exception as exc:
                logger.warning("Could not pre-download output %s: %s", vol_key, exc)
        return downloaded

    async def handle_upload_image(
        self,
        request: web.Request,
        mask_mode: bool = False,
    ) -> web.Response:
        post = await request.post()
        image_field = post.get("image")
        if not image_field or not hasattr(image_field, "file") or not getattr(image_field, "filename", None):
            return web.Response(status=400, text="Missing image upload")

        upload_type_raw = str(post.get("type") or "input")
        dir_info = self.get_local_dir(upload_type_raw)
        if dir_info is None:
            return web.Response(status=400, text="Invalid upload type")
        upload_dir, upload_type = dir_info

        filename = os.path.basename(str(image_field.filename))
        if not filename or filename.startswith("/") or ".." in filename:
            return web.Response(status=400, text="Invalid filename")

        subfolder = str(post.get("subfolder", "") or "").strip()
        if subfolder and (subfolder.startswith("/") or ".." in Path(subfolder).parts):
            return web.Response(status=400, text="Invalid subfolder")

        target_dir = (upload_dir / subfolder).resolve() if subfolder else upload_dir.resolve()
        if not is_within_directory(upload_dir, target_dir):
            return web.Response(status=400, text="Path traversal rejected")
        target_dir.mkdir(parents=True, exist_ok=True)

        raw_bytes = image_field.file.read()

        if mask_mode:
            raw_bytes_or_err = await self._compose_mask_bytes(post, raw_bytes)
            if isinstance(raw_bytes_or_err, web.Response):
                return raw_bytes_or_err
            final_bytes = raw_bytes_or_err
        else:
            final_bytes = raw_bytes

        overwrite = str(post.get("overwrite", "")).lower() in ("true", "1")
        filepath = target_dir / filename
        stem, ext = os.path.splitext(filename)
        is_duplicate = False

        if not overwrite:
            idx = 1
            while filepath.exists():
                if self._same_file_hash(filepath, final_bytes):
                    is_duplicate = True
                    break
                filename = f"{stem} ({idx}){ext}"
                filepath = target_dir / filename
                idx += 1

        if not is_duplicate:
            await asyncio.to_thread(filepath.write_bytes, final_bytes)

        # Push straight to RunPod Network Volume via S3 API (zero GPU cost)
        if self.storage.configured:
            vol_key = self.volume_key_for(upload_type, filename, subfolder)
            if vol_key:
                mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
                try:
                    await self.storage.put_bytes(vol_key, final_bytes, content_type=mime)
                except Exception as exc:
                    logger.error("Failed uploading %s to RunPod volume: %s", vol_key, exc)
                    return web.json_response(
                        {"error": f"Failed to sync upload to RunPod Network Volume: {exc}"},
                        status=502,
                    )

        if upload_type == "input" and callable(self._on_input_changed):
            self._on_input_changed()

        return web.json_response({"name": filename, "subfolder": subfolder, "type": upload_type})

    async def _compose_mask_bytes(
        self, post: Any, mask_bytes: bytes
    ) -> bytes | web.Response:
        original_ref_raw = post.get("original_ref")
        if not original_ref_raw:
            return web.Response(status=400, text="Missing original_ref")
        try:
            original_ref = json.loads(str(original_ref_raw))
        except json.JSONDecodeError:
            return web.Response(status=400, text="Invalid original_ref JSON")

        orig_name, annotated_type = parse_annotated_filepath(str(original_ref.get("filename", "")))
        if not orig_name or orig_name.startswith("/") or ".." in Path(orig_name).parts:
            return web.Response(status=400, text="Invalid original_ref filename")

        orig_type = annotated_type or str(original_ref.get("type", "output"))
        orig_sub = str(original_ref.get("subfolder", "") or "")
        orig_path = await self.ensure_local_file(orig_type, orig_name, orig_sub)
        if orig_path is None or not orig_path.is_file():
            return web.Response(status=404, text="Original image for mask not found")

        def _merge() -> bytes:
            with Image.open(orig_path) as orig_pil:
                metadata = PngInfo()
                if hasattr(orig_pil, "text") and isinstance(orig_pil.text, dict):
                    for k, v in orig_pil.text.items():
                        metadata.add_text(k, str(v))
                orig_rgba = orig_pil.convert("RGBA")
                with Image.open(BytesIO(mask_bytes)) as mask_pil:
                    mask_rgba = mask_pil.convert("RGBA")
                    if mask_rgba.size != orig_rgba.size:
                        mask_rgba = mask_rgba.resize(orig_rgba.size)
                    orig_rgba.putalpha(mask_rgba.getchannel("A"))
                out = BytesIO()
                orig_rgba.save(out, format="PNG", compress_level=4, pnginfo=metadata)
                return out.getvalue()

        return await asyncio.to_thread(_merge)

    async def handle_view(self, request: web.Request) -> web.StreamResponse:
        filename_raw = request.rel_url.query.get("filename")
        if not filename_raw:
            return web.Response(status=404)

        # Assets are disabled everywhere; blake3 hashes cannot resolve
        if filename_raw.startswith("blake3:"):
            return web.Response(status=404)

        filename, annotated_type = parse_annotated_filepath(filename_raw)
        if not filename or filename.startswith("/") or ".." in Path(filename).parts:
            return web.Response(status=400)

        dir_type = annotated_type or request.rel_url.query.get("type", "output")
        subfolder = request.rel_url.query.get("subfolder", "")
        if subfolder and (subfolder.startswith("/") or ".." in Path(subfolder).parts):
            return web.Response(status=403)

        file_path = await self.ensure_local_file(dir_type, filename, subfolder)
        if file_path is None or not file_path.is_file():
            return web.Response(status=404)

        base_name = os.path.basename(filename)

        # Preview transcoding (webp / jpeg)
        if "preview" in request.rel_url.query:
            preview_info = request.rel_url.query["preview"].split(";")
            image_format = preview_info[0].lower()
            channel_q = request.rel_url.query.get("channel", "")
            if image_format not in ("webp", "jpeg") or "a" in channel_q:
                image_format = "webp"
            quality = int(preview_info[-1]) if preview_info[-1].isdigit() else 90

            def _render_preview() -> bytes:
                with Image.open(file_path) as img:
                    if image_format == "jpeg" or channel_q == "rgb":
                        img = img.convert("RGB")
                    buf = BytesIO()
                    img.save(buf, format=image_format.upper(), quality=quality)
                    return buf.getvalue()

            body = await asyncio.to_thread(_render_preview)
            return web.Response(
                body=body,
                content_type=f"image/{image_format}",
                headers={"Content-Disposition": f'filename="{base_name}"'},
            )

        channel = request.rel_url.query.get("channel", "rgba")
        if channel == "rgb":
            def _render_rgb() -> bytes:
                with Image.open(file_path) as img:
                    if img.mode == "RGBA":
                        r, g, b, _ = img.split()
                        new_img = Image.merge("RGB", (r, g, b))
                    else:
                        new_img = img.convert("RGB")
                    buf = BytesIO()
                    new_img.save(buf, format="PNG")
                    return buf.getvalue()

            body = await asyncio.to_thread(_render_rgb)
            return web.Response(
                body=body,
                content_type="image/png",
                headers={"Content-Disposition": f'filename="{base_name}"'},
            )

        if channel == "a":
            def _render_alpha() -> bytes:
                with Image.open(file_path) as img:
                    if img.mode == "RGBA":
                        _, _, _, a = img.split()
                    else:
                        a = Image.new("L", img.size, 255)
                    alpha_img = Image.new("RGBA", img.size)
                    alpha_img.putalpha(a)
                    buf = BytesIO()
                    alpha_img.save(buf, format="PNG")
                    return buf.getvalue()

            body = await asyncio.to_thread(_render_alpha)
            return web.Response(
                body=body,
                content_type="image/png",
                headers={"Content-Disposition": f'filename="{base_name}"'},
            )

        content_type = mimetypes.guess_type(base_name)[0] or "application/octet-stream"
        safe_name = base_name.replace("\\", "\\\\").replace('"', '\\"')
        disposition = f'filename="{safe_name}"'
        headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
        sec_fetch_dest = request.headers.get("Sec-Fetch-Dest")

        if is_dangerous_content_type(content_type):
            headers["Vary"] = "Sec-Fetch-Dest"
            headers["Cache-Control"] = "no-store"
            if not renders_safely_as_image(content_type, sec_fetch_dest):
                content_type = "application/octet-stream"
                disposition = f'attachment; filename="{safe_name}"'

        headers["Content-Disposition"] = disposition
        headers["Content-Type"] = content_type
        return web.FileResponse(file_path, headers=headers)
