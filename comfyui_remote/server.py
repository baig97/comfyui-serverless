"""Production aiohttp local server implementing ComfyUI's frontend HTTP & WebSocket API.

Serves `comfyui-frontend-package` locally with SQLite assets explicitly disabled
(`"assets": false`), proxies execution to RunPod Serverless, and syncs models,
metadata, inputs, and outputs through RunPod's Network Volume S3 API.
"""

from __future__ import annotations

import asyncio
import collections
import importlib.metadata
import importlib.resources
import ipaddress
import json
import logging
import os
import platform
import socket
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from comfyui_remote import __version__
from comfyui_remote.config import DEFAULT_MODEL_FOLDERS, RemoteConfig
from comfyui_remote.executor import RemoteExecutor
from comfyui_remote.jobs import JobStatus, get_all_jobs, get_job_by_id, validate_job_id
from comfyui_remote.local_extensions import LocalExtensionsService
from comfyui_remote.media import MediaManager
from comfyui_remote.metadata_sync import MetadataSyncService
from comfyui_remote.model_downloader import RemoteModelDownloader
from comfyui_remote.node_manager import LocalNodeManager
from comfyui_remote.operations import OperationsStore
from comfyui_remote.protocol import (
    encode_binary_preview,
    encode_binary_preview_with_metadata,
)
from comfyui_remote.runpod_client import RunPodClient
from comfyui_remote.runpod_control import RunPodControlClient
from comfyui_remote.setup_manager import SetupManager
from comfyui_remote.state_store import HistoryStore
from comfyui_remote.storage import StorageBackend, create_storage_backend
from comfyui_remote.user_data import LocalUserManager, user_css_file_response

logger = logging.getLogger(__name__)

# Minimal valid default workflow served by GET /default_workflow
DEFAULT_WORKFLOW: dict[str, Any] = {
    "id": "comfyui-remote-default",
    "revision": 0,
    "last_node_id": 9,
    "last_link_id": 9,
    "nodes": [
        {
            "id": 4,
            "type": "CheckpointLoaderSimple",
            "pos": [26, 474],
            "size": [315, 98],
            "outputs": [
                {"name": "MODEL", "type": "MODEL", "links": [1]},
                {"name": "CLIP", "type": "CLIP", "links": [3, 5]},
                {"name": "VAE", "type": "VAE", "links": [8]},
            ],
            "widgets_values": [""],
        },
        {
            "id": 6,
            "type": "CLIPTextEncode",
            "pos": [415, 186],
            "size": [422, 164],
            "inputs": [{"name": "clip", "type": "CLIP", "link": 3}],
            "outputs": [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [4]}],
            "widgets_values": ["beautiful scenery nature glass bottle landscape, purple galaxy bottle"],
        },
        {
            "id": 7,
            "type": "CLIPTextEncode",
            "pos": [413, 389],
            "size": [425, 180],
            "inputs": [{"name": "clip", "type": "CLIP", "link": 5}],
            "outputs": [{"name": "CONDITIONING", "type": "CONDITIONING", "links": [6]}],
            "widgets_values": ["text, watermark"],
        },
        {
            "id": 5,
            "type": "EmptyLatentImage",
            "pos": [473, 609],
            "size": [315, 106],
            "outputs": [{"name": "LATENT", "type": "LATENT", "links": [2]}],
            "widgets_values": [512, 512, 1],
        },
        {
            "id": 3,
            "type": "KSampler",
            "pos": [863, 186],
            "size": [315, 262],
            "inputs": [
                {"name": "model", "type": "MODEL", "link": 1},
                {"name": "positive", "type": "CONDITIONING", "link": 4},
                {"name": "negative", "type": "CONDITIONING", "link": 6},
                {"name": "latent_image", "type": "LATENT", "link": 2},
            ],
            "outputs": [{"name": "LATENT", "type": "LATENT", "links": [7]}],
            "widgets_values": [156680208700286, "randomize", 20, 8, "euler", "normal", 1],
        },
        {
            "id": 8,
            "type": "VAEDecode",
            "pos": [1209, 188],
            "size": [210, 46],
            "inputs": [
                {"name": "samples", "type": "LATENT", "link": 7},
                {"name": "vae", "type": "VAE", "link": 8},
            ],
            "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [9]}],
        },
        {
            "id": 9,
            "type": "SaveImage",
            "pos": [1451, 189],
            "size": [210, 270],
            "inputs": [{"name": "images", "type": "IMAGE", "link": 9}],
            "widgets_values": ["ComfyUI"],
        },
    ],
    "links": [
        [1, 4, 0, 3, 0, "MODEL"],
        [2, 5, 0, 3, 3, "LATENT"],
        [3, 4, 1, 6, 0, "CLIP"],
        [4, 6, 0, 3, 1, "CONDITIONING"],
        [5, 4, 1, 7, 0, "CLIP"],
        [6, 7, 0, 3, 2, "CONDITIONING"],
        [7, 3, 0, 8, 0, "LATENT"],
        [8, 4, 2, 8, 1, "VAE"],
        [9, 8, 0, 9, 0, "IMAGE"],
    ],
    "groups": [],
    "config": {},
    "extra": {},
    "version": 0.4,
}


