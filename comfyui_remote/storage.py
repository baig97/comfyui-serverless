"""Storage abstraction for RunPod Persistent Network Volumes via S3 API.

Provides:
- `RunPodS3Storage`: Async wrapper over RunPod's S3-compatible Network Volume API
  (`https://s3api-<region>.runpod.io`, bucket = volume ID). Enables listing models,
  uploading input images, downloading outputs, and syncing `_meta` bundles with
  zero GPU worker usage.
- `LocalVolumeStorage`: Filesystem-backed drop-in implementation for local testing
  or directly mounted volumes.
- `NullStorage`: Safe unconfigured fallback so the UI can boot before RunPod
  credentials are supplied.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from comfyui_remote.config import VolumeS3Config

logger = logging.getLogger(__name__)


class StorageError(Exception):
    """Base error for storage operations."""


class StorageNotConfiguredError(StorageError):
    """Raised when storage credentials/volume are not configured."""


class StorageObjectNotFoundError(StorageError):
    """Raised when a requested key does not exist in storage."""


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    last_modified: float


@runtime_checkable
class StorageBackend(Protocol):
    @property
    def configured(self) -> bool: ...

    @property
    def description(self) -> str: ...

    async def list_objects(self, prefix: str = "") -> list[StoredObject]: ...

    async def get_bytes(self, key: str) -> bytes: ...

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None: ...

    async def download_file(self, key: str, dest_path: Path) -> Path: ...

    async def upload_file(self, src_path: Path, key: str, content_type: str | None = None) -> None: ...

    async def exists(self, key: str) -> bool: ...

    async def delete(self, key: str) -> None: ...

    async def health_check(self) -> dict[str, object]: ...


def normalize_key(key: str) -> str:
    """Normalize a storage object key to clean forward-slash relative path."""
    cleaned = key.replace("\\", "/").lstrip("/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal not allowed in storage key: {key!r}")
    return "/".join(parts)


class RunPodS3Storage:
    """Async storage backend using RunPod's S3-compatible Network Volume API."""

    def __init__(self, config: VolumeS3Config, s3_client: object | None = None) -> None:
        self._config = config
        self._bucket = config.volume_id
        self._endpoint_url = config.endpoint_url
        if s3_client is not None:
            self._client = s3_client
        else:
            boto_cfg = BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=15,
                read_timeout=120,
            )
            self._client = boto3.client(
                "s3",
                endpoint_url=config.endpoint_url,
                aws_access_key_id=config.access_key,
                aws_secret_access_key=config.secret_key,
                region_name=config.region or "us-east-1",
                config=boto_cfg,
            )

    @property
    def configured(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return f"RunPod S3 ({self._endpoint_url}/{self._bucket})"

    def _list_objects_sync(self, prefix: str) -> list[StoredObject]:
        norm_prefix = normalize_key(prefix)
        if norm_prefix and not norm_prefix.endswith("/"):
            norm_prefix_query = norm_prefix
        else:
            norm_prefix_query = norm_prefix

        objects: list[StoredObject] = []
        continuation: str | None = None
        while True:
            kwargs: dict[str, object] = {"Bucket": self._bucket}
            if norm_prefix_query:
                kwargs["Prefix"] = norm_prefix_query
            if continuation:
                kwargs["ContinuationToken"] = continuation

            resp = self._client.list_objects_v2(**kwargs)
            for item in resp.get("Contents", []) or []:
                key = item.get("Key", "")
                if not key or key.endswith("/"):
                    continue
                lm = item.get("LastModified")
                lm_ts = lm.timestamp() if hasattr(lm, "timestamp") else float(lm or 0.0)
                objects.append(
                    StoredObject(
                        key=key.lstrip("/"),
                        size=int(item.get("Size", 0)),
                        last_modified=lm_ts,
                    )
                )
            if not resp.get("IsTruncated"):
                break
            continuation = resp.get("NextContinuationToken")
            if not continuation:
                break
        return objects

    async def list_objects(self, prefix: str = "") -> list[StoredObject]:
        try:
            return await asyncio.to_thread(self._list_objects_sync, prefix)
        except ClientError as exc:
            raise StorageError(f"S3 list_objects failed for prefix '{prefix}': {exc}") from exc

    def _get_bytes_sync(self, key: str) -> bytes:
        norm = normalize_key(key)
        try:
            resp = self._client.get_object(Bucket=self._bucket, Key=norm)
            body = resp["Body"]
            return body.read()
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise StorageObjectNotFoundError(f"Object not found: {norm}") from exc
            raise StorageError(f"S3 get_object failed for '{norm}': {exc}") from exc

    async def get_bytes(self, key: str) -> bytes:
        return await asyncio.to_thread(self._get_bytes_sync, key)

    def _put_bytes_sync(self, key: str, data: bytes, content_type: str | None) -> None:
        norm = normalize_key(key)
        kwargs: dict[str, object] = {"Bucket": self._bucket, "Key": norm, "Body": data}
        if content_type:
            kwargs["ContentType"] = content_type
        try:
            self._client.put_object(**kwargs)
        except ClientError as exc:
            raise StorageError(f"S3 put_object failed for '{norm}': {exc}") from exc

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        await asyncio.to_thread(self._put_bytes_sync, key, data, content_type)

    def _download_file_sync(self, key: str, dest_path: Path) -> Path:
        norm = normalize_key(key)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(dest_path.parent), prefix=".dl_")
        os.close(fd)
        try:
            self._client.download_file(self._bucket, norm, tmp)
            shutil.move(tmp, str(dest_path))
            return dest_path
        except ClientError as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                raise StorageObjectNotFoundError(f"Object not found: {norm}") from exc
            raise StorageError(f"S3 download_file failed for '{norm}': {exc}") from exc
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    async def download_file(self, key: str, dest_path: Path) -> Path:
        return await asyncio.to_thread(self._download_file_sync, key, dest_path)

    def _upload_file_sync(self, src_path: Path, key: str, content_type: str | None) -> None:
        norm = normalize_key(key)
        extra_args = {"ContentType": content_type} if content_type else None
        try:
            if extra_args:
                self._client.upload_file(str(src_path), self._bucket, norm, ExtraArgs=extra_args)
            else:
                self._client.upload_file(str(src_path), self._bucket, norm)
        except ClientError as exc:
            raise StorageError(f"S3 upload_file failed for '{norm}': {exc}") from exc

    async def upload_file(self, src_path: Path, key: str, content_type: str | None = None) -> None:
        await asyncio.to_thread(self._upload_file_sync, src_path, key, content_type)

    def _exists_sync(self, key: str) -> bool:
        norm = normalize_key(key)
        try:
            self._client.head_object(Bucket=self._bucket, Key=norm)
            return True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                return False
            raise StorageError(f"S3 head_object failed for '{norm}': {exc}") from exc

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._exists_sync, key)

    def _delete_sync(self, key: str) -> None:
        norm = normalize_key(key)
        try:
            self._client.delete_object(Bucket=self._bucket, Key=norm)
        except ClientError as exc:
            raise StorageError(f"S3 delete_object failed for '{norm}': {exc}") from exc

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._delete_sync, key)

    async def health_check(self) -> dict[str, object]:
        try:
            objs = await asyncio.to_thread(
                lambda: self._client.list_objects_v2(Bucket=self._bucket, MaxKeys=1)
            )
            return {
                "ok": True,
                "backend": "runpod_s3",
                "endpoint_url": self._endpoint_url,
                "volume_id": self._bucket,
                "sample_count": len(objs.get("Contents", []) or []),
            }
        except Exception as exc:
            return {
                "ok": False,
                "backend": "runpod_s3",
                "endpoint_url": self._endpoint_url,
                "volume_id": self._bucket,
                "error": str(exc),
            }


