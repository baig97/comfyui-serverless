"""RunPod Serverless Streaming Worker for ComfyUI Remote.

Bridges RunPod Serverless jobs to a headless ComfyUI process running on
loopback inside the worker container with a persistent RunPod Network Volume
mounted at `/runpod-volume`.

Supported job modes (`job["input"]["mode"]`):
- `"execute"` (default): Ensure ComfyUI matches the volume's latest
  `nodes_revision.json`, submit the prompt graph, stream live WebSocket
  progress/executing/executed/preview events via RunPod `/stream`, and yield a
  final summary event containing history outputs and status.
- `"manage_nodes"`: Install, uninstall, enable, disable, or update custom node
  packs directly onto `/runpod-volume/runtime/custom_nodes` + overlay
  `site-packages`, stream live install logs, bump `nodes_revision.json`,
  hot-restart the inner ComfyUI subprocess, and refresh `_meta/` automatically.
- `"introspect"`: Extract `/object_info`, `/embeddings`, `/extensions` (plus
  custom-node frontend JS bundle), `/i18n`, `/workflow_templates`,
  `/node_replacements`, `/global_subgraphs`, `/system_stats`,
  `installed_nodes`, and `import_fail_info` into `/runpod-volume/_meta/`.
- `"health"`: Return ComfyUI `/system_stats`, volume status, and loaded revision.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import fcntl
import json
import logging
import os
import re
import shlex
import shutil
import struct
import sys
import tarfile
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator

import aiohttp

logging.basicConfig(
    level=os.environ.get("WORKER_LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("comfyui_remote.worker")

COMFY_HOST = os.environ.get("COMFY_HOST", "127.0.0.1")
COMFY_PORT = int(os.environ.get("COMFY_PORT", "8188"))
COMFYUI_DIR = Path(os.environ.get("COMFYUI_DIR", "/comfyui"))
VOLUME_ROOT = Path(os.environ.get("RUNPOD_VOLUME_PATH", "/runpod-volume"))
META_PREFIX = os.environ.get("VOLUME_META_PREFIX", "_meta").strip("/")
EXTRA_MODEL_PATHS_FILE = Path(os.environ.get("EXTRA_MODEL_PATHS_FILE", "/worker/extra_model_paths.yaml"))
BASE_CONSTRAINTS_FILE = Path(os.environ.get("BASE_CONSTRAINTS_FILE", "/worker/base-constraints.txt"))
COMFY_REGISTRY_URL = os.environ.get("COMFY_REGISTRY_URL", "https://api.comfy.org").rstrip("/")
MAX_PREVIEW_BYTES = int(os.environ.get("MAX_STREAM_PREVIEW_BYTES", str(512 * 1024)))
DEFAULT_EXECUTION_TIMEOUT = float(os.environ.get("COMFY_EXECUTION_TIMEOUT", "540"))
COMFY_MANAGED_PROCESS = os.environ.get("COMFY_MANAGED_PROCESS", "0") == "1"

# Core packages baked into the container that runtime custom nodes must not overwrite
PROTECTED_PACKAGES = frozenset(
    {
        "torch",
        "torchvision",
        "torchaudio",
        "xformers",
        "triton",
        "torchsde",
    }
)

# Binary event constants matching ComfyUI's protocol.py
BINARY_PREVIEW_IMAGE = 1
BINARY_PREVIEW_IMAGE_WITH_METADATA = 4
PREVIEW_FMT_JPEG = 1
PREVIEW_FMT_PNG = 2

_IMPORT_FAIL_RE = re.compile(r"\(IMPORT FAILED\):\s*(.+)$")
_PKG_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)")


def decode_binary_ws_message(payload: bytes) -> dict[str, Any] | None:
    """Decode ComfyUI binary preview frames into stream-safe JSON dicts."""
    if len(payload) < 8:
        return None
    event_type = struct.unpack(">I", payload[:4])[0]
    if event_type == BINARY_PREVIEW_IMAGE:
        fmt_code = struct.unpack(">I", payload[4:8])[0]
        img_bytes = payload[8:]
        if len(img_bytes) > MAX_PREVIEW_BYTES:
            return None
        return {
            "kind": "preview",
            "image_type": "PNG" if fmt_code == PREVIEW_FMT_PNG else "JPEG",
            "image_b64": base64.b64encode(img_bytes).decode("ascii"),
            "metadata": None,
        }
    if event_type == BINARY_PREVIEW_IMAGE_WITH_METADATA:
        meta_len = struct.unpack(">I", payload[4:8])[0]
        if len(payload) < 8 + meta_len:
            return None
        meta_raw = payload[8 : 8 + meta_len]
        img_bytes = payload[8 + meta_len :]
        if len(img_bytes) > MAX_PREVIEW_BYTES:
            return None
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
        except Exception:
            meta = {}
        mime = str(meta.get("image_type", "image/jpeg")).lower()
        return {
            "kind": "preview",
            "image_type": "PNG" if "png" in mime else "JPEG",
            "image_b64": base64.b64encode(img_bytes).decode("ascii"),
            "metadata": meta,
        }
    return None


def filter_requirements_text(raw_text: str) -> str:
    """Strip protected CUDA/PyTorch requirements so runtime installs don't bloat/break base env."""
    kept: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(("-r ", "--requirement", "-c ", "--constraint")):
            kept.append(stripped)
            continue
        m = _PKG_NAME_RE.match(stripped)
        if m:
            pkg = m.group(1).lower().replace("_", "-")
            if pkg in PROTECTED_PACKAGES or pkg.startswith("nvidia-"):
                continue
        kept.append(stripped)
    return "\n".join(kept) + ("\n" if kept else "")


def sanitize_pack_dirname(raw_name: str) -> str:
    """Convert a pack ID or repository name into a safe single-segment directory name."""
    name = raw_name.strip().rstrip("/")
    if name.endswith(".git"):
        name = name[:-4]
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
    if not safe or safe in (".", ".."):
        raise ValueError(f"Invalid custom node directory name derived from: {raw_name!r}")
    return safe


def scan_installed_custom_nodes(
    custom_nodes_dirs: list[Path],
) -> dict[str, dict[str, Any]]:
    """Scan baked + volume custom_nodes directories into Manager v4 `installed_packs` format."""
    installed: dict[str, dict[str, Any]] = {}
    for base_dir in custom_nodes_dirs:
        if not base_dir.is_dir():
            continue
        for entry in sorted(base_dir.iterdir(), key=lambda p: p.name.lower()):
            name = entry.name
            if name.startswith(".") or name == "__pycache__" or not entry.is_dir():
                continue
            enabled = not name.endswith(".disabled")
            clean_name = name[: -len(".disabled")] if not enabled else name

            meta_file = entry / ".comfyui_remote_pack.json"
            pack_meta: dict[str, Any] = {}
            if meta_file.is_file():
                try:
                    pack_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    pack_meta = {}

            pack_id = str(pack_meta.get("cnr_id") or pack_meta.get("id") or clean_name)
            ver = str(pack_meta.get("ver") or "unknown")
            repo_url = str(pack_meta.get("repository") or "")
            aux_id = str(pack_meta.get("aux_id") or "")

            # Fallback: extract git commit & origin URL if present
            git_head = entry / ".git" / "HEAD"
            if ver == "unknown" and git_head.is_file():
                try:
                    head_txt = git_head.read_text(encoding="utf-8").strip()
                    if head_txt.startswith("ref: "):
                        ref_file = entry / ".git" / head_txt[5:].strip()
                        if ref_file.is_file():
                            ver = ref_file.read_text(encoding="utf-8").strip()[:12]
                    elif head_txt:
                        ver = head_txt[:12]
                except Exception:
                    pass

            if not aux_id and repo_url:
                parsed = urllib.parse.urlparse(repo_url)
                parts = [p for p in parsed.path.strip("/").split("/") if p]
                if len(parts) >= 2:
                    aux_id = f"{parts[0]}/{parts[1].removesuffix('.git')}"

            installed[pack_id] = {
                "ver": ver,
                "cnr_id": pack_id,
                "aux_id": aux_id or None,
                "enabled": enabled,
                "dir_name": clean_name,
                "repository": repo_url or None,
                "source": "volume" if "runtime" in base_dir.parts else "baked",
                "origin": pack_meta.get("origin"),
                "content_hash": pack_meta.get("content_hash"),
            }
    return installed