class RingBufferLogHandler(logging.Handler):
    """Captures recent log lines for ComfyUI's /internal/logs drawer."""

    def __init__(self, maxlen: int = 500) -> None:
        super().__init__()
        self.entries: collections.deque[dict[str, str]] = collections.deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) + "\n"
            ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
            self.entries.append({"t": ts, "m": msg})
        except Exception:
            pass


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        return any(ipaddress.ip_address(info[4][0]).is_loopback for info in infos)
    except OSError:
        return False


def create_cors_middleware(allowed_origin: str):
    @web.middleware
    async def cors_middleware(request: web.Request, handler):
        response = web.Response() if request.method == "OPTIONS" else await handler(request)
        response.headers["Access-Control-Allow-Origin"] = allowed_origin
        response.headers["Access-Control-Allow-Methods"] = "POST, GET, DELETE, PUT, OPTIONS, PATCH"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Allow-Credentials"] = "true"
        return response

    return cors_middleware


def create_origin_only_middleware():
    @web.middleware
    async def origin_only_middleware(request: web.Request, handler):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return web.Response(status=403)
        if "Host" in request.headers and "Origin" in request.headers:
            host_domain = request.headers["Host"].lower()
            parsed = urllib.parse.urlparse(request.headers["Origin"])
            origin_domain = parsed.netloc.lower()
            host_parsed = urllib.parse.urlsplit("//" + host_domain)
            if parsed.port is None:
                host_domain = host_parsed.hostname or host_domain
            if host_parsed.port is None:
                origin_domain = parsed.hostname or origin_domain
            if (
                _is_loopback(host_parsed.hostname)
                and host_domain
                and origin_domain
                and host_domain != origin_domain
            ):
                return web.Response(status=403)
        if request.method == "OPTIONS":
            return web.Response()
        return await handler(request)

    return origin_only_middleware


def resolve_frontend_root(explicit_root: str | None = None) -> Path:
    if explicit_root:
        path = Path(explicit_root).expanduser().resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"Configured frontend_root does not exist: {path}")
        return path
    import comfyui_frontend_package

    static_dir = Path(str(importlib.resources.files(comfyui_frontend_package) / "static"))
    if not static_dir.is_dir():
        raise FileNotFoundError(f"comfyui-frontend-package static dir missing: {static_dir}")
    return static_dir


def resolve_templates_root() -> Path | None:
    try:
        import comfyui_workflow_templates

        if hasattr(comfyui_workflow_templates, "get_asset_path"):
            return None  # Handled via package helper if available
        candidate = Path(str(importlib.resources.files(comfyui_workflow_templates) / "templates"))
        return candidate if candidate.is_dir() else None
    except Exception:
        return None


def resolve_embedded_docs_root() -> Path | None:
    try:
        import comfyui_embedded_docs

        candidate = Path(str(importlib.resources.files(comfyui_embedded_docs) / "docs"))
        return candidate if candidate.is_dir() else None
    except Exception:
        return None


def _installed_pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