class LocalVolumeStorage:
    """Local filesystem storage backend matching the exact Network Volume layout."""

    def __init__(self, root_dir: str | Path) -> None:
        self.root = Path(root_dir).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def configured(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return f"Local volume ({self.root})"

    def _resolve(self, key: str) -> Path:
        norm = normalize_key(key)
        target = (self.root / norm).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError(f"Path traversal outside volume root: {key!r}")
        return target

    async def list_objects(self, prefix: str = "") -> list[StoredObject]:
        norm_prefix = normalize_key(prefix)
        base = self._resolve(norm_prefix) if norm_prefix else self.root

        def _scan() -> list[StoredObject]:
            results: list[StoredObject] = []
            if not base.exists():
                return results
            if base.is_file():
                st = base.stat()
                rel = base.relative_to(self.root).as_posix()
                return [StoredObject(key=rel, size=st.st_size, last_modified=st.st_mtime)]
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fname in filenames:
                    if fname.startswith("."):
                        continue
                    full = Path(dirpath) / fname
                    try:
                        st = full.stat()
                    except OSError:
                        continue
                    rel = full.relative_to(self.root).as_posix()
                    results.append(StoredObject(key=rel, size=st.st_size, last_modified=st.st_mtime))
            results.sort(key=lambda o: o.key)
            return results

        return await asyncio.to_thread(_scan)

    async def get_bytes(self, key: str) -> bytes:
        path = self._resolve(key)
        if not path.is_file():
            raise StorageObjectNotFoundError(f"Object not found: {key}")
        return await asyncio.to_thread(path.read_bytes)

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        path = self._resolve(key)

        def _write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".put_")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

        await asyncio.to_thread(_write)

    async def download_file(self, key: str, dest_path: Path) -> Path:
        src = self._resolve(key)
        if not src.is_file():
            raise StorageObjectNotFoundError(f"Object not found: {key}")

        def _copy() -> Path:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(dest_path.parent), prefix=".dl_")
            os.close(fd)
            try:
                shutil.copy2(src, tmp)
                os.replace(tmp, dest_path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return dest_path

        return await asyncio.to_thread(_copy)

    async def upload_file(self, src_path: Path, key: str, content_type: str | None = None) -> None:
        dest = self._resolve(key)

        def _copy() -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".up_")
            os.close(fd)
            try:
                shutil.copy2(src_path, tmp)
                os.replace(tmp, dest)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

        await asyncio.to_thread(_copy)

    async def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    async def delete(self, key: str) -> None:
        path = self._resolve(key)
        if path.is_file():
            await asyncio.to_thread(path.unlink)

    async def health_check(self) -> dict[str, object]:
        return {
            "ok": self.root.is_dir(),
            "backend": "local_volume",
            "root": str(self.root),
        }