class ComfyProcessManager:
    """Supervises the local headless ComfyUI subprocess with hot-restart support."""

    def __init__(
        self,
        comfy_dir: Path = COMFYUI_DIR,
        volume_root: Path = VOLUME_ROOT,
        host: str = COMFY_HOST,
        port: int = COMFY_PORT,
        extra_model_paths: Path = EXTRA_MODEL_PATHS_FILE,
    ) -> None:
        self.comfy_dir = comfy_dir
        self.volume_root = volume_root
        self.host = host
        self.port = port
        self.extra_model_paths = extra_model_paths
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self.recent_logs: collections.deque[str] = collections.deque(maxlen=500)
        self.import_failures: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self, wait_timeout: float = 180.0) -> None:
        async with self._lock:
            if self.proc is not None and self.proc.returncode is None:
                return
            await self._spawn_locked(wait_timeout=wait_timeout)

    async def restart(self, wait_timeout: float = 180.0) -> None:
        async with self._lock:
            await self._stop_locked()
            await self._spawn_locked(wait_timeout=wait_timeout)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            logger.info("Stopping ComfyUI subprocess (PID %s)...", self.proc.pid)
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                logger.warning("ComfyUI did not exit cleanly; sending SIGKILL")
                self.proc.kill()
                await self.proc.wait()
        self.proc = None
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        self._reader_task = None

    async def _spawn_locked(self, wait_timeout: float = 180.0) -> None:
        self.import_failures = {}
        if self.volume_root.is_dir():
            in_dir = self.volume_root / "input"
            out_dir = self.volume_root / "output"
        else:
            in_dir = self.comfy_dir / "input"
            out_dir = self.comfy_dir / "output"
        in_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            sys.executable,
            "-u",
            str(self.comfy_dir / "main.py"),
            "--listen",
            self.host,
            "--port",
            str(self.port),
            "--disable-auto-launch",
            "--disable-assets",
            "--input-directory",
            str(in_dir),
            "--output-directory",
            str(out_dir),
            "--temp-directory",
            "/tmp/comfyui_temp",
        ]
        if self.extra_model_paths.is_file():
            cmd.extend(["--extra-model-paths-config", str(self.extra_model_paths)])
        extra_args = os.environ.get("COMFY_EXTRA_ARGS", "").strip()
        if extra_args:
            cmd.extend(shlex.split(extra_args))

        env = os.environ.copy()
        site_overlay = self.volume_root / "runtime" / "site-packages"
        if site_overlay.is_dir():
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{existing_pp}:{site_overlay}" if existing_pp else str(site_overlay)

        logger.info("Launching headless ComfyUI: %s", " ".join(cmd))
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        self._reader_task = asyncio.create_task(self._read_stdout(self.proc))

        deadline = time.monotonic() + wait_timeout
        async with aiohttp.ClientSession() as session:
            while time.monotonic() < deadline:
                if self.proc.returncode is not None:
                    tail = "\n".join(list(self.recent_logs)[-30:])
                    raise RuntimeError(
                        f"ComfyUI exited unexpectedly (code={self.proc.returncode}):\n{tail}"
                    )
                try:
                    async with session.get(
                        f"{self.url}/system_stats", timeout=aiohttp.ClientTimeout(total=2.0)
                    ) as resp:
                        if resp.status == 200:
                            logger.info("Headless ComfyUI is ready at %s", self.url)
                            return
                except Exception:
                    pass
                await asyncio.sleep(0.5)

        raise TimeoutError(f"ComfyUI failed to become ready within {wait_timeout:.0f}s")

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            self.recent_logs.append(line)
            m = _IMPORT_FAIL_RE.search(line)
            if m:
                mod_path = m.group(1).strip()
                mod_name = Path(mod_path).name
                self.import_failures[mod_name] = {
                    "path": mod_path,
                    "msg": line,
                }


