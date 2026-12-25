"""Tests for RunPodS3Storage, LocalVolumeStorage, and NullStorage."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from comfyui_remote.config import VolumeS3Config
from comfyui_remote.storage import (
    LocalVolumeStorage,
    NullStorage,
    RunPodS3Storage,
    StorageNotConfiguredError,
    StorageObjectNotFoundError,
    create_storage_backend,
    normalize_key,
)


def test_normalize_key_blocks_traversal() -> None:
    assert normalize_key("/models//checkpoints/a.safetensors") == "models/checkpoints/a.safetensors"
    with pytest.raises(ValueError):
        normalize_key("../secret.txt")
    with pytest.raises(ValueError):
        normalize_key("models/../../etc/passwd")


async def test_local_volume_storage_crud(tmp_path: Path) -> None:
    store = LocalVolumeStorage(tmp_path / "vol")
    assert store.configured is True

    await store.put_bytes("models/loras/test.safetensors", b"weights-123")
    assert await store.exists("models/loras/test.safetensors") is True
    assert await store.get_bytes("models/loras/test.safetensors") == b"weights-123"

    objs = await store.list_objects("models")
    assert [o.key for o in objs] == ["models/loras/test.safetensors"]
    assert objs[0].size == 11

    dl_target = tmp_path / "downloaded.safetensors"
    await store.download_file("models/loras/test.safetensors", dl_target)
    assert dl_target.read_bytes() == b"weights-123"

    src_upload = tmp_path / "upload.png"
    src_upload.write_bytes(b"pngdata")
    await store.upload_file(src_upload, "input/photo.png")
    assert await store.get_bytes("input/photo.png") == b"pngdata"

    await store.delete("input/photo.png")
    assert await store.exists("input/photo.png") is False
    with pytest.raises(StorageObjectNotFoundError):
        await store.get_bytes("input/photo.png")

    health = await store.health_check()
    assert health["ok"] is True


class FakeBotoS3Client:
    """Minimal in-memory boto3 S3 mock supporting pagination and 404 ClientErrors."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.page_size = 2

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None, MaxKeys: int = 1000) -> dict[str, Any]:
        matching = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken else 0
        limit = min(MaxKeys, self.page_size)
        page = matching[start : start + limit]
        now = datetime.now(tz=timezone.utc)
        resp: dict[str, Any] = {
            "Contents": [
                {"Key": k, "Size": len(self.objects[k]), "LastModified": now} for k in page
            ],
            "IsTruncated": (start + limit) < len(matching),
        }
        if resp["IsTruncated"]:
            resp["NextContinuationToken"] = str(start + limit)
        return resp

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Not found"}}, "GetObject")
        return {"Body": BytesIO(self.objects[Key])}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> None:
        self.objects[Key] = Body

    def download_file(self, Bucket: str, Key: str, Filename: str) -> None:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not found"}}, "DownloadFile")
        Path(Filename).write_bytes(self.objects[Key])

    def upload_file(self, Filename: str, Bucket: str, Key: str, **kwargs: Any) -> None:
        self.objects[Key] = Path(Filename).read_bytes()

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not found"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.objects.pop(Key, None)


async def test_runpod_s3_storage_pagination_and_errors(tmp_path: Path) -> None:
    fake_boto = FakeBotoS3Client()
    cfg = VolumeS3Config(
        access_key="user_abc",
        secret_key="rps_xyz",
        volume_id="vol-123",
        region="eu-ro-1",
    )
    store = RunPodS3Storage(cfg, s3_client=fake_boto)

    # Write 5 items to force multi-page list_objects_v2 pagination (page_size=2)
    for i in range(5):
        await store.put_bytes(f"models/loras/lora_{i}.safetensors", f"data-{i}".encode())

    objs = await store.list_objects("models/loras")
    assert len(objs) == 5
    assert [o.key for o in objs] == [f"models/loras/lora_{i}.safetensors" for i in range(5)]

    assert await store.exists("models/loras/lora_0.safetensors") is True
    assert await store.exists("models/loras/missing.safetensors") is False
    assert await store.get_bytes("models/loras/lora_2.safetensors") == b"data-2"

    dl_path = tmp_path / "lora_2.safetensors"
    await store.download_file("models/loras/lora_2.safetensors", dl_path)
    assert dl_path.read_bytes() == b"data-2"

    with pytest.raises(StorageObjectNotFoundError):
        await store.get_bytes("models/loras/missing.safetensors")

    with pytest.raises(StorageObjectNotFoundError):
        await store.download_file("models/loras/missing.safetensors", tmp_path / "nope.bin")

    await store.delete("models/loras/lora_0.safetensors")
    assert await store.exists("models/loras/lora_0.safetensors") is False

    health = await store.health_check()
    assert health["ok"] is True
    assert health["volume_id"] == "vol-123"


async def test_null_storage_factory() -> None:
    cfg = VolumeS3Config()
    store = create_storage_backend(cfg)
    assert isinstance(store, NullStorage)
    assert store.configured is False
    assert await store.list_objects("models") == []
    with pytest.raises(StorageNotConfiguredError):
        await store.put_bytes("input/a.png", b"x")
