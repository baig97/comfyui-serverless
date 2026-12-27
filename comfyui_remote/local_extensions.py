"""Local development extension discovery, deterministic zip packaging, and RunPod sync.

Allows users to place in-development ComfyUI custom node packs in a local folder
(default: `./local_extensions`). Each pack is packaged into a deterministic `.zip`
and fingerprinted via SHA-256:
- Same files -> identical zip bytes -> identical SHA-256 hash.
- Comparing that hash against `.comfyui_remote_pack.json` (synced into
  `_meta/installed_nodes.json` at $0 GPU) cleanly detects missing, updated,
  override, and up-to-date packs.
- Installing uploads that exact zip via RunPod S3 (`runtime/_uploads/...`) and
  reuses `LocalNodeManager` + `worker/handler.py` `manage_nodes(action="install")`
  for standard ComfyUI installation (`requirements.txt`, `install.py`, hot-restart,
  and `_meta/` + `web/` JS sync).
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from comfyui_remote.config import RemoteConfig
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.node_manager import LocalNodeManager
from comfyui_remote.storage import StorageBackend

logger = logging.getLogger(__name__)

IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".idea",
        ".vscode",
    }
)
IGNORED_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        ".comfyui_remote_pack.json",
        ".pack_meta.json",
    }
)
IGNORED_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})

FIXED_ZIP_DATE_TIME: tuple[int, int, int, int, int, int] = (1980, 1, 1, 0, 0, 0)
FIXED_UNIX_MODE: int = 0o644 << 16
UPLOAD_PREFIX: str = "runtime/_uploads"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_dirname(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name.strip()).strip("._-")
    return cleaned or "custom_extension"


def _is_within_root(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _read_pack_pyproject(pack_path: Path) -> tuple[str | None, str | None]:
    pyproject = pack_path / "pyproject.toml"
    if not pyproject.is_file():
        return None, None
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("Could not parse %s: %s", pyproject, exc)
        return None, None
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    name = project.get("name")
    version = project.get("version")
    return (
        str(name).strip() if name else None,
        str(version).strip() if version else None,
    )


def build_deterministic_zip(pack_path: Path) -> tuple[bytes, str, int]:
    """Package `pack_path` into a deterministic deflated zip and return `(bytes, sha256, file_count)`.

    Ignores dev artifacts (`.git`, `__pycache__`, `.venv`, `node_modules`, `*.pyc`,
    `.DS_Store`, sidecar metadata) and rejects symlinks escaping `pack_path`.
    """
    if not pack_path.is_dir():
        raise FileNotFoundError(f"Extension directory not found: {pack_path}")

    root_resolved = pack_path.resolve()
    rel_files: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        # Prune ignored directories deterministically
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in IGNORED_DIR_NAMES and not d.endswith(".egg-info")
        )
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname in IGNORED_FILE_NAMES:
                continue
            if any(fname.endswith(suf) for suf in IGNORED_SUFFIXES):
                continue
            full = base / fname
            if full.is_symlink():
                target = full.resolve()
                if not _is_within_root(root_resolved, target):
                    raise ValueError(
                        f"Symlink escapes extension root '{pack_path.name}': {full.name}"
                    )
                if not target.is_file():
                    continue
            elif not full.is_file():
                continue

            rel_posix = full.relative_to(root_resolved).as_posix()
            rel_files.append((rel_posix, full))

    rel_files.sort(key=lambda item: item[0])

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel_posix, full_path in rel_files:
            info = zipfile.ZipInfo(filename=rel_posix, date_time=FIXED_ZIP_DATE_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix
            info.external_attr = FIXED_UNIX_MODE
            zf.writestr(info, full_path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)

    zip_bytes = buf.getvalue()
    sha256_hex = hashlib.sha256(zip_bytes).hexdigest()
    return zip_bytes, sha256_hex, len(rel_files)


@dataclass
class LocalExtensionPack:
    dir_name: str
    pack_id: str
    path: Path
    version: str
    has_requirements: bool
    has_install_py: bool
    has_web: bool
    file_count: int
    zip_size: int
    content_hash: str


def inspect_local_extension(pack_path: Path) -> LocalExtensionPack:
    """Inspect a single local ComfyUI custom-node folder and compute its deterministic zip hash."""
    resolved = pack_path.resolve()
    dir_name = _safe_dirname(resolved.name)
    pyproj_name, pyproj_ver = _read_pack_pyproject(resolved)
    pack_id = pyproj_name or dir_name
    version = pyproj_ver or "dev"
    zip_bytes, content_hash, file_count = build_deterministic_zip(resolved)
    return LocalExtensionPack(
        dir_name=dir_name,
        pack_id=pack_id,
        path=resolved,
        version=version,
        has_requirements=(resolved / "requirements.txt").is_file(),
        has_install_py=(resolved / "install.py").is_file(),
        has_web=(resolved / "web").is_dir(),
        file_count=file_count,
        zip_size=len(zip_bytes),
        content_hash=content_hash,
    )


def discover_local_extensions(dirs: list[Path]) -> list[LocalExtensionPack]:
    """Scan configured directories for valid ComfyUI custom-node packs."""
    seen: set[str] = set()
    packs: list[LocalExtensionPack] = []

    for base in dirs:
        base_resolved = base.expanduser().resolve()
        if not base_resolved.is_dir():
            continue
        for child in sorted(base_resolved.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith(".") or child.name in IGNORED_DIR_NAMES:
                continue
            is_pack = (child / "__init__.py").is_file() or (child / "pyproject.toml").is_file()
            if not is_pack:
                continue
            safe_name = _safe_dirname(child.name)
            if safe_name in seen:
                continue
            try:
                pack = inspect_local_extension(child)
            except Exception as exc:
                logger.warning("Skipping local extension '%s': %s", child, exc)
                continue
            seen.add(safe_name)
            packs.append(pack)

    return packs


def _match_remote_pack(
    pack: LocalExtensionPack, installed_packs: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    if pack.pack_id in installed_packs:
        return installed_packs[pack.pack_id]
    if pack.dir_name in installed_packs:
        return installed_packs[pack.dir_name]
    dir_lower = pack.dir_name.lower()
    id_lower = pack.pack_id.lower()
    for key, info in installed_packs.items():
        if not isinstance(info, dict):
            continue
        k_lower = str(key).lower()
        r_dir = str(info.get("dir_name") or "").lower()
        if k_lower in (id_lower, dir_lower) or r_dir == dir_lower:
            return info
    return None


def compare_with_installed(
    packs: list[LocalExtensionPack], installed_packs: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Compare discovered local packs against synced remote `installed_nodes.json`."""
    rows: list[dict[str, Any]] = []
    for pack in packs:
        remote = _match_remote_pack(pack, installed_packs)
        remote_hash = str(remote.get("content_hash") or "").strip() if remote else ""
        remote_origin = str(remote.get("origin") or "").strip() if remote else ""
        remote_ver = str(remote.get("ver") or "").strip() if remote else ""

        if remote is None:
            status = "not_installed"
        elif remote_hash and remote_hash == pack.content_hash:
            status = "up_to_date"
        elif remote_origin == "local_dev":
            status = "updated"
        else:
            status = "override"

        rows.append(
            {
                "dir_name": pack.dir_name,
                "pack_id": pack.pack_id,
                "path": str(pack.path),
                "version": pack.version,
                "has_requirements": pack.has_requirements,
                "has_install_py": pack.has_install_py,
                "has_web": pack.has_web,
                "file_count": pack.file_count,
                "zip_size": pack.zip_size,
                "content_hash": pack.content_hash,
                "short_hash": pack.content_hash[:12],
                "status": status,
                "remote_hash": remote_hash or None,
                "remote_short_hash": remote_hash[:12] if remote_hash else None,
                "remote_origin": remote_origin or (str(remote.get("source") or "") if remote else None),
                "remote_ver": remote_ver or None,
            }
        )
    return rows