class ComfyWorkerBridge:
    """Async client bridging RunPod jobs to the local headless ComfyUI server."""

    def __init__(
        self,
        comfy_url: str | None = None,
        volume_root: Path | None = None,
        meta_prefix: str = META_PREFIX,
        process_manager: ComfyProcessManager | None = None,
        on_restart_comfyui: Callable[[], Any] | None = None,
        baked_custom_nodes_dir: Path | None = None,
        registry_url: str = COMFY_REGISTRY_URL,
        constraints_file: Path | None = None,
    ) -> None:
        self.comfy_url = (comfy_url or f"http://{COMFY_HOST}:{COMFY_PORT}").rstrip("/")
        self.ws_url = self.comfy_url.replace("http://", "ws://").replace("https://", "wss://")
        self.volume_root = volume_root if volume_root is not None else VOLUME_ROOT
        self.meta_prefix = meta_prefix.strip("/")
        self.process_manager = process_manager
        self._on_restart_comfyui = on_restart_comfyui
        self.baked_custom_nodes_dir = (
            baked_custom_nodes_dir
            if baked_custom_nodes_dir is not None
            else (COMFYUI_DIR / "custom_nodes")
        )
        self.registry_url = registry_url.rstrip("/")
        self.constraints_file = (
            constraints_file if constraints_file is not None else BASE_CONSTRAINTS_FILE
        )
        self.loaded_nodes_revision: str | None = self.read_nodes_revision()

    @property
    def meta_dir(self) -> Path:
        return self.volume_root / self.meta_prefix

    @property
    def runtime_dir(self) -> Path:
        return self.volume_root / "runtime"

    @property
    def runtime_custom_nodes_dir(self) -> Path:
        return self.runtime_dir / "custom_nodes"

    @property
    def runtime_site_packages_dir(self) -> Path:
        return self.runtime_dir / "site-packages"

    @property
    def revision_file(self) -> Path:
        return self.meta_dir / "nodes_revision.json"

    def read_nodes_revision(self) -> str | None:
        if not self.revision_file.is_file():
            return None
        try:
            data = json.loads(self.revision_file.read_text(encoding="utf-8"))
            rev = data.get("revision")
            return str(rev) if rev else None
        except Exception:
            return None

    def bump_nodes_revision(self) -> str:
        rev = uuid.uuid4().hex
        self._atomic_write_json(
            self.revision_file,
            {"revision": rev, "updated_at": int(time.time())},
        )
        return rev

    async def restart_comfyui(self) -> None:
        if self._on_restart_comfyui is not None:
            res = self._on_restart_comfyui()
            if asyncio.iscoroutine(res):
                await res
        elif self.process_manager is not None:
            await self.process_manager.restart()
        self.loaded_nodes_revision = self.read_nodes_revision()

    async def ensure_revision_current(self) -> bool:
        """Hot-restart ComfyUI if another worker installed/changed nodes on the volume."""
        disk_rev = self.read_nodes_revision()
        if disk_rev is not None and disk_rev != self.loaded_nodes_revision:
            logger.info(
                "Detected volume custom_nodes revision change (%s -> %s); hot-restarting ComfyUI",
                self.loaded_nodes_revision,
                disk_rev,
            )
            await self.restart_comfyui()
            return True
        return False

    @contextmanager
    def _volume_lock(self, lock_path: Path) -> Iterator[None]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _volume_install_lock(self) -> Iterator[None]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with self._volume_lock(self.runtime_dir / ".install.lock"):
            yield

    async def _http_json(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any]:
        url = f"{self.comfy_url}{path}"
        req_timeout = aiohttp.ClientTimeout(total=timeout)
        async with session.request(method, url, json=json_body, timeout=req_timeout) as resp:
            text = await resp.text()
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError:
                data = {"raw": text}
            return resp.status, data

    async def _interrupt_prompt(self, session: aiohttp.ClientSession, prompt_id: str) -> None:
        try:
            await self._http_json(
                session, "POST", "/interrupt", json_body={"prompt_id": prompt_id}, timeout=5.0
            )
        except Exception as exc:
            logger.warning("Failed to interrupt prompt %s: %s", prompt_id, exc)

    async def _stream_subprocess(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 300.0,
    ) -> AsyncIterator[tuple[str, Any]]:
        """Run a subprocess, yielding ('log', line) and finally ('exit', returncode)."""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                await proc.wait()
                yield ("log", f"[ERROR] Command timed out after {timeout:.0f}s: {' '.join(cmd)}")
                yield ("exit", 124)
                return
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=min(remaining, 10.0))
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    break
                continue
            if not raw:
                break
            yield ("log", raw.decode("utf-8", errors="replace").rstrip("\n"))
        code = await proc.wait()
        yield ("exit", code)

    async def _resolve_registry_pack(
        self, session: aiohttp.ClientSession, pack_id: str, version: str | None = None
    ) -> dict[str, Any]:
        """Resolve a Comfy Registry pack ID to download URL / git repo metadata."""
        encoded_id = urllib.parse.quote(pack_id, safe="")
        params: dict[str, str] = {}
        if version and version not in ("latest", "nightly"):
            params["version"] = version
        url = f"{self.registry_url}/nodes/{encoded_id}/install"
        async with session.get(
            url, params=params, timeout=aiohttp.ClientTimeout(total=30.0)
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                if isinstance(data, dict):
                    return data
        # Fallback: inspect pack metadata endpoint for repository URL
        node_url = f"{self.registry_url}/nodes/{encoded_id}"
        async with session.get(node_url, timeout=aiohttp.ClientTimeout(total=30.0)) as resp:
            if resp.status == 200:
                data = await resp.json()
                if isinstance(data, dict):
                    return data
        raise RuntimeError(f"Could not resolve Comfy Registry pack '{pack_id}' from {self.registry_url}")

    async def _install_requirements(
        self, req_file: Path
    ) -> AsyncIterator[tuple[str, Any]]:
        """Install filtered requirements into `/runpod-volume/runtime/site-packages`."""
        raw = req_file.read_text(encoding="utf-8", errors="replace")
        filtered = filter_requirements_text(raw)
        if not filtered.strip():
            yield ("log", "No non-core Python dependencies to install.")
            yield ("exit", 0)
            return

        self.runtime_site_packages_dir.mkdir(parents=True, exist_ok=True)
        uv_cache = self.runtime_dir / "uv-cache"
        uv_cache.mkdir(parents=True, exist_ok=True)

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tmp:
            tmp.write(filtered)
            tmp_req_path = Path(tmp.name)

        try:
            uv_bin = shutil.which("uv")
            if uv_bin:
                cmd = [
                    uv_bin,
                    "pip",
                    "install",
                    "--target",
                    str(self.runtime_site_packages_dir),
                    "--cache-dir",
                    str(uv_cache),
                    "-r",
                    str(tmp_req_path),
                ]
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--no-cache-dir",
                    "--target",
                    str(self.runtime_site_packages_dir),
                    "--upgrade-strategy",
                    "only-if-needed",
                    "-r",
                    str(tmp_req_path),
                ]
            if self.constraints_file.is_file() and self.constraints_file.stat().st_size > 0:
                cmd.extend(["-c", str(self.constraints_file)])

            yield ("log", f"Installing Python dependencies ({len(filtered.splitlines())} entries)...")
            async for kind, val in self._stream_subprocess(cmd, cwd=req_file.parent, timeout=300.0):
                yield (kind, val)
        finally:
            try:
                tmp_req_path.unlink()
            except OSError:
                pass

    def _safe_extract_zip(self, zip_bytes: bytes, dest_dir: Path) -> None:
        """Safely extract a registry zip archive into dest_dir, blocking zip-slip."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_root = dest_dir.resolve()
        with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
            names = [m.filename for m in zf.infolist() if m.filename]
            # Strip common single top-level directory wrapper if present (GitHub/registry zips)
            top_parts = {n.split("/", 1)[0] for n in names if "/" in n}
            strip_prefix = f"{next(iter(top_parts))}/" if len(top_parts) == 1 and all(
                n.startswith(f"{next(iter(top_parts))}/") or n == next(iter(top_parts)) for n in names
            ) else ""

            for member in zf.infolist():
                if member.is_dir():
                    continue
                rel = member.filename
                if strip_prefix and rel.startswith(strip_prefix):
                    rel = rel[len(strip_prefix) :]
                rel = rel.lstrip("/")
                if not rel or ".." in Path(rel).parts:
                    continue
                target = (dest_root / rel).resolve()
                if dest_root not in target.parents and target != dest_root:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(member))

    async def manage_nodes(self, job_input: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Install, uninstall, enable, disable, or update custom node packs on the volume."""
        action = str(job_input.get("action") or job_input.get("kind") or "").lower()
        params = dict(job_input.get("params") or {})
        skip_restart = bool(job_input.get("skip_restart", False))
        skip_introspect = bool(job_input.get("skip_introspect", False))
        run_install_script = bool(job_input.get("run_install_script", True))

        if action not in ("install", "uninstall", "enable", "disable", "update", "update_all"):
            yield {
                "kind": "manage_complete",
                "success": False,
                "error": f"Unsupported node management action: {action!r}",
            }
            return

        self.runtime_custom_nodes_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_site_packages_dir.mkdir(parents=True, exist_ok=True)

        success = True
        error_msg: str | None = None
        changed = False

        with self._volume_install_lock():
            try:
                if action == "install":
                    pack_id = str(params.get("id") or params.get("cnr_id") or params.get("node_name") or "").strip()
                    repo_url = str(params.get("repository") or params.get("url") or "").strip()
                    archive_volume_key = str(params.get("archive_volume_key") or "").strip()
                    content_hash = str(params.get("content_hash") or "").strip() or None
                    origin = str(params.get("origin") or "").strip() or None
                    explicit_dir_name = str(params.get("dir_name") or "").strip()
                    selected_version = str(params.get("selected_version") or params.get("version") or "latest").strip()

                    if not pack_id and not repo_url and not archive_volume_key:
                        raise ValueError(
                            "install requires 'id'/'cnr_id', 'repository'/'url', or 'archive_volume_key'"
                        )

                    download_url = ""
                    resolved_ver = selected_version
                    if pack_id and not repo_url and not archive_volume_key and selected_version != "nightly":
                        yield {"kind": "log", "line": f"Resolving '{pack_id}' ({selected_version}) from Comfy Registry..."}
                        async with aiohttp.ClientSession() as session:
                            reg = await self._resolve_registry_pack(session, pack_id, selected_version)
                        download_url = str(reg.get("downloadUrl") or reg.get("download_url") or "")
                        repo_url = str(reg.get("repository") or reg.get("github") or repo_url)
                        resolved_ver = str(reg.get("version") or resolved_ver)
                        if not download_url and isinstance(reg.get("latest_version"), dict):
                            lv = reg["latest_version"]
                            download_url = str(lv.get("downloadUrl") or "")
                            resolved_ver = str(lv.get("version") or resolved_ver)

                    dir_name = sanitize_pack_dirname(explicit_dir_name or pack_id or repo_url or archive_volume_key)
                    target_dir = self.runtime_custom_nodes_dir / dir_name
                    disabled_dir = self.runtime_custom_nodes_dir / f"{dir_name}.disabled"
                    if disabled_dir.exists():
                        shutil.rmtree(disabled_dir)

                    # Best-effort sweep of abandoned staged uploads older than 1 hour
                    uploads_dir = self.runtime_dir / "_uploads"
                    if uploads_dir.is_dir():
                        cutoff = time.time() - 3600.0
                        for stale in list(uploads_dir.iterdir()):
                            try:
                                if (
                                    stale.is_file()
                                    and stale.stat().st_mtime < cutoff
                                    and (not archive_volume_key or stale.name != Path(archive_volume_key).name)
                                ):
                                    stale.unlink()
                            except OSError:
                                pass

                    had_existing_dir = target_dir.exists()
                    if archive_volume_key:
                        rel_key = archive_volume_key.replace("\\", "/").lstrip("/")
                        runtime_root = self.runtime_dir.resolve()
                        archive_path = (self.volume_root / rel_key).resolve()
                        if runtime_root not in archive_path.parents:
                            raise ValueError(
                                f"archive_volume_key escapes runtime directory: {archive_volume_key!r}"
                            )
                        if not archive_path.is_file():
                            raise FileNotFoundError(
                                f"Uploaded extension archive not found on volume: {rel_key}"
                            )
                        yield {"kind": "log", "line": f"Extracting uploaded local extension '{dir_name}'..."}
                        try:
                            archive_bytes = archive_path.read_bytes()
                            tmp_extract = Path(
                                tempfile.mkdtemp(prefix=f".ext_{dir_name}_", dir=str(self.runtime_custom_nodes_dir))
                            )
                            try:
                                self._safe_extract_zip(archive_bytes, tmp_extract)
                                if target_dir.exists():
                                    shutil.rmtree(target_dir)
                                os.replace(tmp_extract, target_dir)
                            except Exception:
                                shutil.rmtree(tmp_extract, ignore_errors=True)
                                raise
                            yield {"kind": "log", "line": f"Extracted '{dir_name}' into {target_dir}"}
                        finally:
                            try:
                                archive_path.unlink()
                            except OSError:
                                pass
                    elif download_url:
                        yield {"kind": "log", "line": f"Downloading {pack_id}@{resolved_ver}..."}
                        async with aiohttp.ClientSession() as session:
                            async with session.get(
                                download_url, timeout=aiohttp.ClientTimeout(total=180.0)
                            ) as resp:
                                if resp.status != 200:
                                    raise RuntimeError(
                                        f"Failed downloading pack archive (HTTP {resp.status}): {download_url}"
                                    )
                                archive_bytes = await resp.read()
                        if target_dir.exists():
                            shutil.rmtree(target_dir)
                        self._safe_extract_zip(archive_bytes, target_dir)
                        yield {"kind": "log", "line": f"Extracted {pack_id} into {target_dir}"}
                    elif repo_url:
                        if target_dir.exists():
                            yield {"kind": "log", "line": f"Updating existing repo in {target_dir}..."}
                            cmd = ["git", "-C", str(target_dir), "pull", "--ff-only"]
                        else:
                            yield {"kind": "log", "line": f"Cloning {repo_url} into {target_dir}..."}
                            cmd = ["git", "clone", "--depth", "1", repo_url, str(target_dir)]
                        exit_code = 0
                        async for kind, val in self._stream_subprocess(cmd, timeout=180.0):
                            if kind == "log":
                                yield {"kind": "log", "line": val}
                            else:
                                exit_code = int(val)
                        if exit_code != 0:
                            raise RuntimeError(f"git command failed with exit code {exit_code}")
                    else:
                        raise RuntimeError(f"No download URL or git repository found for '{pack_id}'")

                    # Install requirements.txt if present
                    req_file = target_dir / "requirements.txt"
                    if req_file.is_file():
                        exit_code = 0
                        async for kind, val in self._install_requirements(req_file):
                            if kind == "log":
                                yield {"kind": "log", "line": val}
                            else:
                                exit_code = int(val)
                        if exit_code != 0:
                            # Remove a brand-new half-installed pack so ComfyUI won't try
                            # to import it with missing dependencies on the next boot.
                            if not had_existing_dir and not (target_dir / ".comfyui_remote_pack.json").is_file():
                                shutil.rmtree(target_dir, ignore_errors=True)
                            raise RuntimeError(f"Dependency installation failed (exit code {exit_code})")

                    # Run install.py if present and allowed
                    install_py = target_dir / "install.py"
                    if run_install_script and install_py.is_file():
                        yield {"kind": "log", "line": f"Running {dir_name}/install.py..."}
                        self.runtime_site_packages_dir.mkdir(parents=True, exist_ok=True)
                        env = os.environ.copy()
                        existing_pp = env.get("PYTHONPATH", "")
                        env["PYTHONPATH"] = (
                            f"{existing_pp}:{self.runtime_site_packages_dir}"
                            if existing_pp
                            else str(self.runtime_site_packages_dir)
                        )
                        env["PIP_TARGET"] = str(self.runtime_site_packages_dir)
                        env["PIP_UPGRADE_STRATEGY"] = "only-if-needed"
                        if (
                            self.constraints_file.is_file()
                            and self.constraints_file.stat().st_size > 0
                        ):
                            env["PIP_CONSTRAINT"] = str(self.constraints_file)
                        exit_code = 0
                        async for kind, val in self._stream_subprocess(
                            [sys.executable, str(install_py)], cwd=target_dir, env=env, timeout=180.0
                        ):
                            if kind == "log":
                                yield {"kind": "log", "line": val}
                            else:
                                exit_code = int(val)
                        if exit_code != 0:
                            yield {
                                "kind": "log",
                                "line": f"[WARNING] install.py exited with code {exit_code}; continuing.",
                            }

                    # Record pack metadata sidecar so `installed_nodes.json` preserves exact cnr_id/ver/hash
                    pack_meta: dict[str, Any] = {
                        "id": pack_id or dir_name,
                        "cnr_id": pack_id or dir_name,
                        "ver": resolved_ver or "nightly",
                        "repository": repo_url,
                        "installed_at": int(time.time()),
                    }
                    if content_hash:
                        pack_meta["content_hash"] = content_hash
                    if origin:
                        pack_meta["origin"] = origin
                    self._atomic_write_json(target_dir / ".comfyui_remote_pack.json", pack_meta)
                    changed = True
                    yield {"kind": "log", "line": f"Installed '{pack_meta['cnr_id']}' successfully."}

                elif action == "uninstall":
                    pack_key = str(params.get("node_name") or params.get("id") or params.get("cnr_id") or "").strip()
                    if not pack_key:
                        raise ValueError("uninstall requires 'node_name' or 'id'")
                    removed = self._find_and_remove_runtime_pack(pack_key)
                    if not removed:
                        raise FileNotFoundError(
                            f"Custom node '{pack_key}' not found in runtime custom_nodes (baked nodes must be removed via Dockerfile)."
                        )
                    changed = True
                    yield {"kind": "log", "line": f"Uninstalled '{pack_key}'."}

                elif action in ("disable", "enable"):
                    pack_key = str(params.get("node_name") or params.get("id") or params.get("cnr_id") or "").strip()
                    if not pack_key:
                        raise ValueError(f"{action} requires 'node_name' or 'id'")
                    toggled = self._toggle_runtime_pack(pack_key, enable=(action == "enable"))
                    if not toggled:
                        raise FileNotFoundError(f"Custom node '{pack_key}' not found in runtime custom_nodes.")
                    changed = True
                    yield {"kind": "log", "line": f"{action.capitalize()}d '{pack_key}'."}

                elif action in ("update", "update_all"):
                    target_name = str(params.get("node_name") or params.get("id") or "").strip()
                    targets: list[Path] = []
                    if action == "update" and target_name:
                        found = self._locate_runtime_pack_dir(target_name)
                        if found is None:
                            raise FileNotFoundError(f"Custom node '{target_name}' not found.")
                        targets = [found]
                    else:
                        targets = [
                            p
                            for p in sorted(self.runtime_custom_nodes_dir.iterdir())
                            if p.is_dir() and not p.name.startswith(".") and not p.name.endswith(".disabled")
                        ]
                    for pack_dir in targets:
                        if (pack_dir / ".git").exists():
                            yield {"kind": "log", "line": f"Updating git repo {pack_dir.name}..."}
                            async for kind, val in self._stream_subprocess(
                                ["git", "-C", str(pack_dir), "pull", "--ff-only"], timeout=180.0
                            ):
                                if kind == "log":
                                    yield {"kind": "log", "line": val}
                            req_file = pack_dir / "requirements.txt"
                            if req_file.is_file():
                                async for kind, val in self._install_requirements(req_file):
                                    if kind == "log":
                                        yield {"kind": "log", "line": val}
                            changed = True
                        else:
                            meta_f = pack_dir / ".comfyui_remote_pack.json"
                            if meta_f.is_file():
                                pm = json.loads(meta_f.read_text(encoding="utf-8"))
                                cid = pm.get("cnr_id")
                                if cid:
                                    yield {"kind": "log", "line": f"Checking latest registry version for {cid}..."}
                                    async with aiohttp.ClientSession() as session:
                                        reg = await self._resolve_registry_pack(session, cid, "latest")
                                    dl = str(reg.get("downloadUrl") or reg.get("download_url") or "")
                                    new_ver = str(reg.get("version") or pm.get("ver"))
                                    if dl and new_ver != pm.get("ver"):
                                        async with aiohttp.ClientSession() as session:
                                            async with session.get(dl, timeout=aiohttp.ClientTimeout(total=180.0)) as r:
                                                if r.status == 200:
                                                    shutil.rmtree(pack_dir)
                                                    self._safe_extract_zip(await r.read(), pack_dir)
                                                    pm["ver"] = new_ver
                                                    self._atomic_write_json(pack_dir / ".comfyui_remote_pack.json", pm)
                                                    changed = True
                                                    yield {"kind": "log", "line": f"Updated {cid} -> {new_ver}"}

            except Exception as exc:
                logger.exception("manage_nodes(%s) failed", action)
                success = False
                error_msg = str(exc)
                yield {"kind": "log", "line": f"[ERROR] {error_msg}"}

            revision = self.read_nodes_revision()
            if changed:
                revision = self.bump_nodes_revision()
                if not skip_restart:
                    yield {"kind": "log", "line": "Hot-restarting remote ComfyUI to load updated nodes..."}
                    try:
                        await self.restart_comfyui()
                    except Exception as exc:
                        success = False
                        error_msg = f"Nodes modified, but ComfyUI restart failed: {exc}"
                        yield {"kind": "log", "line": f"[ERROR] {error_msg}"}

            installed_packs = self.get_installed_packs()
            import_fail_info = self.get_import_fail_info()
            self.meta_dir.mkdir(parents=True, exist_ok=True)
            self._atomic_write_json(self.meta_dir / "installed_nodes.json", installed_packs)
            self._atomic_write_json(self.meta_dir / "import_fail_info.json", import_fail_info)

            manifest = None
            if changed and success and not skip_introspect:
                yield {"kind": "log", "line": "Refreshing node schemas & frontend extensions snapshot..."}
                try:
                    intro = await self.introspect({"write_to_volume": True})
                    manifest = intro.get("manifest")
                except Exception as exc:
                    yield {"kind": "log", "line": f"[WARNING] Post-install introspect failed: {exc}"}

            if hasattr(os, "sync"):
                os.sync()

            yield {
                "kind": "manage_complete",
                "action": action,
                "success": success,
                "error": error_msg,
                "changed": changed,
                "revision": revision,
                "installed_packs": installed_packs,
                "import_fail_info": import_fail_info,
                "manifest": manifest,
            }

    def _locate_runtime_pack_dir(self, pack_key: str) -> Path | None:
        if not self.runtime_custom_nodes_dir.is_dir():
            return None
        safe = None
        try:
            safe = sanitize_pack_dirname(pack_key)
        except ValueError:
            pass
        for entry in self.runtime_custom_nodes_dir.iterdir():
            if not entry.is_dir():
                continue
            clean = entry.name[:-9] if entry.name.endswith(".disabled") else entry.name
            if clean == pack_key or (safe and clean == safe):
                return entry
            meta_f = entry / ".comfyui_remote_pack.json"
            if meta_f.is_file():
                try:
                    pm = json.loads(meta_f.read_text(encoding="utf-8"))
                    if pm.get("cnr_id") == pack_key or pm.get("id") == pack_key:
                        return entry
                except Exception:
                    pass
        return None

    def _find_and_remove_runtime_pack(self, pack_key: str) -> bool:
        found = self._locate_runtime_pack_dir(pack_key)
        if found is None:
            return False
        shutil.rmtree(found)
        return True

    def _toggle_runtime_pack(self, pack_key: str, enable: bool) -> bool:
        found = self._locate_runtime_pack_dir(pack_key)
        if found is None:
            return False
        is_disabled = found.name.endswith(".disabled")
        if enable and is_disabled:
            target = found.with_name(found.name[: -len(".disabled")])
            found.rename(target)
        elif not enable and not is_disabled:
            target = found.with_name(f"{found.name}.disabled")
            found.rename(target)
        return True

    def get_installed_packs(self) -> dict[str, dict[str, Any]]:
        dirs = [self.baked_custom_nodes_dir, self.runtime_custom_nodes_dir]
        return scan_installed_custom_nodes(dirs)

    def get_import_fail_info(self) -> dict[str, dict[str, Any]]:
        if self.process_manager is not None:
            return dict(self.process_manager.import_failures)
        return {}

    async def execute_prompt(self, job_input: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Execute a ComfyUI prompt and yield streaming event envelopes."""
        prompt = job_input.get("prompt") or job_input.get("workflow")
        if not isinstance(prompt, dict) or not prompt:
            yield {
                "kind": "validation_error",
                "status_code": 400,
                "error": {
                    "type": "no_prompt",
                    "message": "No prompt provided",
                    "details": "job.input.prompt must be a non-empty ComfyUI prompt graph",
                    "extra_info": {},
                },
                "node_errors": {},
            }
            return

        # Automatically pick up custom nodes installed by another worker
        await self.ensure_revision_current()

        requested_prompt_id = job_input.get("prompt_id") or str(uuid.uuid4())
        extra_data = dict(job_input.get("extra_data") or {})
        partial_execution_targets = job_input.get("partial_execution_targets")
        timeout = float(job_input.get("timeout", DEFAULT_EXECUTION_TIMEOUT))
        client_id = f"rp-worker-{uuid.uuid4().hex[:12]}"

        # Optional inline input files for small payloads (large files use volume S3)
        inline_inputs = job_input.get("inline_inputs") or []
        if inline_inputs:
            input_dir = self.volume_root / "input"
            input_dir.mkdir(parents=True, exist_ok=True)
            for item in inline_inputs:
                name = item.get("name")
                content_b64 = item.get("data_b64")
                if not name or not content_b64:
                    continue
                target = (input_dir / name).resolve()
                if input_dir.resolve() in target.parents or target.parent == input_dir.resolve():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(base64.b64decode(content_b64))

        payload: dict[str, Any] = {
            "prompt": prompt,
            "prompt_id": requested_prompt_id,
            "client_id": client_id,
            "extra_data": extra_data,
        }
        if partial_execution_targets is not None:
            payload["partial_execution_targets"] = partial_execution_targets

        connector = aiohttp.TCPConnector(limit=10)
        async with aiohttp.ClientSession(connector=connector) as session:
            ws_endpoint = f"{self.ws_url}/ws?clientId={urllib.parse.quote(client_id)}"
            async with session.ws_connect(ws_endpoint, heartbeat=20.0, max_msg_size=16 * 1024 * 1024) as ws:
                await ws.send_json(
                    {
                        "type": "feature_flags",
                        "data": {
                            "supports_preview_metadata": True,
                            "supports_progress_text_metadata": True,
                        },
                    }
                )

                status_code, resp_data = await self._http_json(
                    session, "POST", "/prompt", json_body=payload, timeout=30.0
                )
                if status_code >= 400:
                    yield {
                        "kind": "validation_error",
                        "status_code": status_code,
                        "error": resp_data.get("error", {"message": "Prompt validation failed"}),
                        "node_errors": resp_data.get("node_errors", {}),
                    }
                    return

                prompt_id = resp_data.get("prompt_id", requested_prompt_id)
                yield {
                    "kind": "accepted",
                    "prompt_id": prompt_id,
                    "number": resp_data.get("number", 0),
                    "node_errors": resp_data.get("node_errors", {}),
                }

                deadline = time.monotonic() + timeout
                execution_success = False
                execution_interrupted = False
                execution_error: dict[str, Any] | None = None
                collected_outputs: dict[str, Any] = {}

                try:
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            await self._interrupt_prompt(session, prompt_id)
                            execution_error = {
                                "prompt_id": prompt_id,
                                "exception_type": "TimeoutError",
                                "exception_message": f"Execution exceeded timeout of {timeout:.0f}s",
                            }
                            yield {
                                "kind": "ws_event",
                                "event": "execution_error",
                                "data": execution_error,
                            }
                            break

                        try:
                            msg = await asyncio.wait_for(ws.receive(), timeout=min(remaining, 15.0))
                        except asyncio.TimeoutError:
                            _, hist = await self._http_json(session, "GET", f"/history/{prompt_id}", timeout=10.0)
                            if isinstance(hist, dict) and prompt_id in hist:
                                entry = hist[prompt_id]
                                collected_outputs.update(entry.get("outputs", {}))
                                status_str = (entry.get("status") or {}).get("status_str")
                                execution_success = status_str == "success"
                                break
                            continue

                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                parsed = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue

                            ev_type = parsed.get("type")
                            ev_data = parsed.get("data") or {}

                            if ev_type in ("status", "feature_flags", "crystools.monitor"):
                                continue

                            ev_pid = ev_data.get("prompt_id") if isinstance(ev_data, dict) else None
                            if ev_pid is not None and ev_pid != prompt_id:
                                continue

                            yield {"kind": "ws_event", "event": ev_type, "data": ev_data}

                            if ev_type == "executed" and isinstance(ev_data, dict):
                                node_id = ev_data.get("node")
                                node_out = ev_data.get("output")
                                if node_id is not None and isinstance(node_out, dict):
                                    collected_outputs[str(node_id)] = node_out
                            elif ev_type == "execution_success":
                                execution_success = True
                                break
                            elif ev_type == "execution_error":
                                execution_error = ev_data if isinstance(ev_data, dict) else {"message": str(ev_data)}
                                break
                            elif ev_type == "execution_interrupted":
                                execution_interrupted = True
                                break
                            elif ev_type == "executing" and isinstance(ev_data, dict) and ev_data.get("node") is None:
                                execution_success = True
                                break

                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            decoded = decode_binary_ws_message(msg.data)
                            if decoded is not None:
                                yield decoded

                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            execution_error = {
                                "prompt_id": prompt_id,
                                "exception_type": "WebSocketClosed",
                                "exception_message": "Local ComfyUI WebSocket closed unexpectedly",
                            }
                            break
                except asyncio.CancelledError:
                    await self._interrupt_prompt(session, prompt_id)
                    raise

                history_entry: dict[str, Any] = {}
                try:
                    _, hist = await self._http_json(session, "GET", f"/history/{prompt_id}", timeout=10.0)
                    if isinstance(hist, dict) and prompt_id in hist:
                        history_entry = hist[prompt_id]
                except Exception as exc:
                    logger.warning("Failed to fetch final history for %s: %s", prompt_id, exc)

                final_outputs = history_entry.get("outputs") or collected_outputs
                final_meta = history_entry.get("meta") or {}
                final_status = history_entry.get("status") or {
                    "status_str": "success" if execution_success else "error",
                    "completed": execution_success,
                    "messages": [],
                }

                if hasattr(os, "sync"):
                    os.sync()

                yield {
                    "kind": "complete",
                    "prompt_id": prompt_id,
                    "success": execution_success,
                    "interrupted": execution_interrupted,
                    "error": execution_error,
                    "outputs": final_outputs,
                    "meta": final_meta,
                    "status": final_status,
                }

    async def introspect(self, job_input: dict[str, Any]) -> dict[str, Any]:
        """Snapshot ComfyUI schemas, extensions JS, installed packs, and templates to the volume."""
        write_to_volume = bool(job_input.get("write_to_volume", True))
        meta_dir = self.meta_dir

        async with aiohttp.ClientSession() as session:
            endpoints = {
                "object_info": "/object_info",
                "embeddings": "/embeddings",
                "extensions": "/extensions",
                "i18n": "/i18n",
                "workflow_templates": "/workflow_templates",
                "node_replacements": "/node_replacements",
                "global_subgraphs": "/global_subgraphs",
                "system_stats": "/system_stats",
                "models": "/models",
            }
            snapshot: dict[str, Any] = {}
            for key, path in endpoints.items():
                try:
                    code, data = await self._http_json(session, "GET", path, timeout=60.0)
                    snapshot[key] = data if code == 200 else ({} if key != "embeddings" else [])
                except Exception as exc:
                    logger.warning("Introspect failed for %s: %s", path, exc)
                    snapshot[key] = {} if key not in ("embeddings", "extensions", "models") else []

            installed_packs = self.get_installed_packs()
            import_fail_info = self.get_import_fail_info()
            snapshot["installed_nodes"] = installed_packs
            snapshot["import_fail_info"] = import_fail_info

            extension_paths: list[str] = snapshot.get("extensions") or []
            custom_ext_files: dict[str, bytes] = {}
            for ext_path in extension_paths:
                if not isinstance(ext_path, str):
                    continue
                if ext_path.startswith("/extensions/core/"):
                    continue
                try:
                    url = f"{self.comfy_url}{ext_path}"
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15.0)) as resp:
                        if resp.status == 200:
                            rel = ext_path.lstrip("/")
                            custom_ext_files[rel] = await resp.read()
                except Exception as exc:
                    logger.warning("Failed to fetch extension %s: %s", ext_path, exc)

            tar_buf = BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
                for rel_path, raw_bytes in sorted(custom_ext_files.items()):
                    info = tarfile.TarInfo(name=rel_path)
                    info.size = len(raw_bytes)
                    tar.addfile(info, BytesIO(raw_bytes))
            ext_tar_bytes = tar_buf.getvalue()

            manifest = {
                "schema_version": 2,
                "generated_at": int(time.time()),
                "node_count": len(snapshot.get("object_info") or {}),
                "extension_count": len(custom_ext_files),
                "installed_pack_count": len(installed_packs),
                "nodes_revision": self.read_nodes_revision(),
                "comfyui_version": (snapshot.get("system_stats") or {})
                .get("system", {})
                .get("comfyui_version", "unknown"),
            }

            if write_to_volume:
                meta_dir.mkdir(parents=True, exist_ok=True)
                self._atomic_write_json(meta_dir / "manifest.json", manifest)
                for key, value in snapshot.items():
                    self._atomic_write_json(meta_dir / f"{key}.json", value)
                self._atomic_write_bytes(meta_dir / "extensions.tar.gz", ext_tar_bytes)
                if hasattr(os, "sync"):
                    os.sync()

            return {
                "kind": "introspect_complete",
                "manifest": manifest,
                "written_to_volume": write_to_volume,
                "meta_dir": str(meta_dir),
            }

    async def health(self) -> dict[str, Any]:
        async with aiohttp.ClientSession() as session:
            code, stats = await self._http_json(session, "GET", "/system_stats", timeout=10.0)
            return {
                "kind": "health",
                "comfy_ready": code == 200,
                "volume_mounted": self.volume_root.is_dir(),
                "volume_root": str(self.volume_root),
                "nodes_revision": self.read_nodes_revision(),
                "loaded_nodes_revision": self.loaded_nodes_revision,
                "system_stats": stats if code == 200 else None,
            }

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            shutil.move(tmp, str(path))
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @classmethod
    def _atomic_write_json(cls, path: Path, obj: Any) -> None:
        cls._atomic_write_bytes(path, json.dumps(obj, separators=(",", ":")).encode("utf-8"))

    # --- Remote Model Direct Downloader ---

    _ALLOWED_MODEL_HOST_SUFFIXES = (
        "huggingface.co",
        "hf.co",
        "civitai.com",
        "civitai.red",
    )
    _ALLOWED_EXACT_MODEL_URLS = frozenset(
        {
            "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
        }
    )
    _LEGACY_FOLDER_MAP = {
        "unet": "diffusion_models",
        "clip": "text_encoders",
        "t2i_adapter": "controlnet",
        "upscalers": "upscale_models",
    }

    @classmethod
    def _validate_model_url(cls, url: str) -> urllib.parse.ParseResult:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError(f"Unsupported model download URL: {url!r}")
        if url.strip() in cls._ALLOWED_EXACT_MODEL_URLS:
            return parsed
        host = parsed.hostname.lower()
        if host in ("127.0.0.1", "localhost") and os.environ.get("COMFY_REMOTE_ALLOW_LOCAL_MODEL_URL") == "1":
            return parsed
        if parsed.scheme != "https":
            raise ValueError(f"Only HTTPS model download URLs are permitted: {url!r}")
        if not any(host == s or host.endswith("." + s) for s in cls._ALLOWED_MODEL_HOST_SUFFIXES):
            raise ValueError(
                f"Host '{host}' is not on the trusted model download allowlist "
                f"({', '.join(cls._ALLOWED_MODEL_HOST_SUFFIXES)})."
            )
        return parsed

    @classmethod
    def _resolve_model_target(cls, volume_root: Path, directory: str, filename: str) -> tuple[str, str, Path]:
        raw_dir = str(directory or "").strip().strip("/").replace("\\", "/")
        if not raw_dir or ".." in raw_dir.split("/") or raw_dir.startswith("."):
            raise ValueError(f"Invalid model directory: {directory!r}")
        canonical_dir = cls._LEGACY_FOLDER_MAP.get(raw_dir.lower(), raw_dir)
        if not re.match(r"^[A-Za-z0-9_.-]+$", canonical_dir):
            raise ValueError(f"Invalid model directory name: {canonical_dir!r}")

        raw_name = str(filename or "").strip().replace("\\", "/").lstrip("/")
        parts = [p for p in raw_name.split("/") if p]
        if not parts or any(p in (".", "..") or "\x00" in p for p in parts):
            raise ValueError(f"Invalid model filename: {filename!r}")
        rel_name = "/".join(parts)

        models_root = (volume_root / "models").resolve()
        target = (models_root / canonical_dir / rel_name).resolve()
        if models_root not in target.parents:
            raise ValueError(f"Model path escapes volume models directory: {filename!r}")
        return canonical_dir, rel_name, target

    @staticmethod
    def _auth_headers_for_host(
        hostname: str, hf_token: str | None, civitai_token: str | None
    ) -> dict[str, str]:
        host = hostname.lower()
        headers = {"User-Agent": "ComfyUI-Remote-Worker/1.0"}
        if hf_token and (host == "huggingface.co" or host.endswith(".huggingface.co") or host == "hf.co"):
            headers["Authorization"] = f"Bearer {hf_token.strip()}"
        elif civitai_token and (host == "civitai.com" or host.endswith(".civitai.com") or host == "civitai.red"):
            headers["Authorization"] = f"Bearer {civitai_token.strip()}"
        return headers

    async def download_model(self, job_input: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Stream a model file directly onto `/runpod-volume/models/<dir>/<filename>` with resume & progress."""
        url = str(job_input.get("url") or "").strip()
        directory = str(job_input.get("directory") or "").strip()
        filename = str(job_input.get("filename") or "").strip()
        resume = bool(job_input.get("resume", True))
        overwrite = bool(job_input.get("overwrite", False))
        hf_token = str(job_input.get("hf_token") or os.environ.get("HF_TOKEN") or "").strip() or None
        civitai_token = (
            str(job_input.get("civitai_token") or os.environ.get("CIVITAI_API_KEY") or "").strip() or None
        )

        parsed = self._validate_model_url(url)
        canonical_dir, rel_name, target_path = self._resolve_model_target(
            self.volume_root, directory, filename
        )
        target_path.parent.mkdir(parents=True, exist_ok=True)
        rel_key = f"models/{canonical_dir}/{rel_name}"

        lock_safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{canonical_dir}_{rel_name}")[:120]
        lock_path = self.volume_root / "models" / f".dl_{lock_safe}.lock"
        part_path = target_path.with_name(f".{target_path.name}.part")

        with self._volume_lock(lock_path):
            if target_path.is_file() and not overwrite:
                size = target_path.stat().st_size
                yield {
                    "kind": "download_complete",
                    "status": "completed",
                    "directory": canonical_dir,
                    "filename": rel_name,
                    "relative_key": rel_key,
                    "received_bytes": size,
                    "total_bytes": size,
                    "progress": 1.0,
                    "already_existed": True,
                }
                return

            existing_bytes = part_path.stat().st_size if (resume and part_path.is_file()) else 0
            headers = self._auth_headers_for_host(parsed.hostname or "", hf_token, civitai_token)
            if existing_bytes > 0:
                headers["Range"] = f"bytes={existing_bytes}-"

            timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                resp = await session.get(url, headers=headers, allow_redirects=True)
                try:
                    # If Range failed with 416, restart cleanly from byte 0
                    if resp.status == 416 and existing_bytes > 0:
                        await resp.release()
                        existing_bytes = 0
                        headers.pop("Range", None)
                        resp = await session.get(url, headers=headers, allow_redirects=True)

                    if resp.status in (401, 403):
                        host = (parsed.hostname or "").lower()
                        hint = (
                            "This Hugging Face model may be gated — accept its license on Hugging Face and configure HF_TOKEN."
                            if "huggingface" in host or host == "hf.co"
                            else "Authentication required — check your API token for this host."
                        )
                        raise RuntimeError(f"Download unauthorized (HTTP {resp.status}) for {rel_name}: {hint}")
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"Model download failed with HTTP {resp.status} for {url}")

                    resuming = resp.status == 206 and existing_bytes > 0
                    mode = "ab" if resuming else "wb"
                    received = existing_bytes if resuming else 0

                    content_len = resp.headers.get("Content-Length")
                    total_bytes: int | None = None
                    if resp.status == 206:
                        cr = resp.headers.get("Content-Range", "")
                        m_cr = re.search(r"/(\d+)$", cr)
                        if m_cr:
                            total_bytes = int(m_cr.group(1))
                        elif content_len and content_len.isdigit():
                            total_bytes = received + int(content_len)
                    elif content_len and content_len.isdigit():
                        total_bytes = int(content_len)

                    yield {
                        "kind": "download_progress",
                        "status": "downloading",
                        "directory": canonical_dir,
                        "filename": rel_name,
                        "received_bytes": received,
                        "total_bytes": total_bytes,
                        "progress": (received / total_bytes) if (total_bytes and total_bytes > 0) else None,
                    }

                    last_emit_ts = time.monotonic()
                    last_emit_bytes = received
                    chunk_size = 1024 * 1024  # 1 MiB

                    with part_path.open(mode) as fh:
                        async for chunk in resp.content.iter_chunked(chunk_size):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            received += len(chunk)
                            now = time.monotonic()
                            if (now - last_emit_ts) >= 0.5 or (received - last_emit_bytes) >= 8 * 1024 * 1024:
                                last_emit_ts = now
                                last_emit_bytes = received
                                yield {
                                    "kind": "download_progress",
                                    "status": "downloading",
                                    "directory": canonical_dir,
                                    "filename": rel_name,
                                    "received_bytes": received,
                                    "total_bytes": total_bytes,
                                    "progress": (received / total_bytes)
                                    if (total_bytes and total_bytes > 0)
                                    else None,
                                }
                        fh.flush()
                        os.fsync(fh.fileno())
                finally:
                    resp.release()

            os.replace(part_path, target_path)
            if hasattr(os, "sync"):
                os.sync()

            final_size = target_path.stat().st_size
            yield {
                "kind": "download_complete",
                "status": "completed",
                "directory": canonical_dir,
                "filename": rel_name,
                "relative_key": rel_key,
                "received_bytes": final_size,
                "total_bytes": final_size,
                "progress": 1.0,
                "already_existed": False,
            }