class ComfyRemoteServer:
    """Production local ComfyUI server backed by RunPod Serverless."""

    def __init__(
        self,
        config: RemoteConfig,
        storage: StorageBackend | None = None,
        runpod_client: RunPodClient | None = None,
        control_client: RunPodControlClient | None = None,
    ) -> None:
        self.config = config
        self.config.server.ensure_directories()

        self.boot_id = uuid.uuid4().hex
        self.web_root = resolve_frontend_root(config.server.frontend_root)
        self.builtin_extensions_dir = (Path(__file__).resolve().parent / "web_extensions").resolve()
        self.storage: StorageBackend = storage or create_storage_backend(config.volume)
        self.runpod: RunPodClient = runpod_client or RunPodClient(config.runpod)
        self.control: RunPodControlClient = control_client or RunPodControlClient(config.runpod)
        self.history_store = HistoryStore(config.server.db_path)
        self.user_manager = LocalUserManager(config.server.user_dir)
        self.metadata = MetadataSyncService(config, self.storage, self.runpod)
        self.media = MediaManager(
            config,
            self.storage,
            on_input_changed=self.metadata.invalidate_input_cache,
        )
        self.sockets: dict[str, web.WebSocketResponse] = {}
        self.sockets_metadata: dict[str, dict[str, Any]] = {}
        self.log_subscribers: set[str] = set()
        self.node_manager = LocalNodeManager(
            config=config,
            runpod_client=self.runpod,
            metadata=self.metadata,
            ws_sink=self,
            on_reboot=self._handle_soft_reboot,
            log_subscribers=self.log_subscribers,
        )
        self.executor = RemoteExecutor(
            config=config,
            runpod_client=self.runpod,
            media_manager=self.media,
            history_store=self.history_store,
            ws_broadcaster=self,
            node_manager=self.node_manager,
        )
        self.model_downloader = RemoteModelDownloader(
            config=config,
            storage=self.storage,
            runpod_client=self.runpod,
            metadata=self.metadata,
            control_client=self.control,
        )
        self.ops_store = OperationsStore(config.server.data_dir / "active_ops.json")
        self.setup_manager = SetupManager(
            get_config=lambda: self.config,
            get_storage=lambda: self.storage,
            get_runpod=lambda: self.runpod,
            get_control=lambda: self.control,
            get_metadata=lambda: self.metadata,
            on_reconfigure=self.reconfigure,
            on_soft_reboot=self._handle_soft_reboot,
            ops_store=self.ops_store,
        )
        self.local_extensions = LocalExtensionsService(
            get_config=lambda: self.config,
            get_storage=lambda: self.storage,
            get_metadata=lambda: self.metadata,
            get_node_manager=lambda: self.node_manager,
            get_control=lambda: self.control,
            ops_store=self.ops_store,
            on_soft_reboot=self._handle_soft_reboot,
        )
        self.log_handler = RingBufferLogHandler(maxlen=500)
        self.log_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logging.getLogger("comfyui_remote").addHandler(self.log_handler)

        middlewares = [
            create_cors_middleware(config.server.cors_origin)
            if config.server.cors_origin
            else create_origin_only_middleware()
        ]
        self.app = web.Application(
            client_max_size=config.server.max_upload_bytes,
            middlewares=middlewares,
        )
        self.app.on_startup.append(self._on_startup)
        self.app.on_cleanup.append(self._on_cleanup)
        self._register_routes()

    def get_server_features(self) -> dict[str, Any]:
        features: dict[str, Any] = {
            "supports_preview_metadata": True,
            "supports_progress_text_metadata": True,
            "supports_model_type_tags": False,
            "max_upload_size": self.config.server.max_upload_bytes,
            "node_replacements": True,
            "assets": False,  # Explicitly disabled everywhere per design
            "asset_management": False,
            "asset_folders": False,
            "asset_search": False,
            "show_signin_button": False,
            "enable_telemetry": False,
            "deploy_to_cloud": False,
            "server_boot_id": self.boot_id,
            "comfyui_remote": True,
        }
        if self.config.server.enable_manager:
            features["extension"] = {
                "manager": {
                    "supports_v4": True,
                    "supports_csrf_post": True,
                }
            }
        return features

    async def _handle_soft_reboot(self) -> None:
        """Rotate boot_id and notify connected browsers so they reload object_info & extensions."""
        self.boot_id = uuid.uuid4().hex
        await self.send_json("feature_flags", self.get_server_features(), None)

    async def reconfigure(self, updates: dict[str, Any]) -> None:
        """Hot-swap RunPod and S3 storage clients in-place after Setup Wizard changes."""
        merged = self.config.model_dump()
        for section, vals in updates.items():
            if isinstance(vals, dict) and section in merged and isinstance(merged[section], dict):
                merged[section].update(vals)
        new_cfg = RemoteConfig.model_validate(merged)
        self.config = new_cfg

        if "runpod" in updates:
            old_rp = self.runpod
            old_ctrl = self.control
            self.runpod = RunPodClient(new_cfg.runpod)
            self.control = RunPodControlClient(new_cfg.runpod)
            await old_rp.close()
            await old_ctrl.close()

        if "volume" in updates:
            self.storage = create_storage_backend(new_cfg.volume)

        self.metadata.config = new_cfg
        self.metadata.storage = self.storage
        self.metadata.runpod_client = self.runpod
        self.metadata.invalidate_model_cache()
        self.metadata.invalidate_input_cache()

        self.media.config = new_cfg
        self.media.storage = self.storage

        self.node_manager.config = new_cfg
        self.node_manager.runpod = self.runpod

        self.executor.config = new_cfg
        self.executor.runpod = self.runpod

        self.model_downloader.reconfigure(
            config=new_cfg,
            storage=self.storage,
            runpod_client=self.runpod,
            metadata=self.metadata,
            control_client=self.control,
        )

    # --- WSBroadcaster implementation ---

    async def send_json(self, event: str, data: Any, sid: str | None = None) -> None:
        message = {"type": event, "data": data}
        targets = (
            [self.sockets[sid]]
            if sid and sid in self.sockets
            else list(self.sockets.values())
        )
        for ws in targets:
            if ws.closed:
                continue
            try:
                await ws.send_json(message)
            except Exception as exc:
                logger.debug("WS send_json error: %s", exc)

    async def send_preview(
        self,
        image_bytes: bytes,
        image_type: str,
        metadata: dict[str, Any] | None,
        sid: str | None = None,
    ) -> None:
        target_ids = [sid] if sid and sid in self.sockets else list(self.sockets.keys())
        for target_sid in target_ids:
            ws = self.sockets.get(target_sid)
            if ws is None or ws.closed:
                continue
            client_flags = self.sockets_metadata.get(target_sid, {}).get("feature_flags", {})
            wants_meta = bool(client_flags.get("supports_preview_metadata", False))
            frame = (
                encode_binary_preview_with_metadata(image_bytes, metadata, image_type)
                if wants_meta
                else encode_binary_preview(image_bytes, image_type)
            )
            try:
                await ws.send_bytes(frame)
            except Exception as exc:
                logger.debug("WS send_preview error: %s", exc)

    # --- Lifecycle hooks ---

    async def _on_startup(self, app: web.Application) -> None:
        await self.executor.start()
        if self.runpod.configured:
            try:
                resumed = await self.local_extensions.resume_active_ops()
                if resumed:
                    logger.info("Resumed %d in-flight local extension install(s) from active_ops.json", resumed)
            except Exception as exc:
                logger.warning("Failed resuming active local extension ops: %s", exc)
        if self.config.server.auto_sync_on_startup and self.storage.configured:
            skip_reason: str | None = None
            if (
                not self.config.volume.local_volume_root
                and self.config.runpod.api_key
                and self.config.volume.volume_id
            ):
                try:
                    volumes = await self.control.list_network_volumes()
                    vol_ids = {v["id"] for v in volumes}
                    if self.config.volume.volume_id not in vol_ids:
                        skip_reason = (
                            f"Configured Network Volume '{self.config.volume.volume_id}' was not found on RunPod; "
                            "skipping startup S3 sync (open the UI to reconcile in the Setup Wizard)."
                        )
                except Exception as exc:
                    logger.debug("Startup RunPod volume check skipped: %s", exc)

            if skip_reason:
                logger.warning(skip_reason)
                return

            try:
                summary = await self.metadata.sync_from_volume(force=True)
                logger.info("Startup volume sync complete: %s", summary)
            except Exception as exc:
                logger.warning("Startup volume sync failed (continuing with local cache): %s", exc)

    async def _on_cleanup(self, app: web.Application) -> None:
        await self.executor.stop()
        await self.node_manager.stop()
        await self.local_extensions.stop()
        await self.model_downloader.stop()
        for ws in list(self.sockets.values()):
            if not ws.closed:
                await ws.close()
        self.sockets.clear()
        self.sockets_metadata.clear()
        self.log_subscribers.clear()
        await self.runpod.close()
        await self.control.close()
        await self.setup_manager.close()
        self.history_store.close()
        logging.getLogger("comfyui_remote").removeHandler(self.log_handler)

    # --- Route registration ---

    def _register_routes(self) -> None:
        routes = web.RouteTableDef()

        @routes.get("/ws")
        async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse(heartbeat=30.0)
            await ws.prepare(request)
            sid = request.rel_url.query.get("clientId") or uuid.uuid4().hex
            self.sockets[sid] = ws
            self.sockets_metadata[sid] = {"feature_flags": {}}

            try:
                await self.send_json(
                    "status",
                    {"status": self.executor.get_queue_info(), "sid": sid},
                    sid,
                )
                active_node = self.executor.get_active_node_for_client(sid)
                if active_node is not None:
                    await self.send_json("executing", {"node": active_node}, sid)

                first_message = True
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                            if first_message and data.get("type") == "feature_flags":
                                self.sockets_metadata[sid]["feature_flags"] = data.get("data") or {}
                                await self.send_json(
                                    "feature_flags", self.get_server_features(), sid
                                )
                            first_message = False
                        except json.JSONDecodeError:
                            logger.debug("Ignoring invalid JSON from WS client %s", sid)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        logger.debug("WS closed with exception: %s", ws.exception())
            finally:
                if self.sockets.get(sid) is ws:
                    self.sockets.pop(sid, None)
                    self.sockets_metadata.pop(sid, None)
                    self.log_subscribers.discard(sid)
            return ws

        @routes.get("/")
        @routes.get("/index.html")
        async def get_root(request: web.Request) -> web.StreamResponse:
            index_path = self.web_root / "index.html"
            html = index_path.read_text(encoding="utf-8")
            bridge_tag = '<script src="/extensions/comfyui_remote/remote_host_bridge.js"></script>'
            if bridge_tag not in html:
                if "<head>" in html:
                    html = html.replace("<head>", f"<head>\n    {bridge_tag}", 1)
                else:
                    html = f"{bridge_tag}\n{html}"
            return web.Response(
                text=html,
                content_type="text/html",
                headers={
                    "Cache-Control": "no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )

        @routes.get("/health")
        async def get_health(request: web.Request) -> web.Response:
            return web.json_response({"status": "ok", "version": __version__})

        @routes.get("/features")
        async def get_features(request: web.Request) -> web.Response:
            return web.json_response(self.get_server_features())

        @routes.get("/default_workflow")
        async def get_default_workflow(request: web.Request) -> web.Response:
            return web.json_response(
                DEFAULT_WORKFLOW, headers={"Cache-Control": "no-cache"}
            )

        @routes.get("/system_stats")
        async def get_system_stats(request: web.Request) -> web.Response:
            remote_stats = self.metadata.get_remote_system_stats() or {}
            remote_sys = remote_stats.get("system") or {}
            remote_devices = remote_stats.get("devices") or [
                {
                    "name": "RunPod Serverless GPU (remote)",
                    "type": "cuda",
                    "index": 0,
                    "vram_total": 0,
                    "vram_free": 0,
                    "torch_vram_total": 0,
                    "torch_vram_free": 0,
                }
            ]
            fe_ver = _installed_pkg_version("comfyui-frontend-package")
            tpl_ver = _installed_pkg_version("comfyui-workflow-templates")
            argv = list(sys.argv)
            if self.config.server.enable_manager and "--enable-manager" not in argv:
                argv.append("--enable-manager")
            stats = {
                "system": {
                    "os": sys.platform,
                    "ram_total": remote_sys.get("ram_total", 0),
                    "ram_free": remote_sys.get("ram_free", 0),
                    "comfyui_version": remote_sys.get("comfyui_version", f"remote-{__version__}"),
                    "required_frontend_version": fe_ver,
                    "installed_templates_version": tpl_ver,
                    "required_templates_version": tpl_ver,
                    "python_version": platform.python_version(),
                    "pytorch_version": remote_sys.get("pytorch_version", "remote-serverless"),
                    "embedded_python": False,
                    "argv": argv,
                },
                "devices": remote_devices,
            }
            return web.json_response(stats)

        @routes.get("/embeddings")
        async def get_embeddings(request: web.Request) -> web.Response:
            return web.json_response(await self.metadata.get_embeddings())

        @routes.get("/models")
        async def list_model_types(request: web.Request) -> web.Response:
            return web.json_response(await self.metadata.get_model_types())

        @routes.get("/models/{folder}")
        async def get_models(request: web.Request) -> web.Response:
            folder = request.match_info.get("folder", "")
            files = await self.metadata.get_model_filenames(folder)
            if files is None:
                return web.Response(status=404)
            return web.json_response(files)

        @routes.get("/experiment/models")
        async def get_experiment_models(request: web.Request) -> web.Response:
            out = []
            for name, (subdirs, exts) in DEFAULT_MODEL_FOLDERS.items():
                if name in ("configs", "custom_nodes"):
                    continue
                out.append(
                    {
                        "name": name,
                        "folders": [f"/runpod-volume/models/{sd}" for sd in subdirs],
                        "extensions": sorted(exts),
                    }
                )
            return web.json_response(out)

        @routes.get("/experiment/models/{folder}")
        async def get_experiment_folder_models(request: web.Request) -> web.Response:
            folder = request.match_info.get("folder", "")
            entries = await self.metadata.get_model_entries(folder)
            if entries is None:
                return web.Response(status=404)
            return web.json_response(entries)

        @routes.get("/extensions")
        async def get_extensions(request: web.Request) -> web.Response:
            return web.json_response(self.metadata.get_extensions_list(self.web_root))

        @routes.get("/object_info")
        async def get_object_info(request: web.Request) -> web.Response:
            return web.json_response(await self.metadata.get_object_info())

        @routes.get("/object_info/{node_class}")
        async def get_object_info_node(request: web.Request) -> web.Response:
            node_class = request.match_info.get("node_class")
            return web.json_response(await self.metadata.get_object_info(node_class))

        @routes.get("/i18n")
        async def get_i18n(request: web.Request) -> web.Response:
            return web.json_response(self.metadata.get_i18n())

        @routes.get("/workflow_templates")
        async def get_workflow_templates(request: web.Request) -> web.Response:
            return web.json_response(self.metadata.get_workflow_templates())

        @routes.get("/node_replacements")
        async def get_node_replacements(request: web.Request) -> web.Response:
            return web.json_response(self.metadata.get_node_replacements())

        @routes.get("/global_subgraphs")
        async def get_global_subgraphs(request: web.Request) -> web.Response:
            return web.json_response(self.metadata.get_global_subgraphs())

        @routes.get("/global_subgraphs/{id}")
        async def get_global_subgraph(request: web.Request) -> web.Response:
            sg_id = request.match_info.get("id", "")
            return web.json_response(self.metadata.get_global_subgraphs().get(sg_id))

        # --- Media routes ---

        @routes.post("/upload/image")
        async def upload_image(request: web.Request) -> web.Response:
            return await self.media.handle_upload_image(request, mask_mode=False)

        @routes.post("/upload/mask")
        async def upload_mask(request: web.Request) -> web.Response:
            return await self.media.handle_upload_image(request, mask_mode=True)

        @routes.get("/view")
        async def view_image(request: web.Request) -> web.StreamResponse:
            return await self.media.handle_view(request)

        @routes.get("/view_metadata/{folder_name}")
        async def view_metadata(request: web.Request) -> web.Response:
            # Avoid downloading multi-GB safetensors headers locally
            return web.Response(status=404)

        # --- Queue, Prompt, History, Interrupt, Free ---

        @routes.get("/prompt")
        async def get_prompt(request: web.Request) -> web.Response:
            return web.json_response(self.executor.get_queue_info())

        @routes.post("/prompt")
        async def post_prompt(request: web.Request) -> web.Response:
            try:
                json_data = await request.json()
            except json.JSONDecodeError:
                return web.json_response(
                    {
                        "error": {
                            "type": "invalid_json",
                            "message": "Request body must be valid JSON",
                            "details": "",
                            "extra_info": {},
                        },
                        "node_errors": {},
                    },
                    status=400,
                )
            status_code, body = await self.executor.enqueue_prompt(json_data)
            return web.json_response(body, status=status_code)

        @routes.get("/queue")
        async def get_queue(request: web.Request) -> web.Response:
            running, queued = self.executor.get_current_queue()
            return web.json_response({"queue_running": running, "queue_pending": queued})

        @routes.post("/queue")
        async def post_queue(request: web.Request) -> web.Response:
            json_data = await request.json()
            if json_data.get("clear"):
                await self.executor.clear_queue()
            for pid in json_data.get("delete") or []:
                await self.executor.delete_pending(str(pid))
            return web.Response(status=200)

        @routes.post("/interrupt")
        async def post_interrupt(request: web.Request) -> web.Response:
            try:
                json_data = await request.json()
            except Exception:
                json_data = {}
            prompt_id = json_data.get("prompt_id") if isinstance(json_data, dict) else None
            await self.executor.interrupt(prompt_id)
            return web.Response(status=200)

        @routes.post("/free")
        async def post_free(request: web.Request) -> web.Response:
            # Serverless workers manage their own lifecycle; acknowledge cleanly.
            return web.Response(status=200)

        @routes.get("/history")
        async def get_history(request: web.Request) -> web.Response:
            max_items_raw = request.rel_url.query.get("max_items")
            offset_raw = request.rel_url.query.get("offset")
            max_items = int(max_items_raw) if max_items_raw is not None else None
            offset = int(offset_raw) if offset_raw is not None else -1
            return web.json_response(self.history_store.get(max_items=max_items, offset=offset))

        @routes.get("/history/{prompt_id}")
        async def get_history_prompt(request: web.Request) -> web.Response:
            prompt_id = request.match_info.get("prompt_id")
            return web.json_response(self.history_store.get(prompt_id=prompt_id))

        @routes.post("/history")
        async def post_history(request: web.Request) -> web.Response:
            json_data = await request.json()
            if json_data.get("clear"):
                self.history_store.clear()
            for pid in json_data.get("delete") or []:
                self.history_store.delete(str(pid))
            return web.Response(status=200)

        # --- Unified Jobs API (registered under /api/jobs) ---

        @routes.get("/jobs")
        async def list_jobs(request: web.Request) -> web.Response:
            q = request.rel_url.query
            status_param = q.get("status")
            status_filter = None
            if status_param:
                status_filter = [s.strip().lower() for s in status_param.split(",") if s.strip()]
                invalid = [s for s in status_filter if s not in JobStatus.ALL]
                if invalid:
                    return web.json_response(
                        {"error": f"Invalid status value(s): {', '.join(invalid)}"}, status=400
                    )

            sort_by = q.get("sort_by", "created_at").lower()
            if sort_by not in ("created_at", "execution_duration"):
                return web.json_response(
                    {"error": "sort_by must be 'created_at' or 'execution_duration'"}, status=400
                )

            sort_order = q.get("sort_order", "desc").lower()
            if sort_order not in ("asc", "desc"):
                return web.json_response(
                    {"error": "sort_order must be 'asc' or 'desc'"}, status=400
                )

            limit: int | None = None
            if "limit" in q:
                try:
                    limit = int(q["limit"])
                    if limit <= 0:
                        return web.json_response({"error": "limit must be positive"}, status=400)
                except ValueError:
                    return web.json_response({"error": "limit must be an integer"}, status=400)

            offset = 0
            if "offset" in q:
                try:
                    offset = max(0, int(q["offset"]))
                except ValueError:
                    return web.json_response({"error": "offset must be an integer"}, status=400)

            running, queued = self.executor.get_current_queue()
            history = self.history_store.get()
            jobs, total = get_all_jobs(
                running,
                queued,
                history,
                status_filter=status_filter,
                workflow_id=q.get("workflow_id"),
                sort_by=sort_by,
                sort_order=sort_order,
                limit=limit,
                offset=offset,
            )
            return web.json_response(
                {
                    "jobs": jobs,
                    "pagination": {
                        "offset": offset,
                        "limit": limit,
                        "total": total,
                        "has_more": (offset + len(jobs)) < total,
                    },
                }
            )

        @routes.get("/jobs/{job_id}")
        async def get_single_job(request: web.Request) -> web.Response:
            job_id = request.match_info.get("job_id", "")
            running, queued = self.executor.get_current_queue()
            history = self.history_store.get(prompt_id=job_id)
            job = get_job_by_id(job_id, running, queued, history)
            if job is None:
                return web.json_response({"error": "Job not found"}, status=404)
            return web.json_response(job)

        @routes.post("/jobs/{job_id}/cancel")
        async def cancel_single_job(request: web.Request) -> web.Response:
            job_id = request.match_info.get("job_id", "")
            cancelled = await self.executor.cancel_job(job_id)
            return web.json_response({"cancelled": cancelled})

        @routes.post("/jobs/cancel")
        async def cancel_batch_jobs(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except json.JSONDecodeError:
                return web.json_response({"error": "Request body must be valid JSON"}, status=400)
            job_ids = body.get("job_ids") if isinstance(body, dict) else None
            if not isinstance(job_ids, list):
                return web.json_response({"error": "job_ids must be a list"}, status=400)
            invalid = []
            for jid in job_ids:
                try:
                    validate_job_id(jid)
                except ValueError:
                    invalid.append(jid if isinstance(jid, str) else repr(jid))
            if invalid:
                return web.json_response(
                    {"error": "job_ids contains invalid id(s)", "invalid_ids": invalid},
                    status=400,
                )
            any_cancelled = False
            for jid in job_ids:
                if await self.executor.cancel_job(jid):
                    any_cancelled = True
            return web.json_response({"cancelled": any_cancelled})

        # --- UserManager & AppSettings routes ---
        self.user_manager.add_routes(routes)

        # --- ComfyUI-Manager v4 custom node management routes ---
        manager_routes = web.RouteTableDef()
        if self.config.server.enable_manager:
            self.node_manager.add_routes(manager_routes)

        # --- Interactive Setup Checklist & Dynamic Provisioning routes ---
        # Setup wizard & remote model download routes
        self.model_downloader.add_routes(routes)
        self.setup_manager.add_routes(routes)
        self.local_extensions.add_routes(routes)

        # --- ComfyUI Remote management endpoints ---

        @routes.get("/remote/status")
        async def remote_status(request: web.Request) -> web.Response:
            storage_health = await self.storage.health_check()
            runpod_health: dict[str, Any] = {"configured": self.runpod.configured}
            if self.runpod.configured:
                try:
                    runpod_health["endpoint"] = await self.runpod.health()
                    runpod_health["ok"] = True
                except Exception as exc:
                    runpod_health["ok"] = False
                    runpod_health["error"] = str(exc)
            return web.json_response(
                {
                    "version": __version__,
                    "assets_enabled": False,
                    "storage": storage_health,
                    "runpod": runpod_health,
                    "metadata": {
                        "has_remote_snapshot": self.metadata.has_remote_snapshot(),
                        "manifest": self.metadata.get_manifest(),
                        "nodes_revision": self.metadata.get_nodes_revision(),
                        "installed_pack_count": len(self.metadata.get_installed_nodes()),
                    },
                    "manager": {
                        "enabled": self.config.server.enable_manager,
                        "auto_install_missing_nodes": self.config.server.auto_install_missing_nodes,
                        "queue": self.node_manager.get_queue_status(),
                    },
                    "queue": self.executor.get_queue_info(),
                }
            )

        @routes.post("/remote/sync")
        async def remote_sync(request: web.Request) -> web.Response:
            result = await self.metadata.sync_from_volume(force=True)
            return web.json_response({"ok": True, **result})

        @routes.post("/remote/introspect")
        async def remote_introspect(request: web.Request) -> web.Response:
            try:
                result = await self.metadata.trigger_remote_introspect()
                return web.json_response({"ok": True, **result})
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=502)

        # Mount all routes under BOTH `/api/...` and legacy unprefixed `/...` (matching ComfyUI server.py)
        api_routes = web.RouteTableDef()
        for route in routes:
            if isinstance(route, web.RouteDef) and route.path not in ("/", "/index.html", "/ws", "/health"):
                api_routes.route(route.method, "/api" + route.path)(route.handler, **route.kwargs)

        # ComfyUI-Manager v4 frontend calls `/api/v2/...` (and legacy `/v2/...`, `/api/...`, `/...`)
        manager_prefixed = web.RouteTableDef()
        for route in manager_routes:
            if isinstance(route, web.RouteDef):
                for prefix in ("/api/v2", "/v2", "/api", ""):
                    manager_prefixed.route(route.method, prefix + route.path)(
                        route.handler, **route.kwargs
                    )

        self.app.add_routes(api_routes)
        self.app.add_routes(routes)
        self.app.add_routes(manager_prefixed)

        # Disabled Assets API routes MUST live ONLY under /api/assets* so they never
        # shadow Vite's static frontend JS/CSS bundles served from /assets/*!
        async def _assets_disabled(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "code": "SERVICE_DISABLED",
                    "message": "Assets system is disabled in ComfyUI Remote.",
                },
                status=503,
            )

        self.app.add_routes(
            [
                web.get("/api/assets", _assets_disabled),
                web.get("/api/assets/{tail:.*}", _assets_disabled),
                web.post("/api/assets", _assets_disabled),
            ]
        )

        # --- /internal/* routes ---
        internal_app = web.Application()
        internal_routes = web.RouteTableDef()

        @internal_routes.get("/logs")
        async def get_logs(request: web.Request) -> web.Response:
            text = "".join(f"{e['t']} - {e['m']}" for e in self.log_handler.entries)
            return web.json_response(text)

        @internal_routes.get("/logs/raw")
        async def get_raw_logs(request: web.Request) -> web.Response:
            return web.json_response(
                {"entries": list(self.log_handler.entries), "size": {"cols": 120, "rows": 40}}
            )

        @internal_routes.patch("/logs/subscribe")
        async def subscribe_logs(request: web.Request) -> web.Response:
            try:
                body = await request.json()
            except json.JSONDecodeError:
                return web.Response(status=400)
            cid = body.get("clientId")
            enabled = bool(body.get("enabled", False))
            if cid:
                if enabled:
                    self.log_subscribers.add(str(cid))
                else:
                    self.log_subscribers.discard(str(cid))
            return web.Response(status=200)

        @internal_routes.get("/folder_paths")
        async def get_folder_paths(request: web.Request) -> web.Response:
            return web.json_response(
                {k: [f"/runpod-volume/models/{sd}" for sd in v[0]] for k, v in DEFAULT_MODEL_FOLDERS.items()}
            )

        @internal_routes.get("/files/{directory_type}")
        async def get_files(request: web.Request) -> web.Response:
            dir_type = request.match_info["directory_type"]
            if dir_type not in ("output", "input", "temp"):
                return web.json_response({"error": "Invalid directory type"}, status=400)
            dir_info = self.media.get_local_dir(dir_type)
            assert dir_info is not None
            directory, _ = dir_info
            if not directory.is_dir():
                return web.json_response([])
            entries = sorted(
                (e for e in os.scandir(directory) if e.is_file() and not e.name.startswith(".")),
                key=lambda e: -e.stat().st_mtime,
            )
            return web.json_response([f"{e.name} [{dir_type}]" for e in entries])

        internal_app.add_routes(internal_routes)
        self.app.add_subapp("/internal", internal_app)

        # --- Custom node JS extensions (built-in remote UI -> synced bundle -> web_root) ---
        async def serve_extension(request: web.Request) -> web.StreamResponse:
            rel_path = request.match_info.get("path", "")
            cleaned = rel_path.lstrip("/")
            if not cleaned or ".." in Path(cleaned).parts:
                return web.Response(status=403)

            if cleaned.startswith("comfyui_remote/"):
                sub = cleaned[len("comfyui_remote/") :]
                builtin_file = (self.builtin_extensions_dir / sub).resolve()
                if self.builtin_extensions_dir in builtin_file.parents and builtin_file.is_file():
                    return web.FileResponse(
                        builtin_file,
                        headers={"Content-Type": "application/javascript", "Cache-Control": "no-cache"},
                    )

            bundled = self.metadata.resolve_bundled_extension_file(rel_path)
            if bundled is not None:
                return web.FileResponse(bundled)
            # Fallback to frontend's own extensions/ directory
            fe_ext_root = (self.web_root / "extensions").resolve()
            fe_file = (fe_ext_root / cleaned).resolve()
            if fe_ext_root in fe_file.parents and fe_file.is_file():
                return web.FileResponse(fe_file)
            return web.Response(status=404)

        self.app.router.add_get("/extensions/{path:.*}", serve_extension)

        # --- Templates & Embedded Docs (optional packages) ---
        self._register_template_and_doc_routes()

        # --- user.css and static frontend SPA ---
        async def get_user_css(request: web.Request) -> web.StreamResponse:
            custom_css = self.user_manager.default_user_dir / "user.css"
            if custom_css.is_file():
                return user_css_file_response(custom_css)
            return user_css_file_response(self.web_root / "user.css")

        self.app.router.add_get("/user.css", get_user_css)
        self.app.add_routes([web.static("/", self.web_root)])

    def _register_template_and_doc_routes(self) -> None:
        try:
            from comfyui_workflow_templates import get_asset_path, iter_templates

            asset_map: dict[str, str] = {}
            for entry in iter_templates():
                for asset in entry.assets:
                    try:
                        asset_map[asset.filename] = get_asset_path(
                            entry.template_id, asset.filename
                        )
                    except Exception:
                        continue

            if asset_map:
                async def serve_template_asset(request: web.Request) -> web.StreamResponse:
                    rel = request.match_info.get("path", "").lstrip("/")
                    if not rel or ".." in Path(rel).parts:
                        return web.Response(status=400)
                    asset_path = asset_map.get(rel)
                    if asset_path and os.path.isfile(asset_path):
                        return web.FileResponse(asset_path)
                    return web.Response(status=404)

                self.app.router.add_get("/templates/{path:.*}", serve_template_asset)
            else:
                tpl_root = resolve_templates_root()
                if tpl_root is not None:
                    self.app.add_routes([web.static("/templates", tpl_root)])
        except Exception:
            tpl_root = resolve_templates_root()
            if tpl_root is not None:
                self.app.add_routes([web.static("/templates", tpl_root)])

        docs_root = resolve_embedded_docs_root()
        if docs_root is not None:
            self.app.add_routes([web.static("/docs", docs_root)])

    async def run(self) -> None:
        runner = web.AppRunner(self.app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.config.server.host, self.config.server.port)
        await site.start()
        logger.info(
            "ComfyUI Remote ready at http://%s:%d (storage=%s, runpod=%s)",
            self.config.server.host,
            self.config.server.port,
            self.storage.description,
            self.config.runpod.endpoint_id or "unconfigured",
        )
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