class LocalExtensionsService:
    """Discovers local dev extensions, stages deterministic zips to S3, and installs via Manager."""

    def __init__(
        self,
        get_config: Callable[[], RemoteConfig],
        get_storage: Callable[[], StorageBackend],
        get_metadata: Callable[[], MetadataSyncService],
        get_node_manager: Callable[[], LocalNodeManager],
        on_soft_reboot: Callable[[], Any] | None = None,
    ) -> None:
        self._get_config = get_config
        self._get_storage = get_storage
        self._get_metadata = get_metadata
        self._get_node_manager = get_node_manager
        self._on_soft_reboot = on_soft_reboot

    def get_status(self) -> dict[str, Any]:
        cfg = self._get_config()
        storage = self._get_storage()
        metadata = self._get_metadata()
        dirs = list(cfg.server.local_extensions_dirs)
        packs = discover_local_extensions(dirs)
        rows = compare_with_installed(packs, metadata.get_installed_nodes())

        missing_count = sum(1 for r in rows if r["status"] == "not_installed")
        update_count = sum(1 for r in rows if r["status"] == "updated")
        override_count = sum(1 for r in rows if r["status"] == "override")
        pending_count = missing_count + update_count

        return {
            "dirs": [str(d) for d in dirs],
            "extensions": rows,
            "missing_count": missing_count,
            "update_count": update_count,
            "override_count": override_count,
            "pending_count": pending_count,
            "storage_configured": storage.configured,
            "endpoint_configured": cfg.runpod.is_configured,
        }

    async def install_pack_path(
        self, pack_path: Path, *, client_id: str = "setup_wizard"
    ) -> dict[str, Any]:
        """Deterministically zip `pack_path`, stage to S3, and install on RunPod via `manage_nodes`."""
        storage = self._get_storage()
        node_manager = self._get_node_manager()
        if not storage.configured:
            raise RuntimeError("RunPod Network Volume storage is not configured.")
        if not node_manager.runpod.configured:
            raise RuntimeError("RunPod Serverless endpoint is not configured.")

        resolved = pack_path.expanduser().resolve()
        dir_name = _safe_dirname(resolved.name)
        pyproj_name, pyproj_ver = _read_pack_pyproject(resolved)
        pack_id = pyproj_name or dir_name
        version = pyproj_ver or "dev"

        zip_bytes, content_hash, file_count = build_deterministic_zip(resolved)
        archive_volume_key = f"{UPLOAD_PREFIX}/{dir_name}-{content_hash[:12]}.zip"
        await storage.put_bytes(archive_volume_key, zip_bytes, content_type="application/zip")

        params: dict[str, Any] = {
            "id": pack_id,
            "cnr_id": pack_id,
            "dir_name": dir_name,
            "version": version,
            "selected_version": version,
            "archive_volume_key": archive_volume_key,
            "content_hash": content_hash,
            "origin": "local_dev",
        }
        task = await node_manager.run_task_and_wait(
            kind="install",
            params=params,
            client_id=client_id,
        )
        return {
            "name": dir_name,
            "pack_id": pack_id,
            "content_hash": content_hash,
            "file_count": file_count,
            "zip_size": len(zip_bytes),
            "archive_volume_key": archive_volume_key,
            "success": task.success,
            "message": task.result_message,
            "logs": task.logs[-25:],
        }

    async def install_selected(
        self,
        names: list[str] | None = None,
        *,
        client_id: str = "setup_wizard",
    ) -> dict[str, Any]:
        cfg = self._get_config()
        packs = discover_local_extensions(list(cfg.server.local_extensions_dirs))
        if names is None:
            status_now = self.get_status()
            target_names = {
                r["dir_name"]
                for r in status_now["extensions"]
                if r["status"] in ("not_installed", "updated")
            }
        else:
            target_names = {n.strip() for n in names if str(n).strip()}

        selected = [
            p for p in packs if p.dir_name in target_names or p.pack_id in target_names
        ]
        if not selected:
            raise ValueError("No matching local extensions found to install.")

        results: list[dict[str, Any]] = []
        any_ok = False
        for pack in selected:
            try:
                res = await self.install_pack_path(pack.path, client_id=client_id)
                if res["success"]:
                    any_ok = True
                results.append(res)
            except Exception as exc:
                results.append(
                    {
                        "name": pack.dir_name,
                        "pack_id": pack.pack_id,
                        "content_hash": pack.content_hash,
                        "success": False,
                        "message": str(exc),
                    }
                )

        if any_ok and self._on_soft_reboot is not None:
            await self._on_soft_reboot()

        return {
            "ok": all(r["success"] for r in results),
            "results": results,
            "status": self.get_status(),
        }

    def add_routes(self, routes: web.RouteTableDef) -> None:
        @routes.get("/remote/local-extensions")
        async def list_local_extensions(request: web.Request) -> web.Response:
            return web.json_response(self.get_status())

        @routes.post("/remote/local-extensions/install")
        async def install_local_extensions(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if not isinstance(body, dict):
                body = {}
            names: list[str] | None = None
            if "name" in body and body["name"]:
                names = [str(body["name"])]
            elif "names" in body and isinstance(body["names"], list):
                names = [str(n) for n in body["names"]]
            client_id = str(body.get("client_id") or "setup_wizard")
            try:
                res = await self.install_selected(names=names, client_id=client_id)
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=502)
