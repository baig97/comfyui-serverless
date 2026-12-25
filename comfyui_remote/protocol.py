"""Shared ComfyUI WebSocket & RunPod Serverless streaming protocol helpers."""

from __future__ import annotations

import base64
import json
import struct
from enum import IntEnum
from typing import Any


class BinaryEventTypes(IntEnum):
    PREVIEW_IMAGE = 1
    UNENCODED_PREVIEW_IMAGE = 2
    TEXT = 3
    PREVIEW_IMAGE_WITH_METADATA = 4


class PreviewImageFormat(IntEnum):
    JPEG = 1
    PNG = 2


# RunPod stream chunks are capped at 1 MB; keep encoded preview frames well below.
MAX_STREAM_PREVIEW_BYTES = 512 * 1024


def encode_binary_preview(image_bytes: bytes, image_type: str = "JPEG") -> bytes:
    """Encode a legacy ComfyUI PREVIEW_IMAGE binary WebSocket frame."""
    fmt = PreviewImageFormat.PNG if image_type.upper() == "PNG" else PreviewImageFormat.JPEG
    return struct.pack(">II", int(BinaryEventTypes.PREVIEW_IMAGE), int(fmt)) + image_bytes


def encode_binary_preview_with_metadata(
    image_bytes: bytes,
    metadata: dict[str, Any] | None = None,
    image_type: str = "JPEG",
) -> bytes:
    """Encode a ComfyUI PREVIEW_IMAGE_WITH_METADATA binary WebSocket frame."""
    meta = dict(metadata or {})
    meta.setdefault(
        "image_type",
        "image/png" if image_type.upper() == "PNG" else "image/jpeg",
    )
    meta_bytes = json.dumps(meta).encode("utf-8")
    header = struct.pack(
        ">II",
        int(BinaryEventTypes.PREVIEW_IMAGE_WITH_METADATA),
        len(meta_bytes),
    )
    return header + meta_bytes + image_bytes


def decode_comfy_binary_frame(payload: bytes) -> dict[str, Any] | None:
    """Decode a raw binary WebSocket message from ComfyUI into a stream-safe dict."""
    if len(payload) < 8:
        return None
    event_type = struct.unpack(">I", payload[:4])[0]
    if event_type == BinaryEventTypes.PREVIEW_IMAGE:
        fmt_code = struct.unpack(">I", payload[4:8])[0]
        img_bytes = payload[8:]
        if len(img_bytes) > MAX_STREAM_PREVIEW_BYTES:
            return None
        img_type = "PNG" if fmt_code == PreviewImageFormat.PNG else "JPEG"
        return {
            "kind": "preview",
            "image_type": img_type,
            "image_b64": base64.b64encode(img_bytes).decode("ascii"),
            "metadata": None,
        }
    if event_type == BinaryEventTypes.PREVIEW_IMAGE_WITH_METADATA:
        meta_len = struct.unpack(">I", payload[4:8])[0]
        if len(payload) < 8 + meta_len:
            return None
        meta_raw = payload[8 : 8 + meta_len]
        img_bytes = payload[8 + meta_len :]
        if len(img_bytes) > MAX_STREAM_PREVIEW_BYTES:
            return None
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
        except Exception:
            meta = {}
        mime = str(meta.get("image_type", "image/jpeg")).lower()
        img_type = "PNG" if "png" in mime else "JPEG"
        return {
            "kind": "preview",
            "image_type": img_type,
            "image_b64": base64.b64encode(img_bytes).decode("ascii"),
            "metadata": meta,
        }
    return None