_process_manager = ComfyProcessManager() if COMFY_MANAGED_PROCESS else None
_default_bridge = ComfyWorkerBridge(process_manager=_process_manager)


async def handler(job: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    """RunPod Serverless async generator handler."""
    job_input = job.get("input") or {}
    mode = str(job_input.get("mode", "execute")).lower()

    # Model downloads write directly onto /runpod-volume/models/ and do NOT need
    # headless ComfyUI booted first — skip ComfyUI startup for instant streaming.
    if mode == "download_model":
        async for chunk in _default_bridge.download_model(job_input):
            yield chunk
        return

    if _process_manager is not None:
        await _process_manager.start()

    if mode == "health":
        yield await _default_bridge.health()
        return

    if mode == "introspect":
        yield await _default_bridge.introspect(job_input)
        return

    if mode == "manage_nodes":
        async for chunk in _default_bridge.manage_nodes(job_input):
            yield chunk
        return

    if mode == "execute":
        async for chunk in _default_bridge.execute_prompt(job_input):
            yield chunk
        return

    yield {
        "kind": "error",
        "error": f"Unknown job mode: {mode!r}. Expected 'execute', 'download_model', 'manage_nodes', 'introspect', or 'health'.",
    }


if __name__ == "__main__":
    import runpod

    # Note: Do NOT spawn ComfyUI via a temporary `asyncio.run(...)` before
    # `runpod.serverless.start()`. Closing that throwaway event loop cancels the
    # stdout reader task and breaks ComfyUI's pipe, and any startup failure would
    # crash-loop the container before RunPod captures logs. Instead, `handler()`
    # lazily ensures `_process_manager.start()` on RunPod's active event loop
    # and reuses the running ComfyUI process across all subsequent jobs.
    runpod.serverless.start(
        {
            "handler": handler,
            "return_aggregate_stream": True,
        }
    )