class NullStorage:
    """Fallback storage used when neither S3 nor a local volume is configured."""

    @property
    def configured(self) -> bool:
        return False

    @property
    def description(self) -> str:
        return "Unconfigured"

    async def list_objects(self, prefix: str = "") -> list[StoredObject]:
        return []

    async def get_bytes(self, key: str) -> bytes:
        raise StorageNotConfiguredError("RunPod Network Volume S3 storage is not configured.")

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        raise StorageNotConfiguredError("RunPod Network Volume S3 storage is not configured.")

    async def download_file(self, key: str, dest_path: Path) -> Path:
        raise StorageNotConfiguredError("RunPod Network Volume S3 storage is not configured.")

    async def upload_file(self, src_path: Path, key: str, content_type: str | None = None) -> None:
        raise StorageNotConfiguredError("RunPod Network Volume S3 storage is not configured.")

    async def exists(self, key: str) -> bool:
        return False

    async def delete(self, key: str) -> None:
        return None

    async def health_check(self) -> dict[str, object]:
        return {"ok": False, "backend": "none", "error": "Volume S3 credentials not configured"}


def create_storage_backend(config: VolumeS3Config) -> StorageBackend:
    if config.local_volume_root:
        return LocalVolumeStorage(config.local_volume_root)
    if config.is_s3_configured:
        return RunPodS3Storage(config)
    return NullStorage()
