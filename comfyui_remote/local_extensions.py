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

import asyncio
import hashlib
import io
import logging
import os
import re
import time
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aiohttp import web

from comfyui_remote.config import RemoteConfig
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.node_manager import LocalNodeManager
from comfyui_remote.operations import OperationsStore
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
        get_control: Callable[[], Any] | None = None,
        ops_store: OperationsStore | None = None,
        on_soft_reboot: Callable[[], Any] | None = None,
    ) -> None:
        self._get_config = get_config
        self._get_storage = get_storage
        self._get_metadata = get_metadata
        self._get_node_manager = get_node_manager
        self._get_control = get_control
        self._ops = ops_store
        self._on_soft_reboot = on_soft_reboot
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _infer_phase_from_log(line: str, current: str) -> str:
        low = line.lower()
        if "extracting" in low:
            return "extracting"
        if "installing python dependencies" in low or "uv pip" in low:
            return "installing_deps"
        if "install.py" in low:
            return "running_install_py"
        if "restarting" in low or "hot-restarting" in low:
            return "restarting"
        if "introspect" in low or "snapshotting" in low:
            return "introspecting"
        if "re-attaching" in low:
            return "resuming"
        return current

    async def stop(self) -> None:
        tasks = [t for t in list(self._bg_tasks) if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    def _track_task(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def resume_active_ops(self) -> int:
        """Re-attach to any in-flight `local_ext_install` RunPod jobs left over after restart."""
        if self._ops is None:
            return 0
        resumed = 0
        for op in self._ops.list_ops(kind="local_ext_install", active_only=True):
            op_id = str(op.get("op_id") or "")
            rp_job_id = str(op.get("rp_job_id") or "").strip()
            if not op_id:
                continue
            if not rp_job_id:
                # Local server died before RunPod /run returned a job ID — mark cleanly failed.
                self._ops.update_op(
                    op_id,
                    status="failed",
                    phase="failed",
                    message="Local server restarted before RunPod job was dispatched.",
                    error="Interrupted before dispatch",
                    finished_at=time.time(),
                )
                continue
            resumed += 1
            self._track_task(
                self._resume_single_op(op_id, rp_job_id, str(op.get("pack_name") or "")),
                name=f"resume-ext-{op_id}",
            )
        return resumed

    async def _resume_single_op(self, op_id: str, rp_job_id: str, pack_name: str) -> None:
        if self._ops is None:
            return
        node_manager = self._get_node_manager()
        current_phase = "resuming"

        def _on_log(line: str) -> None:
            nonlocal current_phase
            current_phase = self._infer_phase_from_log(line, current_phase)
            self._ops.append_log(op_id, line)
            self._ops.update_op(op_id, phase=current_phase, message=line[:140])

        try:
            self._ops.update_op(
                op_id,
                status="running",
                phase="resuming",
                message=f"Resuming tracking for {pack_name or op_id} ({rp_job_id})…",
            )
            ok, msg = await node_manager.resume_remote_manage_job(
                rp_job_id, client_id=f"local_ext:{op_id}", on_log=_on_log
            )
            self._ops.update_op(
                op_id,
                status="succeeded" if ok else "failed",
                phase="completed" if ok else "failed",
                message="Installed & synced." if ok else msg,
                error=None if ok else msg,
                finished_at=time.time(),
            )
            if ok and self._on_soft_reboot is not None:
                await self._on_soft_reboot()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._ops.append_log(op_id, f"[ERROR] Resume failed: {exc}")
            self._ops.update_op(
                op_id,
                status="failed",
                phase="failed",
                message=str(exc),
                error=str(exc),
                finished_at=time.time(),
            )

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

        active_ops = (
            self._ops.list_ops(kind="local_ext_install", active_only=True)
            if self._ops is not None
            else []
        )
        return {
            "dirs": [str(d) for d in dirs],
            "extensions": rows,
            "missing_count": missing_count,
            "update_count": update_count,
            "override_count": override_count,
            "pending_count": pending_count,
            "storage_configured": storage.configured,
            "endpoint_configured": cfg.runpod.is_configured,
            "active_op_ids": [op["op_id"] for op in active_ops],
        }

    async def get_progress(
        self, op_id: str | None = None, *, after_seq: int = 0
    ) -> dict[str, Any]:
        """Return scoped progress & incremental logs for one or all recent extension installs."""
        if self._ops is None:
            return {"ops": [], "workers": None}

        if op_id:
            one = self._ops.get_op(op_id, after_seq=after_seq)
            ops = [one] if one is not None else []
        else:
            active = self._ops.list_ops(kind="local_ext_install", active_only=True, after_seq=after_seq)
            if active:
                ops = active
            else:
                all_ext = self._ops.list_ops(kind="local_ext_install", active_only=False, after_seq=after_seq)
                ops = all_ext[:5]

        workers_summary: dict[str, Any] | None = None
        any_active = any(o.get("status") in ("pending", "uploading", "running") for o in ops)
        cfg = self._get_config()
        if any_active and self._get_control is not None and cfg.runpod.api_key and cfg.runpod.endpoint_id:
            try:
                w = await self._get_control().list_workers(cfg.runpod.endpoint_id)
                workers_summary = w.get("summary") or None
            except Exception as exc:
                logger.debug("Extension worker poll skipped: %s", exc)

        now = time.time()
        for o in ops:
            end_t = float(o.get("finished_at") or now)
            o["elapsed_seconds"] = round(max(0.0, end_t - float(o.get("started_at") or end_t)), 1)

        return {"ops": ops, "workers": workers_summary}

    async def install_pack_path(
        self,
        pack_path: Path,
        *,
        client_id: str = "setup_wizard",
        op_id: str | None = None,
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

        tracked_op_id = op_id
        if self._ops is not None and tracked_op_id is None:
            created = self._ops.create_op(
                "local_ext_install",
                pack_name=dir_name,
                pack_id=pack_id,
                content_hash=content_hash,
                archive_volume_key=archive_volume_key,
                rp_job_id=None,
                status="uploading",
                phase="uploading",
                message=f"Uploading {dir_name} ({max(1, round(len(zip_bytes) / 1024))} KB) to RunPod S3…",
                error=None,
            )
            tracked_op_id = created["op_id"]
        elif self._ops is not None and tracked_op_id is not None:
            self._ops.update_op(
                tracked_op_id,
                pack_name=dir_name,
                pack_id=pack_id,
                content_hash=content_hash,
                archive_volume_key=archive_volume_key,
                status="uploading",
                phase="uploading",
                message=f"Uploading {dir_name} ({max(1, round(len(zip_bytes) / 1024))} KB) to RunPod S3…",
                error=None,
            )

        def _append_log(line: str) -> None:
            if self._ops is None or not tracked_op_id:
                return
            cur = self._ops.get_op(tracked_op_id) or {}
            phase = self._infer_phase_from_log(line, str(cur.get("phase") or "running"))
            self._ops.append_log(tracked_op_id, line)
            self._ops.update_op(tracked_op_id, phase=phase, message=line[:140])

        def _on_job_id(rp_job_id: str) -> None:
            if self._ops is None or not tracked_op_id:
                return
            self._ops.update_op(
                tracked_op_id,
                rp_job_id=rp_job_id,
                status="running",
                phase="queued",
                message=f"Job {rp_job_id} queued on RunPod — waiting for worker…",
            )

        try:
            _append_log(f"[local] Packaged {file_count} files into deterministic zip ({len(zip_bytes)} bytes, #{content_hash[:12]})")
            await storage.put_bytes(archive_volume_key, zip_bytes, content_type="application/zip")
            _append_log(f"[local] Uploaded archive to S3: {archive_volume_key}")

            if self._ops is not None and tracked_op_id:
                self._ops.update_op(
                    tracked_op_id,
                    status="running",
                    phase="dispatching",
                    message="Dispatching install job to RunPod Serverless…",
                )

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
            scoped_client_id = f"local_ext:{tracked_op_id}" if tracked_op_id else client_id
            task = await node_manager.run_task_and_wait(
                kind="install",
                params=params,
                client_id=scoped_client_id,
                on_job_id=_on_job_id,
                on_log=_append_log,
            )
            if self._ops is not None and tracked_op_id:
                self._ops.update_op(
                    tracked_op_id,
                    status="succeeded" if task.success else "failed",
                    phase="completed" if task.success else "failed",
                    message="Installed & synced." if task.success else task.result_message,
                    error=None if task.success else task.result_message,
                    finished_at=time.time(),
                )
            return {
                "op_id": tracked_op_id,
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
        except Exception as exc:
            if self._ops is not None and tracked_op_id:
                self._ops.append_log(tracked_op_id, f"[ERROR] {exc}")
                self._ops.update_op(
                    tracked_op_id,
                    status="failed",
                    phase="failed",
                    message=str(exc),
                    error=str(exc),
                    finished_at=time.time(),
                )
            raise

    async def start_install_background(
        self,
        names: list[str] | None = None,
        *,
        client_id: str = "setup_wizard",
    ) -> dict[str, Any]:
        """Create persisted op records immediately and run installs asynchronously."""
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

        ops: list[dict[str, Any]] = []
        plan: list[tuple[LocalExtensionPack, str]] = []
        for pack in selected:
            if self._ops is not None:
                op = self._ops.create_op(
                    "local_ext_install",
                    pack_name=pack.dir_name,
                    pack_id=pack.pack_id,
                    content_hash=pack.content_hash,
                    archive_volume_key=None,
                    rp_job_id=None,
                    status="pending",
                    phase="queued_local",
                    message=f"Queued {pack.dir_name} for upload & installation…",
                    error=None,
                )
                ops.append(op)
                plan.append((pack, op["op_id"]))
            else:
                plan.append((pack, ""))

        async def _run_batch() -> None:
            any_ok = False
            for pack, oid in plan:
                try:
                    res = await self.install_pack_path(
                        pack.path,
                        client_id=client_id,
                        op_id=oid or None,
                    )
                    if res.get("success"):
                        any_ok = True
                except Exception as exc:
                    logger.warning("Background local extension install failed for %s: %s", pack.dir_name, exc)
            if any_ok and self._on_soft_reboot is not None:
                await self._on_soft_reboot()

        self._track_task(_run_batch(), name="local-ext-batch-install")
        return {
            "started": True,
            "op_ids": [o["op_id"] for o in ops],
            "ops": ops,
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

        @routes.get("/remote/local-extensions/progress")
        async def local_extensions_progress(request: web.Request) -> web.Response:
            op_id = request.rel_url.query.get("op_id") or None
            raw_after = request.rel_url.query.get("after") or "0"
            try:
                after_seq = max(0, int(raw_after))
            except ValueError:
                after_seq = 0
            return web.json_response(await self.get_progress(op_id=op_id, after_seq=after_seq))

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
            run_async = bool(body.get("async", False))
            try:
                if run_async:
                    res = await self.start_install_background(names=names, client_id=client_id)
                    return web.json_response(res, status=202)
                res = await self.install_selected(names=names, client_id=client_id)
                return web.json_response(res)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except RuntimeError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=502)
